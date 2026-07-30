"""Minimal MCP Streamable HTTP client.

Why not the official `mcp` Python SDK
-------------------------------------
The SDK is the right choice for building an MCP *client*. It is the wrong choice
for building a *measurement instrument*, because it gives you typed, re-serialized
objects and hides the HTTP layer. This tool needs three things the SDK does not
expose:

1. The response bytes exactly as they came off the wire. Re-serializing through
   Pydantic normalizes JSON key order, which silently repairs the exact defect
   being measured.
2. Per-response headers, so a sample can be attributed to a replica
   (`x-served-by`, `cf-ray`, ...).
3. N genuinely independent connections, each with its own MCP session, so
   replica disagreement is observable at all.

So the transport is ~200 lines of httpx here. The deprecated HTTP+SSE two-endpoint
transport is not implemented, per spec §8.
"""

from __future__ import annotations

import json
import logging
import ssl
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx

from . import SPEC_VERSION, USER_AGENT, __version__
from .ratelimit import RateLimiter, RequestBudget

log = logging.getLogger("prefixdrift")

RETRYABLE_STATUS = {408, 425, 429, 500, 502, 503, 504, 529}
MAX_ATTEMPTS = 3
MAX_BACKOFF_SECONDS = 8.0


class TransportError(RuntimeError):
    """Anything that stops us from getting a JSON-RPC result back."""


class TlsVerificationError(TransportError):
    """The server's TLS chain could not be verified.

    Kept distinct because it is the one connect failure where retrying is
    pointless: the chain will not become trusted on attempt two.
    """


def _ssl_arg(verify: bool | str) -> bool | ssl.SSLContext:
    """Normalize a `verify` value for httpx (a bare path string is deprecated)."""
    if isinstance(verify, bool):
        return verify
    path = Path(verify)
    if path.is_dir():
        return ssl.create_default_context(capath=str(path))
    return ssl.create_default_context(cafile=str(path))


def _is_cert_verify_error(exc: BaseException) -> bool:
    seen: BaseException | None = exc
    while seen is not None:
        if isinstance(seen, ssl.SSLCertVerificationError):
            return True
        seen = seen.__cause__ or seen.__context__
    # Some proxies surface the failure only in the message text.
    return "CERTIFICATE_VERIFY_FAILED" in str(exc)


def _tls_hint(url: str, detail: str) -> str:
    return (
        f"TLS certificate verification failed for {url}: {detail}. "
        "A TLS-inspecting corporate proxy (Zscaler, Netskope, ...) is the usual "
        "cause. Point --ca-bundle at the proxy's root CA PEM, or use --insecure "
        "to skip verification - the bytes then come from the proxy, not the server."
    )


@dataclass
class RawResponse:
    status: int
    headers: dict[str, str]
    message_text: str
    elapsed_ms: float
    message: dict[str, Any] = field(default_factory=dict)

    def result(self) -> dict[str, Any]:
        value = self.message.get("result")
        return value if isinstance(value, dict) else {}


def _parse_retry_after(value: str | None) -> float | None:
    if not value:
        return None
    try:
        return max(0.0, float(value))
    except ValueError:
        # HTTP-date form. Not worth a full parse; back off a polite default.
        return 5.0


class McpConnection:
    """One MCP session over its own TCP connection pool.

    Read-only discovery methods only. This class has no `tools/call` and it must
    stay that way — see DISCLOSURE.md.
    """

    def __init__(
        self,
        url: str,
        *,
        index: int = 0,
        headers: dict[str, str] | None = None,
        timeout_ms: int = 30_000,
        limiter: RateLimiter | None = None,
        budget: RequestBudget | None = None,
        retry_base_delay: float = 1.0,
        verify: bool | str = True,
    ) -> None:
        self.url = url
        self.index = index
        self._retry_base_delay = retry_base_delay
        self._extra_headers = dict(headers or {})
        self._limiter = limiter or RateLimiter.for_url(url)
        self._budget = budget or RequestBudget()
        self._next_id = 0
        self.session_id: str | None = None
        self.protocol_version: str | None = None
        self.server_info: dict[str, Any] = {}
        self.capabilities: dict[str, Any] = {}
        # A dedicated pool per connection: without this httpx would multiplex
        # every "independent" connection onto one socket and replica sampling
        # would be a lie.
        # verify: True (system trust), a CA bundle path, or False. False is for
        # TLS-inspecting proxies only, and it means the sampled bytes are the
        # proxy's, not the server's - the caller is expected to say so.
        self._client = httpx.Client(
            timeout=httpx.Timeout(timeout_ms / 1000.0),
            limits=httpx.Limits(max_connections=1, max_keepalive_connections=1),
            follow_redirects=True,
            verify=_ssl_arg(verify),
        )

    # -- lifecycle ---------------------------------------------------------

    def open(self) -> None:
        self._initialize(SPEC_VERSION)
        negotiated = self.protocol_version
        if negotiated and negotiated != SPEC_VERSION:
            # Some servers bind the session to the version the client *asked
            # for* and reject every later request that carries the version they
            # negotiated back — github-mcp-server answers 400 "invalid session".
            # Reopening on the server's own version is what a client that
            # supports it would have sent in the first place, and it is the only
            # interoperable move: the alternative is auditing nothing.
            log.info(
                "%s negotiated %s (asked %s); reopening the session on %s",
                self.url,
                negotiated,
                SPEC_VERSION,
                negotiated,
            )
            self._drop_session()
            self._initialize(negotiated)
        self._notify("notifications/initialized")

    def _initialize(self, protocol_version: str) -> None:
        response = self._request(
            "initialize",
            {
                "protocolVersion": protocol_version,
                "capabilities": {},
                # `version` is required by the Implementation schema. Omitting it
                # makes strict SDK servers reject the frame as "not an
                # InitializeRequest" and answer 400 "No valid session ID provided".
                "clientInfo": {
                    "name": "mcp-prefix-drift",
                    "title": "MCP Prefix Drift",
                    "version": __version__,
                },
            },
            expect_session=True,
        )
        result = response.result()
        self.protocol_version = (
            response.headers.get("mcp-protocol-version")
            or result.get("protocolVersion")
            or None
        )
        self.server_info = result.get("serverInfo") or {}
        self.capabilities = result.get("capabilities") or {}

    def _drop_session(self) -> None:
        """Release the session we are about to replace. Best effort, unbudgeted."""
        if not self.session_id:
            return
        try:
            self._client.delete(self.url, headers=self._headers())
        except httpx.HTTPError:
            pass
        self.session_id = None

    def close(self) -> None:
        if self.session_id:
            try:
                self._client.delete(self.url, headers=self._headers())
            except httpx.HTTPError:
                pass  # Best effort; a lingering session is the server's to reap.
        self._client.close()

    def __enter__(self) -> "McpConnection":
        self.open()
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    # -- discovery ---------------------------------------------------------

    def available_methods(self) -> list[str]:
        """List methods the server actually advertises, tools/list first."""
        methods: list[str] = []
        if "tools" in self.capabilities:
            methods.append("tools/list")
        if "prompts" in self.capabilities:
            methods.append("prompts/list")
        if "resources" in self.capabilities:
            methods.append("resources/list")
        # A server that advertises nothing may still answer tools/list; the
        # headline metric is worth one probe.
        return methods or ["tools/list"]

    def list_call(self, method: str) -> RawResponse:
        return self._request(method, {})

    # -- plumbing ----------------------------------------------------------

    def _headers(self) -> dict[str, str]:
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "User-Agent": USER_AGENT,
        }
        if self.session_id:
            headers["Mcp-Session-Id"] = self.session_id
        if self.protocol_version:
            headers["MCP-Protocol-Version"] = self.protocol_version
        headers.update(self._extra_headers)
        return headers

    def _notify(self, method: str) -> None:
        body = json.dumps({"jsonrpc": "2.0", "method": method}).encode()
        self._limiter.acquire()
        self._budget.spend()
        try:
            self._client.post(self.url, content=body, headers=self._headers())
        except httpx.HTTPError as exc:  # notifications are fire-and-forget
            log.debug("notification %s failed: %s", method, exc)

    def _request(
        self,
        method: str,
        params: dict[str, Any],
        *,
        expect_session: bool = False,
    ) -> RawResponse:
        self._next_id += 1
        request_id = self._next_id
        body = json.dumps(
            {"jsonrpc": "2.0", "id": request_id, "method": method, "params": params}
        ).encode()

        last_error: str = "unknown transport failure"

        def backoff(attempt: int) -> float:
            return min(self._retry_base_delay * (2 ** (attempt - 1)), MAX_BACKOFF_SECONDS)

        for attempt in range(1, MAX_ATTEMPTS + 1):
            self._limiter.acquire()
            self._budget.spend()
            started = time.perf_counter()
            try:
                status, headers, text = self._post(body)
            except httpx.HTTPError as exc:
                if _is_cert_verify_error(exc):
                    raise TlsVerificationError(_tls_hint(self.url, str(exc))) from exc
                last_error = f"{type(exc).__name__}: {exc}"
                if attempt == MAX_ATTEMPTS:
                    break
                time.sleep(backoff(attempt))
                continue

            elapsed_ms = (time.perf_counter() - started) * 1000.0

            if status in RETRYABLE_STATUS:
                delay = _parse_retry_after(headers.get("retry-after"))
                if delay is not None:
                    self._limiter.penalize(delay)
                last_error = f"HTTP {status}"
                if attempt == MAX_ATTEMPTS:
                    break
                # Retry-After always wins over our own backoff.
                time.sleep(delay if delay is not None else backoff(attempt))
                continue

            if status >= 400:
                raise TransportError(f"HTTP {status} from {self.url}: {text[:200]}")

            if expect_session:
                self.session_id = headers.get("mcp-session-id") or self.session_id

            message_text = self._extract_message(text, request_id)
            message = json.loads(message_text)
            if "error" in message:
                err = message["error"]
                raise TransportError(
                    f"JSON-RPC error {err.get('code')}: {err.get('message')}"
                )
            return RawResponse(
                status=status,
                headers=headers,
                message_text=message_text,
                elapsed_ms=elapsed_ms,
                message=message,
            )

        raise TransportError(f"{method} failed after {MAX_ATTEMPTS} attempts: {last_error}")

    def _post(self, body: bytes) -> tuple[int, dict[str, str], str]:
        """POST and return (status, lowercased headers, body-or-SSE text)."""
        with self._client.stream("POST", self.url, content=body, headers=self._headers()) as resp:
            headers = {k.lower(): v for k, v in resp.headers.items()}
            content_type = headers.get("content-type", "")
            if "text/event-stream" in content_type:
                # Read only until the stream yields a complete SSE event, then
                # bail. Some servers hold the stream open indefinitely.
                chunks: list[str] = []
                for line in resp.iter_lines():
                    chunks.append(line)
                    if line == "" and any(c.startswith("data:") for c in chunks):
                        break
                return resp.status_code, headers, "\n".join(chunks)
            raw = resp.read()
            return resp.status_code, headers, raw.decode("utf-8", errors="replace")

    @staticmethod
    def _extract_message(text: str, request_id: int) -> str:
        """Return the JSON-RPC message text for `request_id`, verbatim.

        For an SSE body this is the concatenated `data:` payload of the matching
        event — not a re-serialization of it. Byte fidelity is the point.
        """
        stripped = text.lstrip()
        if stripped.startswith("{"):
            return text.strip()

        data_lines: list[str] = []
        for line in text.splitlines():
            if line.startswith("data:"):
                data_lines.append(line[5:].lstrip())
            elif line == "" and data_lines:
                candidate = "\n".join(data_lines)
                data_lines = []
                try:
                    parsed = json.loads(candidate)
                except json.JSONDecodeError:
                    continue
                if parsed.get("id") == request_id:
                    return candidate
        if data_lines:
            candidate = "\n".join(data_lines)
            try:
                json.loads(candidate)
            except json.JSONDecodeError:
                pass
            else:
                return candidate
        raise TransportError("no JSON-RPC response found in server reply")

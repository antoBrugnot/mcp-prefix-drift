"""A switchable MCP fixture server.

This is the most valuable artifact in the repo: it makes every metric provable.
Each mode reproduces one real defect the tool claims to detect.

Modes
-----
stable               one byte-identical catalog forever
order_drift          same tools, array rotated on every request
content_drift        a description mutates on every request
count_drift          tool count alternates
key_order_drift      identical content, JSON keys emitted in a different order
hint_inconsistent    ttlMs changes on every request
no_hints             no ttlMs / cacheScope at all (older spec revision)
replica_disagreement each session gets a fixed but different order
session_drift        one replica, catalog frozen per session, rotated between
                     sessions - invisible unless each sample reconnects
identity_scoped      catalog depends on the caller's Authorization header: the
                     extra tool exists only for an authenticated identity
version_downgrade    negotiates an older protocol than the client asked for, and
                     binds the session to the *asked* version: any later request
                     carrying the negotiated one is rejected "invalid session"
                     (observed on github-mcp-server)
"""

from __future__ import annotations

import json
import ssl
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

SPEC_VERSION = "2026-07-28"
OLDER_VERSION = "2025-11-25"

BASE_TOOLS: list[dict[str, Any]] = [
    {
        "name": "search_documents",
        "description": "Search the knowledge base and return matching document stubs.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Full-text query string."},
                "limit": {"type": "integer", "description": "Maximum results.", "default": 10},
            },
            "required": ["query"],
        },
    },
    {
        "name": "fetch_document",
        "description": "Fetch the full body of one document by its identifier.",
        "inputSchema": {
            "type": "object",
            "properties": {"id": {"type": "string", "description": "Document id."}},
            "required": ["id"],
        },
    },
    {
        "name": "list_collections",
        "description": "List the collections available to the caller.",
        "inputSchema": {"type": "object", "properties": {}},
    },
]

EXTRA_TOOL: dict[str, Any] = {
    "name": "reindex_collection",
    "description": "Rebuild the search index for one collection. Feature-flagged.",
    "inputSchema": {
        "type": "object",
        "properties": {"collection": {"type": "string"}},
        "required": ["collection"],
    },
}

PROMPTS: list[dict[str, Any]] = [
    {"name": "summarize", "description": "Summarize a document."},
]


def _rotate(items: list[Any], by: int) -> list[Any]:
    if not items:
        return items
    offset = by % len(items)
    return items[offset:] + items[:offset]


def _reverse_keys(tool: dict[str, Any]) -> dict[str, Any]:
    return {k: tool[k] for k in reversed(list(tool))}


class FixtureState:
    def __init__(self, mode: str, *, sse: bool = False) -> None:
        self.mode = mode
        self.sse = sse
        self.calls = 0
        self.sessions = 0
        self.lock = threading.Lock()
        # session id -> protocol version that session's initialize asked for
        self.asked_version: dict[str, str] = {}

    def next_call(self) -> int:
        with self.lock:
            self.calls += 1
            return self.calls

    def next_session(self) -> int:
        with self.lock:
            self.sessions += 1
            return self.sessions

    def tools_for(
        self, call: int, replica: int, session: int = 0, *, identified: bool = False
    ) -> list[dict[str, Any]]:
        tools = [dict(t) for t in BASE_TOOLS]
        if self.mode == "identity_scoped":
            # Stable for each identity, different between identities: a shared
            # prefix cache cannot be reused, a per-identity one can.
            return tools + [dict(EXTRA_TOOL)] if identified else tools
        if self.mode == "order_drift":
            return _rotate(tools, call)
        if self.mode == "replica_disagreement":
            return _rotate(tools, replica)
        if self.mode == "session_drift":
            # Frozen for the life of a session, different in the next one: what a
            # server that resolves its catalog once at initialize looks like.
            return _rotate(tools, session)
        if self.mode == "content_drift":
            tools[0] = dict(tools[0])
            tools[0]["description"] = f"{tools[0]['description']} (revision {call})"
            return tools
        if self.mode == "count_drift":
            return tools + [dict(EXTRA_TOOL)] if call % 2 == 0 else tools
        if self.mode == "key_order_drift":
            return [_reverse_keys(t) for t in tools] if call % 2 == 0 else tools
        return tools

    def hints(self, call: int) -> dict[str, Any]:
        if self.mode == "no_hints":
            return {}
        if self.mode == "hint_inconsistent":
            return {"ttlMs": 60_000 + call * 1_000, "cacheScope": "session"}
        return {"ttlMs": 300_000, "cacheScope": "global"}


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    state: FixtureState  # injected on the server instance

    def log_message(self, *args: Any) -> None:  # silence the test run
        return

    # -- helpers -----------------------------------------------------------

    def _send(
        self, payload: dict[str, Any], extra_headers: dict[str, str], *, status: int = 200
    ) -> None:
        # json.dumps without sort_keys: the fixture must be able to emit the
        # same content with different key order (see key_order_drift).
        text = json.dumps(payload, separators=(",", ":"), ensure_ascii=False)
        if self.state.sse:
            body = f"event: message\ndata: {text}\n\n".encode()
            content_type = "text/event-stream"
        else:
            body = text.encode()
            content_type = "application/json"
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        for key, value in extra_headers.items():
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(body)

    def _session_number(self) -> int:
        session = self.headers.get("Mcp-Session-Id") or "0"
        digits = "".join(c for c in session if c.isdigit())
        return int(digits) if digits else 0

    def _replica(self) -> int:
        # session_drift is about sessions, not replicas: keep one replica so the
        # per-instance grouping cannot explain the drift away.
        if self.state.mode == "session_drift":
            return 0
        return self._session_number() % 3

    # -- verbs -------------------------------------------------------------

    def do_DELETE(self) -> None:  # noqa: N802 - stdlib naming
        self.send_response(204)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_POST(self) -> None:  # noqa: N802 - stdlib naming
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b"{}"
        try:
            request = json.loads(raw)
        except json.JSONDecodeError:
            self.send_response(400)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return

        method = request.get("method")
        request_id = request.get("id")

        if method == "notifications/initialized":
            self.send_response(202)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return

        replica = self._replica()
        headers = {
            "MCP-Protocol-Version": SPEC_VERSION,
            "x-served-by": f"fixture-replica-{replica}",
        }

        if self.state.mode == "version_downgrade" and method != "initialize":
            session_id = self.headers.get("Mcp-Session-Id") or ""
            asked = self.state.asked_version.get(session_id)
            if asked is not None and self.headers.get("MCP-Protocol-Version") != asked:
                self._send(
                    {
                        "jsonrpc": "2.0",
                        "id": request_id,
                        "error": {"code": -32000, "message": "invalid session"},
                    },
                    {},
                    status=400,
                )
                return

        if method == "initialize":
            # Strict like the reference SDKs: an Implementation without `version`
            # is not a valid InitializeRequest, and real servers answer 400
            # "No valid session ID provided" rather than something legible.
            client_info = (request.get("params") or {}).get("clientInfo") or {}
            if not client_info.get("name") or not client_info.get("version"):
                self._send(
                    {
                        "jsonrpc": "2.0",
                        "id": None,
                        "error": {
                            "code": -32000,
                            "message": "Bad Request: No valid session ID provided",
                        },
                    },
                    {},
                    status=400,
                )
                return
            session_number = self.state.next_session()
            session_id = f"fixture-session-{session_number}"
            headers["Mcp-Session-Id"] = session_id
            asked = (request.get("params") or {}).get("protocolVersion") or SPEC_VERSION
            negotiated = SPEC_VERSION
            if self.state.mode == "version_downgrade":
                self.state.asked_version[session_id] = asked
                negotiated = OLDER_VERSION if asked > OLDER_VERSION else asked
            headers["MCP-Protocol-Version"] = negotiated
            self._send(
                {
                    "jsonrpc": "2.0",
                    "id": request_id,
                    "result": {
                        "protocolVersion": negotiated,
                        "capabilities": {"tools": {}, "prompts": {}},
                        "serverInfo": {"name": "prefixdrift-fixture", "version": "1.0.0"},
                    },
                },
                headers,
            )
            return

        if method == "tools/list":
            call = self.state.next_call()
            result: dict[str, Any] = {
                "tools": self.state.tools_for(
                    call,
                    replica,
                    self._session_number(),
                    identified=bool(self.headers.get("Authorization")),
                )
            }
            result.update(self.state.hints(call))
            self._send({"jsonrpc": "2.0", "id": request_id, "result": result}, headers)
            return

        if method == "prompts/list":
            result = {"prompts": [dict(p) for p in PROMPTS]}
            result.update(self.state.hints(0))
            self._send({"jsonrpc": "2.0", "id": request_id, "result": result}, headers)
            return

        self._send(
            {
                "jsonrpc": "2.0",
                "id": request_id,
                "error": {"code": -32601, "message": f"method not found: {method}"},
            },
            headers,
        )


@contextmanager
def fixture_server(
    mode: str = "stable", *, sse: bool = False, certfile: str | None = None
) -> Iterator[str]:
    """Run the fixture on an ephemeral port; yields the MCP endpoint URL.

    `certfile` wraps the socket in TLS with that cert+key PEM, which is how the
    TLS-verification flags are tested against an untrusted chain.
    """
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    Handler.state = FixtureState(mode, sse=sse)
    scheme = "http"
    if certfile:
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(certfile)
        server.socket = context.wrap_socket(server.socket, server_side=True)
        scheme = "https"
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"{scheme}://127.0.0.1:{server.server_port}/mcp"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)

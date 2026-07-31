"""Catalog token cost, measured the way a client actually pays for it.

The figure that matters is not "how many tokens is this JSON blob". It is "how
many input tokens does injecting this tool catalog add to every request". So we
hand the tools to the Anthropic `count_tokens` endpoint in the `tools` parameter
— the same shape a client sends — and subtract a no-tools baseline. That is an
exact measurement of the billable delta, not an estimate of a serialization.

Every result is cached by content hash. Identical content is never re-counted.
"""

from __future__ import annotations

import json
import logging
import os
import statistics
from pathlib import Path
from typing import Any

from .canon import canonical
from .models import CatalogCost, ToolCost

log = logging.getLogger("prefixdrift")

API_SOURCE = "anthropic.count_tokens"
ESTIMATE_SOURCE = "offline-estimate"

# One short user turn, so `count_tokens` has a valid request to price. Subtracted
# out of every figure below.
BASELINE_MESSAGES = [{"role": "user", "content": "."}]

# Fields a client injects alongside the Anthropic tool triple. They are real
# context weight but are not part of the `tools` wire schema, so they are counted
# separately as text and reported as `extra_field_tokens`.
EXTRA_FIELDS = ("title", "outputSchema", "annotations", "_meta")

STUB_SCHEMA: dict[str, Any] = {"type": "object"}

# Chars per token for the offline fallback. Deliberately crude — anything using
# it is labelled `offline-estimate` in every output format.
CHARS_PER_TOKEN = 3.5

NO_CREDS_HINT = (
    "no Anthropic credentials found: set ANTHROPIC_API_KEY, ANTHROPIC_AUTH_TOKEN, "
    "or run `ant auth login`. Use --tokens estimate for a crude offline figure, "
    "or --tokens off to skip token counting."
)


class TokenCountingError(RuntimeError):
    """Raised only under `--tokens api`, where degrading silently would lie."""


def default_cache_path() -> Path:
    base = os.environ.get("XDG_CACHE_HOME") or (Path.home() / ".cache")
    return Path(base) / "mcp-prefix-drift" / "token-counts.json"


def to_anthropic_tool(tool: dict[str, Any]) -> dict[str, Any]:
    """Project an MCP tool onto the Anthropic tool schema."""
    return {
        "name": str(tool.get("name") or "unnamed"),
        "description": str(tool.get("description") or ""),
        "input_schema": tool.get("inputSchema") or dict(STUB_SCHEMA),
    }


def extra_field_text(tool: dict[str, Any]) -> str:
    extra = {k: tool[k] for k in EXTRA_FIELDS if k in tool}
    return canonical(extra) if extra else ""


class TokenCounter:
    """count_tokens with a content-hash cache and an offline fallback."""

    def __init__(
        self,
        model: str = "claude-opus-5",
        *,
        mode: str = "auto",  # auto | api | estimate
        cache_path: Path | None = None,
        client: Any | None = None,
    ) -> None:
        self.model = model
        self.cache_path = cache_path if cache_path is not None else default_cache_path()
        self._cache: dict[str, int] = {}
        self._dirty = False
        self._load_cache()

        self._client = client
        self._strict = mode == "api"
        # True once an API count failed mid-run, which makes the reported figures
        # a mix of measurements and estimates. Reported, not hidden.
        self.degraded = False
        if mode == "estimate":
            self.source = ESTIMATE_SOURCE
        elif client is not None:
            self.source = API_SOURCE
        else:
            self._client = self._build_client(required=self._strict)
            self.source = API_SOURCE if self._client is not None else ESTIMATE_SOURCE

    # -- cache -------------------------------------------------------------

    def _load_cache(self) -> None:
        try:
            self._cache = json.loads(self.cache_path.read_text())
        except (OSError, json.JSONDecodeError):
            self._cache = {}

    def flush(self) -> None:
        if not self._dirty:
            return
        try:
            self.cache_path.parent.mkdir(parents=True, exist_ok=True)
            self.cache_path.write_text(json.dumps(self._cache, sort_keys=True))
            self._dirty = False
        except OSError as exc:
            log.debug("could not persist token cache: %s", exc)

    def _key(self, kind: str, payload: Any) -> str:
        import hashlib

        raw = f"{self.source}\0{self.model}\0{kind}\0{canonical(payload)}"
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()

    # -- client ------------------------------------------------------------

    @staticmethod
    def _has_auth(client: Any) -> bool:
        """Does this client have credentials it can actually send?

        `Anthropic()` constructs fine with no credentials at all and only raises
        at request time, so constructing it proves nothing. A static api_key or
        auth_token lands on the client; an `ant auth login` profile shows up as a
        token cache that fills in Authorization per request.
        """
        return any(
            getattr(client, attr, None) is not None
            for attr in ("api_key", "auth_token", "_token_cache")
        )

    @classmethod
    def _build_client(cls, *, required: bool) -> Any | None:
        try:
            import anthropic
        except ImportError:
            if required:
                raise
            return None
        try:
            # The SDK resolves ANTHROPIC_API_KEY, ANTHROPIC_AUTH_TOKEN or an
            # `ant auth login` profile. An unset API key does not mean no creds.
            client = anthropic.Anthropic()
        except Exception as exc:
            if required:
                raise
            log.info("Anthropic client unavailable (%s); falling back to offline estimate", exc)
            return None
        if not cls._has_auth(client):
            if required:
                raise TokenCountingError(NO_CREDS_HINT)
            log.info("%s; falling back to offline estimate", NO_CREDS_HINT)
            return None
        return client

    # -- counting ----------------------------------------------------------

    def _api_count(self, *, tools: list[dict[str, Any]] | None, text: str | None) -> int:
        kwargs: dict[str, Any] = {
            "model": self.model,
            "messages": (
                [{"role": "user", "content": text}] if text is not None else BASELINE_MESSAGES
            ),
        }
        if tools:
            kwargs["tools"] = tools
        return int(self._client.messages.count_tokens(**kwargs).input_tokens)

    @staticmethod
    def _estimate(payload: Any) -> int:
        text = payload if isinstance(payload, str) else canonical(payload)
        return max(1, round(len(text) / CHARS_PER_TOKEN)) if text else 0

    def _counted(self, kind: str, payload: Any, compute) -> int:
        key = self._key(kind, payload)
        cached = self._cache.get(key)
        if cached is not None:
            return cached
        value = compute()
        self._cache[key] = value
        self._dirty = True
        return value

    def _degrade(self, exc: BaseException) -> None:
        """Drop to the offline estimate for the rest of the run.

        Sticky on purpose: one dead credential should cost one failed request, not
        one per tool. Cache keys carry `self.source`, so the API-measured entries
        already on disk are never confused with estimates.
        """
        if self._strict:
            raise TokenCountingError(
                f"count_tokens failed and --tokens api forbids estimating: {exc}"
            ) from exc
        log.warning("count_tokens unavailable (%s); falling back to offline estimate", exc)
        self.source = ESTIMATE_SOURCE
        self._client = None
        self.degraded = True

    def _measure(self, kind: str, payload: Any, api_compute, estimate_compute) -> int:
        """Count via the API, degrading the whole counter to estimates on failure."""
        if self.source == ESTIMATE_SOURCE:
            return self._counted(f"{kind}-estimate", payload, estimate_compute)
        key = self._key(kind, payload)
        cached = self._cache.get(key)
        if cached is not None:
            return cached
        try:
            value = api_compute()
        except Exception as exc:  # noqa: BLE001
            self._degrade(exc)
            return self._counted(f"{kind}-estimate", payload, estimate_compute)
        self._cache[key] = value
        self._dirty = True
        return value

    def baseline(self) -> int:
        """Tokens a request costs with no tools attached."""
        if self.source == ESTIMATE_SOURCE:
            return 0
        return self._measure(
            "baseline", "", lambda: self._api_count(tools=None, text=None), lambda: 0
        )

    def count_tools(self, tools: list[dict[str, Any]]) -> int:
        """Marginal input tokens contributed by `tools` (baseline removed)."""
        if not tools:
            return 0
        # Baseline first: it is the cheapest request, so it is where a broken
        # credential surfaces, and resolving it here keeps the subtraction below
        # from mixing an API count with an estimated baseline of 0.
        base = self.baseline()
        return self._measure(
            "tools",
            tools,
            lambda: max(0, self._api_count(tools=tools, text=None) - base),
            lambda: self._estimate(tools),
        )

    def count_text(self, text: str) -> int:
        if not text:
            return 0
        base = self.baseline()
        return self._measure(
            "text",
            text,
            lambda: max(0, self._api_count(tools=None, text=text) - base),
            lambda: self._estimate(text),
        )


def catalog_cost(tools: list[dict[str, Any]], counter: TokenCounter) -> CatalogCost:
    """Measure what this tool catalog adds to every request's context window."""
    anthropic_tools = [to_anthropic_tool(t) for t in tools]
    stubbed = [
        {**tool, "input_schema": dict(STUB_SCHEMA)} for tool in anthropic_tools
    ]

    tools_tokens = counter.count_tools(anthropic_tools)
    stubbed_tokens = counter.count_tools(stubbed) if anthropic_tools else 0
    schema_tokens = max(0, tools_tokens - stubbed_tokens)

    per_tool: list[ToolCost] = []
    extra_tokens = 0
    for raw, projected in zip(tools, anthropic_tools, strict=True):
        marginal = counter.count_tools([projected])
        desc = counter.count_text(projected["description"])
        extra_tokens += counter.count_text(extra_field_text(raw))
        per_tool.append(
            ToolCost(name=projected["name"], tokens=marginal, description_tokens=desc)
        )

    total = tools_tokens + extra_tokens
    marginals = [t.tokens for t in per_tool]
    longest = max(per_tool, key=lambda t: t.description_tokens, default=None)

    notes = [
        "Total is the marginal input-token cost of attaching this catalog to a "
        "request, measured as count_tokens(tools=...) minus a no-tools baseline."
        if counter.source == API_SOURCE
        else "Token figures are an OFFLINE ESTIMATE (~chars/3.5), not a measurement. "
        "Set ANTHROPIC_API_KEY (or run `ant auth login`) for exact counts.",
        "Per-tool figures are marginal costs measured one tool at a time; they do "
        "not sum to the total because the tool block has fixed framing overhead.",
    ]
    if counter.degraded:
        notes.append(
            "count_tokens stopped answering part-way through this catalog, so the "
            "figures above mix measurements with estimates. Re-run once credentials "
            "work before quoting them."
        )
    if extra_tokens:
        notes.append(
            f"{extra_tokens} tokens come from title/outputSchema/annotations, which "
            "clients inject but the Anthropic tools schema does not carry; those are "
            "counted as text."
        )

    return CatalogCost(
        token_source=counter.source,
        model=counter.model,
        tool_count=len(tools),
        total_tokens=total,
        # float() on both: statistics.median returns an int for an odd-length
        # sample, which would make the CSV column change type run to run.
        mean_tokens=float(round(statistics.fmean(marginals), 1)) if marginals else 0.0,
        median_tokens=float(round(statistics.median(marginals), 1)) if marginals else 0.0,
        schema_tokens=schema_tokens,
        schema_share=round(schema_tokens / total, 4) if total else 0.0,
        extra_field_tokens=extra_tokens,
        longest_description_tool=longest.name if longest else None,
        longest_description_tokens=longest.description_tokens if longest else 0,
        heaviest=sorted(per_tool, key=lambda t: (-t.tokens, t.name))[:10],
        notes=notes,
    )

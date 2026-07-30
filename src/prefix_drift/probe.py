"""Drive N sequential list calls across M independent connections."""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

from .models import ProbeResult, Sample
from .ratelimit import BudgetExhausted, RateLimiter, RequestBudget
from .transport import McpConnection

log = logging.getLogger("prefixdrift")

# Response headers that plausibly identify a *specific instance* and are stable
# across requests to that instance. Deliberately curated: per-request trace ids
# (`x-amzn-trace-id`, `x-request-id`) change on every call, so grouping by them
# would report one "replica" per sample and make cross-replica disagreement
# invisible. Those headers are still snapshotted, just not used for grouping.
INSTANCE_HEADERS: tuple[str, ...] = (
    "x-served-by",
    "x-server-id",
    "x-instance-id",
    "x-machine-id",
    "fly-machine-id",
    "x-backend-server",
    "x-vcap-request-id",
    "server",
)
REDACT_HEADERS = {"set-cookie", "authorization", "proxy-authorization"}


def instance_of(headers: dict[str, str], override: str | None = None) -> str:
    """Best-effort stable identifier for the replica that served a response."""
    if override:
        value = headers.get(override.lower())
        return f"{override}={value}" if value else "unknown"
    for name in INSTANCE_HEADERS:
        value = headers.get(name)
        if value:
            return f"{name}={value}"
    # Cloudflare: "<hash>-<colo>". Only the colo suffix is stable per PoP.
    cf_ray = headers.get("cf-ray")
    if cf_ray and "-" in cf_ray:
        return f"cf-colo={cf_ray.rsplit('-', 1)[1]}"
    return "unknown"


def _clean_headers(headers: dict[str, str]) -> dict[str, str]:
    return {k: ("<redacted>" if k in REDACT_HEADERS else v) for k, v in sorted(headers.items())}


def probe_server(
    url: str,
    *,
    name: str | None = None,
    samples: int = 20,
    connections: int = 4,
    interval_ms: int = 500,
    headers: dict[str, str] | None = None,
    timeout_ms: int = 30_000,
    request_budget: int = 96,
    rate_per_sec: float = 2.0,
    retry_base_delay: float = 1.0,
    verify: bool | str = True,
    session_per_sample: bool = False,
) -> ProbeResult:
    """Open `connections` independent MCP sessions and take `samples` rounds.

    Samples are strictly sequential — never parallelised against a single server
    (spec §6). Connections exist to spread requests across replicas, not to go
    faster.

    With `session_per_sample`, every sample opens and closes its own session
    instead. That is the only way to see a catalog resolved once per session:
    reusing a session returns identical bytes by construction, however unstable
    the server is between reconnects. It costs two extra requests per sample.
    """
    display_name = name or url
    captured_at = datetime.now(UTC).isoformat(timespec="seconds")
    limiter = RateLimiter.for_url(url, rate_per_sec)
    budget = RequestBudget(request_budget)

    result = ProbeResult(
        name=display_name, url=url, status="ok", captured_at=captured_at
    )

    def connection(index: int) -> McpConnection:
        return McpConnection(
            url,
            index=index,
            headers=headers,
            timeout_ms=timeout_ms,
            limiter=limiter,
            budget=budget,
            retry_base_delay=retry_base_delay,
            verify=verify,
        )

    def failed_sample(index: int, method: str, conn_index: int, exc: Exception) -> Sample:
        return Sample(
            index=index,
            method=method,
            connection=conn_index,
            captured_at=datetime.now(UTC).isoformat(timespec="seconds"),
            elapsed_ms=0.0,
            status=0,
            headers={},
            body="",
            error=f"{type(exc).__name__}: {exc}",
        )

    def ok_sample(index: int, method: str, conn_index: int, response: Any) -> Sample:
        return Sample(
            index=index,
            method=method,
            connection=conn_index,
            captured_at=datetime.now(UTC).isoformat(timespec="seconds"),
            elapsed_ms=round(response.elapsed_ms, 2),
            status=response.status,
            headers=_clean_headers(response.headers),
            body=response.message_text,
        )

    if session_per_sample:
        if connections > 1:
            log.info(
                "--session-per-sample opens one session per sample; "
                "--connections %d is ignored",
                connections,
            )
        return _probe_reconnecting(
            result,
            samples=samples,
            interval_ms=interval_ms,
            budget=budget,
            connection=connection,
            ok_sample=ok_sample,
            failed_sample=failed_sample,
        )

    opened: list[McpConnection] = []
    try:
        for i in range(max(1, connections)):
            conn = connection(i)
            try:
                conn.open()
            except Exception as exc:  # noqa: BLE001 - reported, never fatal
                conn.close()
                if isinstance(exc, BudgetExhausted):
                    result.truncated = True
                    break
                if not opened:
                    # Nothing came up at all: unreachable, and we stop here.
                    result.status = "unreachable"
                    result.error = f"{type(exc).__name__}: {exc}"
                    result.requests_made = budget.spent
                    return result
                log.warning("connection %d failed to open: %s", i, exc)
                break
            opened.append(conn)

        if not opened:
            result.status = "unreachable"
            result.error = result.error or "no connection could be established"
            result.requests_made = budget.spent
            return result

        result.server_info = opened[0].server_info
        result.negotiated_protocol = opened[0].protocol_version
        result.methods = opened[0].available_methods()

        for index in range(samples):
            conn = opened[index % len(opened)]
            for method in result.methods:
                try:
                    response = conn.list_call(method)
                except BudgetExhausted as exc:
                    log.warning("%s", exc)
                    result.truncated = True
                    break  # the `if result.truncated` below breaks the sample loop
                except Exception as exc:  # noqa: BLE001 - a failed sample is data
                    result.samples.append(failed_sample(index, method, conn.index, exc))
                    continue
                result.samples.append(ok_sample(index, method, conn.index, response))
            if result.truncated:
                break
            if interval_ms > 0 and index < samples - 1:
                time.sleep(interval_ms / 1000.0)
    finally:
        for conn in opened:
            conn.close()

    result.requests_made = budget.spent
    return _finish(result, budget)


def _finish(result: ProbeResult, budget: RequestBudget) -> ProbeResult:
    result.requests_made = budget.spent
    if result.samples and all(s.error for s in result.samples):
        result.status = "unreachable"
        result.error = next(s.error for s in result.samples)
    return result


def _probe_reconnecting(
    result: ProbeResult,
    *,
    samples: int,
    interval_ms: int,
    budget: RequestBudget,
    connection: Callable[[int], McpConnection],
    ok_sample: Callable[[int, str, int, Any], Sample],
    failed_sample: Callable[[int, str, int, Exception], Sample],
) -> ProbeResult:
    """One fresh session per sample, so each sample is a real reconnect."""
    for index in range(samples):
        conn = connection(index)
        try:
            conn.open()
        except BudgetExhausted:
            conn.close()
            result.truncated = True
            break
        except Exception as exc:  # noqa: BLE001 - reported, never fatal
            conn.close()
            if not result.methods:
                # Nothing ever came up: unreachable, exactly as in the shared path.
                result.status = "unreachable"
                result.error = f"{type(exc).__name__}: {exc}"
                return _finish(result, budget)
            # A session that will not open is a failed sample for every method,
            # carrying its reason rather than silently shrinking ok_samples.
            for method in result.methods:
                result.samples.append(failed_sample(index, method, conn.index, exc))
            continue

        try:
            if not result.methods:
                result.server_info = conn.server_info
                result.negotiated_protocol = conn.protocol_version
                result.methods = conn.available_methods()
            for method in result.methods:
                try:
                    response = conn.list_call(method)
                except BudgetExhausted as exc:
                    log.warning("%s", exc)
                    result.truncated = True
                    break
                except Exception as exc:  # noqa: BLE001 - a failed sample is data
                    result.samples.append(failed_sample(index, method, conn.index, exc))
                    continue
                result.samples.append(ok_sample(index, method, conn.index, response))
        finally:
            conn.close()

        if result.truncated:
            break
        if interval_ms > 0 and index < samples - 1:
            time.sleep(interval_ms / 1000.0)

    return _finish(result, budget)

"""Batch mode: probe many servers, then analyse and report on all of them."""

from __future__ import annotations

import json
import logging
import os
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml

from . import SPEC_VERSION, __version__
from .analysis import build_report
from .models import ProbeResult, ServerReport
from .pricing import Pricing
from .probe import probe_server
from .render import render_csv, render_json, render_markdown
from .snapshot import run_dir, write_snapshot
from .tokens import TokenCounter

log = logging.getLogger("prefixdrift")

# Never more than two servers at once, and never parallel samples against one
# server. See DISCLOSURE.md.
MAX_CONCURRENT_SERVERS = 2


@dataclass
class ServerSpec:
    name: str
    url: str
    auth_env: str | None = None
    notes: str = ""
    headers: dict[str, str] = field(default_factory=dict)


@dataclass
class CampaignConfig:
    servers: list[ServerSpec]
    defaults: dict[str, Any] = field(default_factory=dict)


def load_campaign(path: str | Path) -> CampaignConfig:
    data = yaml.safe_load(Path(path).read_text()) or {}
    raw_servers = data.get("servers") or []
    if not raw_servers:
        raise ValueError(f"{path} lists no servers")
    servers = [
        ServerSpec(
            name=str(entry.get("name") or entry["url"]),
            url=str(entry["url"]),
            auth_env=entry.get("auth_env"),
            notes=str(entry.get("notes") or ""),
            headers=dict(entry.get("headers") or {}),
        )
        for entry in raw_servers
    ]
    return CampaignConfig(servers=servers, defaults=dict(data.get("defaults") or {}))


def _headers_for(spec: ServerSpec) -> dict[str, str]:
    headers = dict(spec.headers)
    if spec.auth_env:
        token = os.environ.get(spec.auth_env)
        if token:
            headers.setdefault("Authorization", f"Bearer {token}")
        else:
            log.warning("%s: %s is not set; probing unauthenticated", spec.name, spec.auth_env)
    return headers


def run_campaign(
    config: CampaignConfig,
    *,
    out_dir: str | Path,
    snapshot_root: str | Path | None = None,
    samples: int | None = None,
    connections: int | None = None,
    interval_ms: int | None = None,
    timeout_ms: int | None = None,
    request_budget: int = 96,
    rate_per_sec: float = 2.0,
    counter: TokenCounter | None = None,
    pricing: Pricing | None = None,
    models: list[str] | None = None,
    sessions_per_day: int | None = None,
    instance_header: str | None = None,
    verify: bool | str = True,
    session_per_sample: bool | None = None,
) -> list[ServerReport]:
    """Probe every server, snapshot every raw response, emit aggregate reports.

    A server that cannot be reached is recorded as `status: unreachable` and the
    run continues. A campaign never aborts because one target is down.
    """
    # Precedence: an explicit argument, then the manifest, then the built-in
    # default. A caller who passed --samples must not be silently overruled by a
    # file they did not write.
    defaults = config.defaults

    def pick(explicit, keys, fallback):
        if explicit is not None:
            return explicit
        for key in keys:
            if key in defaults:
                return defaults[key]
        return fallback

    samples = int(pick(samples, ("samples",), 20))
    connections = int(pick(connections, ("connections",), 4))
    session_per_sample = bool(pick(session_per_sample, ("session_per_sample",), False))
    interval_ms = int(pick(interval_ms, ("interval", "interval_ms"), 500))
    timeout_ms = int(pick(timeout_ms, ("timeout", "timeout_ms"), 30_000))

    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    snapshots = Path(snapshot_root) if snapshot_root else out / "snapshots"
    started_at = datetime.now(UTC).isoformat(timespec="seconds")

    assumptions = {
        "samples": samples,
        "connections": connections,
        "session_per_sample": session_per_sample,
        "interval_ms": interval_ms,
        "timeout_ms": timeout_ms,
        "request_budget": request_budget,
        "rate_per_sec": rate_per_sec,
        "max_concurrent_servers": MAX_CONCURRENT_SERVERS,
    }
    if verify is not True:
        assumptions["tls_verify"] = verify is not False
        if isinstance(verify, str):
            assumptions["tls_ca_bundle"] = verify

    def probe_one(spec: ServerSpec) -> ProbeResult:
        log.info("probing %s (%s)", spec.name, spec.url)
        try:
            return probe_server(
                spec.url,
                name=spec.name,
                samples=samples,
                connections=connections,
                interval_ms=interval_ms,
                headers=_headers_for(spec),
                timeout_ms=timeout_ms,
                request_budget=request_budget,
                rate_per_sec=rate_per_sec,
                verify=verify,
                session_per_sample=session_per_sample,
            )
        except Exception as exc:  # noqa: BLE001 - one bad target must not stop the run
            log.error("%s: %s", spec.name, exc)
            return ProbeResult(
                name=spec.name,
                url=spec.url,
                status="unreachable",
                captured_at=datetime.now(UTC).isoformat(timespec="seconds"),
                error=f"{type(exc).__name__}: {exc}",
            )

    with ThreadPoolExecutor(max_workers=MAX_CONCURRENT_SERVERS) as pool:
        probes = list(pool.map(probe_one, config.servers))

    # Analysis is serial and after all probing: it keeps the token cache
    # single-threaded and makes the emitted files deterministic.
    reports: list[ServerReport] = []
    for spec, probe in zip(config.servers, probes, strict=True):
        directory = run_dir(snapshots, probe.name, probe.url, probe.captured_at)
        write_snapshot(directory, probe, assumptions | {"notes": spec.notes})
        report = build_report(
            probe,
            assumptions=assumptions,
            counter=counter,
            pricing=pricing,
            models=models,
            sessions_per_day=sessions_per_day,
            instance_header=instance_header,
        )
        reports.append(report)

    (out / "report.md").write_text(render_markdown(reports))
    (out / "results.csv").write_text(render_csv(reports))
    (out / "results.json").write_text(render_json(reports))
    (out / "manifest.json").write_text(
        json.dumps(
            {
                "tool_version": __version__,
                "spec_version": SPEC_VERSION,
                "started_at": started_at,
                "finished_at": datetime.now(UTC).isoformat(timespec="seconds"),
                "servers": [{"name": s.name, "url": s.url, "notes": s.notes} for s in config.servers],
                "assumptions": assumptions
                | {
                    "sessions_per_day": sessions_per_day
                    if sessions_per_day is not None
                    else (pricing.sessions_per_day if pricing else None),
                    "pricing_file": str(pricing.path) if pricing else None,
                    "token_source": counter.source if counter else None,
                    "token_model": counter.model if counter else None,
                },
                "snapshot_root": str(snapshots),
            },
            indent=2,
            sort_keys=True,
        )
        + "\n"
    )
    return reports

"""Watch mode: catalog stability *between* runs, not within one.

An `audit` samples a server over seconds. That sees drift per request and per
replica, and nothing else: a catalog that is rewritten by a deploy, a feature
flag or a staged rollout looks perfectly stable inside any single burst. The
window that matters to a caching client — how long a prefix stays reusable — is
hours to days long.

Nothing here stays running. One `tick()` takes a short burst, appends what it
saw to an append-only journal and exits; `build_watch_report()` reads the
journal back. Scheduling belongs to cron or a systemd timer, so a process that
dies, or a machine that reboots, costs at most the ticks it did not take.
"""

from __future__ import annotations

import itertools
import json
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from . import SPEC_VERSION, __version__
from .campaign import MAX_CONCURRENT_SERVERS, CampaignConfig, ServerSpec, _headers_for
from .canon import digest, items_of
from .metrics import analyse_method
from .probe import probe_server

JOURNAL = "journal.jsonl"
PAYLOADS = "payloads"


@dataclass
class WatchEntry:
    """One method of one server, as seen by one tick."""

    captured_at: str
    server: str
    url: str
    method: str
    digest: str
    item_count: int
    status: str
    # Drift *inside* this tick, kept separate so a burst that was already
    # unstable is never read as a change between ticks.
    intra_tick_drift_rate: float = 0.0
    intra_tick_variants: int = 0
    samples: int = 0
    ok_samples: int = 0
    negotiated_protocol: str | None = None
    error: str | None = None
    tool_version: str = __version__

    @classmethod
    def from_json(cls, data: dict[str, Any]) -> WatchEntry:
        known = {f for f in cls.__dataclass_fields__}
        return cls(**{k: v for k, v in data.items() if k in known})


@dataclass
class WatchVariant:
    digest: str
    first_seen: str
    last_seen: str
    occurrences: int
    item_count: int


@dataclass
class WatchSeries:
    """One server+method across every tick in the journal."""

    server: str
    url: str
    method: str
    ticks: int
    ok_ticks: int
    distinct_digests: int
    changes: int
    first_tick: str
    last_tick: str
    longest_stable_run: int
    variants: list[WatchVariant] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)


@dataclass
class WatchReport:
    journal: str
    series: list[WatchSeries] = field(default_factory=list)


# ---------------------------------------------------------------------------
# tick
# ---------------------------------------------------------------------------


def tick(
    config: CampaignConfig,
    *,
    journal: str | Path,
    samples: int = 3,
    connections: int = 2,
    interval_ms: int = 500,
    timeout_ms: int = 30_000,
    request_budget: int = 96,
    rate_per_sec: float = 2.0,
    verify: bool | str = True,
    session_per_sample: bool = False,
    instance_header: str | None = None,
) -> list[WatchEntry]:
    """Take one short burst per server and append what it saw to the journal."""
    root = Path(journal)
    (root / PAYLOADS).mkdir(parents=True, exist_ok=True)

    def probe_one(spec: ServerSpec):
        try:
            return spec, probe_server(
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
        except Exception as exc:  # noqa: BLE001 - one bad target must not stop the tick
            return spec, _unreachable(spec, exc)

    with ThreadPoolExecutor(max_workers=MAX_CONCURRENT_SERVERS) as pool:
        probed = list(pool.map(probe_one, config.servers))

    entries: list[WatchEntry] = []
    for spec, probe in probed:
        entries.extend(
            _entries_for(spec, probe, root=root, instance_header=instance_header)
        )
    _append(root, entries)
    return entries


def _unreachable(spec: ServerSpec, exc: Exception):
    from .models import ProbeResult

    return ProbeResult(
        name=spec.name,
        url=spec.url,
        status="unreachable",
        captured_at=datetime.now(UTC).isoformat(timespec="seconds"),
        error=f"{type(exc).__name__}: {exc}",
    )


def _entries_for(
    spec: ServerSpec, probe, *, root: Path, instance_header: str | None
) -> list[WatchEntry]:
    if probe.status != "ok" or not probe.methods:
        return [
            WatchEntry(
                captured_at=probe.captured_at,
                server=spec.name,
                url=spec.url,
                method="tools/list",
                digest="",
                item_count=0,
                status=probe.status,
                error=probe.error,
                negotiated_protocol=probe.negotiated_protocol,
            )
        ]

    entries: list[WatchEntry] = []
    for method in probe.methods:
        drift = analyse_method(
            probe.samples,
            method,
            instance_header=instance_header,
            protocol=probe.negotiated_protocol,
        )
        ok = [s for s in probe.samples if s.method == method and not s.error and s.body]
        items = items_of(ok[0].payload(), method) if ok else []
        # The first successful sample stands for the tick. Whatever else the
        # burst saw is carried by intra_tick_*, not silently averaged in.
        dig = digest(items) if ok else ""
        if dig:
            _store_payload(root, dig, spec, method, items, probe.captured_at)
        entries.append(
            WatchEntry(
                captured_at=probe.captured_at,
                server=spec.name,
                url=spec.url,
                method=method,
                digest=dig,
                item_count=len(items),
                status=probe.status if ok else "unreachable",
                intra_tick_drift_rate=drift.drift_rate,
                intra_tick_variants=drift.variant_count,
                samples=drift.samples,
                ok_samples=drift.ok_samples,
                negotiated_protocol=probe.negotiated_protocol,
                error=None if ok else _first_failure(drift, probe),
            )
        )
    return entries


def _first_failure(drift, probe) -> str | None:
    """Why this tick has no catalog: the commonest sample failure, else the probe's."""
    if drift.failure_reasons:
        return drift.failure_reasons[0].reason
    return probe.error


def _store_payload(
    root: Path, dig: str, spec: ServerSpec, method: str, items: list[Any], captured_at: str
) -> None:
    """Keep one copy of each distinct catalog so a change stays diffable.

    Written once per digest: the journal stays a list of hashes, and the bytes
    behind any change can still be recovered months later.
    """
    path = root / PAYLOADS / f"{dig}.json"
    if path.exists():
        return
    path.write_text(
        json.dumps(
            {
                "digest": dig,
                "server": spec.name,
                "url": spec.url,
                "method": method,
                "first_seen": captured_at,
                "tool_version": __version__,
                "spec_version": SPEC_VERSION,
                "items": items,
            },
            indent=2,
            sort_keys=True,
        )
        + "\n"
    )


def _append(root: Path, entries: list[WatchEntry]) -> None:
    root.mkdir(parents=True, exist_ok=True)
    with (root / JOURNAL).open("a", encoding="utf-8") as handle:
        for entry in entries:
            handle.write(json.dumps(asdict(entry), sort_keys=True) + "\n")


# ---------------------------------------------------------------------------
# report
# ---------------------------------------------------------------------------


def read_journal(journal: str | Path) -> list[WatchEntry]:
    path = Path(journal) / JOURNAL
    if not path.exists():
        return []
    return [
        WatchEntry.from_json(json.loads(line))
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def build_watch_report(journal: str | Path) -> WatchReport:
    entries = read_journal(journal)
    grouped: dict[tuple[str, str, str], list[WatchEntry]] = {}
    for entry in entries:
        grouped.setdefault((entry.server, entry.url, entry.method), []).append(entry)

    series: list[WatchSeries] = []
    for (server, url, method), group in sorted(grouped.items()):
        group.sort(key=lambda e: e.captured_at)
        series.append(_series_for(server, url, method, group))
    return WatchReport(journal=str(journal), series=series)


def _series_for(server: str, url: str, method: str, group: list[WatchEntry]) -> WatchSeries:
    usable = [e for e in group if e.digest]
    variants: dict[str, WatchVariant] = {}
    for entry in usable:
        variant = variants.get(entry.digest)
        if variant is None:
            variants[entry.digest] = WatchVariant(
                digest=entry.digest,
                first_seen=entry.captured_at,
                last_seen=entry.captured_at,
                occurrences=1,
                item_count=entry.item_count,
            )
        else:
            variant.last_seen = entry.captured_at
            variant.occurrences += 1

    changes = sum(
        1
        for previous, current in itertools.pairwise(usable)
        if previous.digest != current.digest
    )

    longest = run = 0
    for previous, current in itertools.pairwise(usable):
        run = run + 1 if previous.digest == current.digest else 0
        longest = max(longest, run)

    return WatchSeries(
        server=server,
        url=url,
        method=method,
        ticks=len(group),
        ok_ticks=len(usable),
        distinct_digests=len(variants),
        changes=changes,
        first_tick=group[0].captured_at,
        last_tick=group[-1].captured_at,
        # In ticks, not in time: ticks are only as regular as whatever schedules
        # them, so reporting a duration here would invent a precision the
        # journal does not have.
        longest_stable_run=longest + 1 if usable else 0,
        variants=sorted(variants.values(), key=lambda v: (-v.occurrences, v.first_seen)),
        errors=sorted({e.error for e in group if e.error}),
    )

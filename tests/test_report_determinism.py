"""`report` over the same snapshot must yield identical output twice, offline."""

from __future__ import annotations

from pathlib import Path

import pytest
from fixture_server import fixture_server

from prefix_drift.analysis import build_report
from prefix_drift.probe import probe_server
from prefix_drift.render import render
from prefix_drift.snapshot import find_runs, read_snapshot, run_dir, write_snapshot
from prefix_drift.tokens import TokenCounter

ASSUMPTIONS = {"samples": 5, "connections": 2, "interval_ms": 0}
# Loopback fixture: the politeness defaults just make the suite slow.
FAST = {"interval_ms": 0, "timeout_ms": 5_000, "retry_base_delay": 0.0, "rate_per_sec": 500.0}


def snapshot_a_run(root: Path, mode: str = "order_drift") -> Path:
    with fixture_server(mode) as url:
        probe = probe_server(
            url, name="fixture", samples=5, connections=2, **FAST
        )
    directory = run_dir(root, probe.name, probe.url, probe.captured_at)
    write_snapshot(directory, probe, ASSUMPTIONS)
    return directory


@pytest.mark.parametrize("fmt", ["table", "json", "md", "csv"])
def test_report_is_byte_identical_across_runs(tmp_path: Path, frozen_pricing, fmt: str) -> None:
    directory = snapshot_a_run(tmp_path / "snapshots")
    outputs = []
    for i in range(2):
        probe, assumptions = read_snapshot(directory)
        counter = TokenCounter(
            model="test-model", mode="estimate", cache_path=tmp_path / f"cache-{i}.json"
        )
        report = build_report(
            probe,
            assumptions=assumptions,
            counter=counter,
            pricing=frozen_pricing,
            sessions_per_day=1000,
        )
        outputs.append(render([report], fmt))
    assert outputs[0] == outputs[1]


def test_snapshot_round_trip_preserves_raw_bytes(tmp_path: Path) -> None:
    with fixture_server("content_drift") as url:
        probe = probe_server(
            url, name="fixture", samples=4, connections=1, **FAST
        )
    directory = run_dir(tmp_path, probe.name, probe.url, probe.captured_at)
    write_snapshot(directory, probe, ASSUMPTIONS)

    restored, assumptions = read_snapshot(directory)
    assert assumptions == ASSUMPTIONS
    assert restored.negotiated_protocol == probe.negotiated_protocol
    assert restored.methods == probe.methods
    original = sorted((s.method, s.index, s.connection, s.body) for s in probe.samples)
    round_tripped = sorted((s.method, s.index, s.connection, s.body) for s in restored.samples)
    assert original == round_tripped


def test_offline_report_matches_the_live_analysis(tmp_path: Path, frozen_pricing) -> None:
    """The snapshot is the dataset: re-analysing it must reach the same verdict."""
    with fixture_server("order_drift") as url:
        probe = probe_server(
            url, name="fixture", samples=5, connections=2, **FAST
        )
    live = build_report(probe, assumptions=ASSUMPTIONS, counter=None, pricing=None)

    directory = run_dir(tmp_path, probe.name, probe.url, probe.captured_at)
    write_snapshot(directory, probe, ASSUMPTIONS)
    restored, assumptions = read_snapshot(directory)
    offline = build_report(restored, assumptions=assumptions, counter=None, pricing=None)

    assert live.headline is not None and offline.headline is not None
    assert offline.headline.classification == live.headline.classification
    assert offline.headline.drift_rate == live.headline.drift_rate
    assert offline.headline.unique_digests == live.headline.unique_digests


def test_find_runs_accepts_a_run_dir_or_a_tree(tmp_path: Path) -> None:
    root = tmp_path / "snapshots"
    first = snapshot_a_run(root, "stable")
    assert find_runs(first) == [first]
    runs = find_runs(root)
    assert first in runs

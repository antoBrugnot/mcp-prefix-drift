"""Watch mode: one tick per invocation, analysis across ticks.

The unit under test is deliberately stateless. A tick appends to a journal and
exits; nothing has to stay running for days, and a machine that reboots loses
nothing but the ticks it did not take.
"""

from __future__ import annotations

import json
from pathlib import Path

import yaml
from fixture_server import fixture_server

from prefix_drift.campaign import load_campaign
from prefix_drift.watch import build_watch_report, read_journal, tick

TICK_KWARGS = {
    "samples": 1,
    "interval_ms": 0,
    "timeout_ms": 5_000,
    "rate_per_sec": 500.0,
    "connections": 1,
}


def manifest_for(tmp_path: Path, url: str) -> Path:
    path = tmp_path / "servers.yaml"
    path.write_text(yaml.safe_dump({"servers": [{"name": "fixture", "url": url}]}))
    return load_campaign(path) and path


def test_a_tick_appends_one_entry_per_method(tmp_path: Path) -> None:
    journal = tmp_path / "journal"
    with fixture_server("stable") as url:
        config = load_campaign(manifest_for(tmp_path, url))
        tick(config, journal=journal, **TICK_KWARGS)

    entries = read_journal(journal)
    assert {e.method for e in entries} == {"tools/list", "prompts/list"}
    assert all(e.server == "fixture" for e in entries)
    assert all(len(e.digest) == 64 for e in entries)
    assert all(e.item_count > 0 for e in entries)


def test_ticks_accumulate_and_never_rewrite_history(tmp_path: Path) -> None:
    journal = tmp_path / "journal"
    with fixture_server("stable") as url:
        config = load_campaign(manifest_for(tmp_path, url))
        tick(config, journal=journal, **TICK_KWARGS)
        first = (journal / "journal.jsonl").read_text()
        tick(config, journal=journal, **TICK_KWARGS)

    text = (journal / "journal.jsonl").read_text()
    assert text.startswith(first)
    assert len(read_journal(journal)) == 4


def test_an_unchanged_catalog_reports_no_change(tmp_path: Path) -> None:
    journal = tmp_path / "journal"
    with fixture_server("stable") as url:
        config = load_campaign(manifest_for(tmp_path, url))
        tick(config, journal=journal, **TICK_KWARGS)
        tick(config, journal=journal, **TICK_KWARGS)

    series = next(
        s for s in build_watch_report(journal).series if s.method == "tools/list"
    )
    assert series.ticks == 2
    assert series.distinct_digests == 1
    assert series.changes == 0


def test_a_catalog_that_changes_between_ticks_is_counted_once_per_change(
    tmp_path: Path,
) -> None:
    """count_drift alternates per call, so one sample per tick alternates per tick."""
    journal = tmp_path / "journal"
    with fixture_server("count_drift") as url:
        config = load_campaign(manifest_for(tmp_path, url))
        for _ in range(3):
            tick(config, journal=journal, **TICK_KWARGS)

    series = next(
        s for s in build_watch_report(journal).series if s.method == "tools/list"
    )
    assert series.ticks == 3
    assert series.distinct_digests == 2
    assert series.changes == 2
    assert [v.occurrences for v in series.variants] == [2, 1]


def test_payloads_are_stored_once_per_digest_so_changes_stay_diffable(
    tmp_path: Path,
) -> None:
    journal = tmp_path / "journal"
    with fixture_server("count_drift") as url:
        config = load_campaign(manifest_for(tmp_path, url))
        for _ in range(3):
            tick(config, journal=journal, **TICK_KWARGS)

    stored = sorted((journal / "payloads").glob("*.json"))
    digests = {e.digest for e in read_journal(journal) if e.method == "tools/list"}
    assert {p.stem for p in stored} >= digests
    body = json.loads(stored[0].read_text())
    assert "items" in body and isinstance(body["items"], list)


def test_an_unreachable_target_is_journalled_rather_than_dropped(tmp_path: Path) -> None:
    journal = tmp_path / "journal"
    config = load_campaign(manifest_for(tmp_path, "http://127.0.0.1:9/mcp"))
    tick(config, journal=journal, **TICK_KWARGS)

    entries = read_journal(journal)
    assert len(entries) == 1
    assert entries[0].status == "unreachable"
    assert entries[0].digest == ""
    assert entries[0].error


def test_watch_cli_ticks_then_reports(tmp_path: Path) -> None:
    from typer.testing import CliRunner

    from prefix_drift.cli import EXIT_OK, app

    runner = CliRunner()
    journal = tmp_path / "journal"
    common = ["--samples", "1", "--connections", "1", "--interval", "0",
              "--timeout", "5000", "--rate", "500"]
    with fixture_server("count_drift") as url:
        manifest = manifest_for(tmp_path, url)
        for _ in range(3):
            result = runner.invoke(
                app, ["watch", str(manifest), "--journal", str(journal), *common]
            )
            assert result.exit_code == EXIT_OK, result.stdout

    report = runner.invoke(app, ["watch-report", str(journal), "--format", "json"])
    assert report.exit_code == EXIT_OK
    payload = json.loads(report.stdout)
    tools = next(s for s in payload["series"] if s["method"] == "tools/list")
    assert tools["ticks"] == 3
    assert tools["changes"] == 2
    assert tools["distinct_digests"] == 2


def test_watch_report_table_names_what_changed_and_when(tmp_path: Path) -> None:
    from typer.testing import CliRunner

    from prefix_drift.cli import EXIT_OK, app

    runner = CliRunner()
    journal = tmp_path / "journal"
    with fixture_server("count_drift") as url:
        config = load_campaign(manifest_for(tmp_path, url))
        for _ in range(2):
            tick(config, journal=journal, **TICK_KWARGS)

    result = runner.invoke(app, ["watch-report", str(journal)])
    assert result.exit_code == EXIT_OK
    assert "tools/list" in result.stdout
    assert "changes" in result.stdout
    # Ticks are irregular by construction, so runs are counted in ticks.
    assert "ticks" in result.stdout

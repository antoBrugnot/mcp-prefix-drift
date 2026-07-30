"""CLI surface and campaign mode."""

from __future__ import annotations

import json
from pathlib import Path

import yaml
from conftest import FIXTURES
from fixture_server import fixture_server
from typer.testing import CliRunner

from prefix_drift.campaign import load_campaign, run_campaign
from prefix_drift.cli import EXIT_DRIFT_THRESHOLD, EXIT_OK, EXIT_UNREACHABLE, app
from prefix_drift.tokens import TokenCounter

runner = CliRunner()

COMMON = [
    "--samples", "4",
    "--connections", "1",
    "--interval", "0",
    "--timeout", "5000",
    "--rate", "500",
    "--tokens", "estimate",
    "--pricing", str(FIXTURES / "pricing.toml"),
]


def test_version_reports_the_target_spec() -> None:
    result = runner.invoke(app, ["version"])
    assert result.exit_code == EXIT_OK
    assert "2026-07-28" in result.stdout


def test_audit_exits_zero_on_a_drifting_server() -> None:
    """Spec §8: audit is a measurement, not a gate. Drift is not a failure."""
    with fixture_server("order_drift") as url:
        result = runner.invoke(app, ["audit", url, *COMMON, "--format", "json"])
    assert result.exit_code == EXIT_OK
    payload = json.loads(result.stdout)
    server = payload["servers"][0]
    assert server["status"] == "ok"
    headline = next(d for d in server["drift"] if d["method"] == "tools/list")
    assert headline["classification"] == "order_drift"
    assert headline["drift_rate"] > 0


def test_session_per_sample_flag_surfaces_per_session_drift() -> None:
    with fixture_server("session_drift") as url:
        default = runner.invoke(app, ["audit", url, *COMMON, "--format", "json"])
        reconnecting = runner.invoke(
            app, ["audit", url, *COMMON, "--format", "json", "--session-per-sample"]
        )
    assert default.exit_code == EXIT_OK
    assert reconnecting.exit_code == EXIT_OK

    def headline_of(result):
        server = json.loads(result.stdout)["servers"][0]
        return server, next(d for d in server["drift"] if d["method"] == "tools/list")

    server, drift = headline_of(default)
    assert drift["classification"] == "stable"
    assert server["assumptions"]["session_per_sample"] is False

    server, drift = headline_of(reconnecting)
    assert drift["classification"] == "order_drift"
    assert server["assumptions"]["session_per_sample"] is True


def test_campaign_passes_session_per_sample_through(tmp_path: Path) -> None:
    with fixture_server("session_drift") as url:
        config = load_campaign_from_url(url)
        reports = run_campaign(
            config,
            out_dir=tmp_path / "out",
            samples=4,
            connections=1,
            interval_ms=0,
            timeout_ms=5_000,
            rate_per_sec=500.0,
            counter=TokenCounter(model="test-model", mode="estimate"),
            session_per_sample=True,
        )
    drift = next(d for d in reports[0].drift if d.method == "tools/list")
    assert drift.classification == "order_drift"
    assert reports[0].assumptions["session_per_sample"] is True


def write_manifest(tmp_path: Path, url: str, defaults: dict) -> Path:
    path = tmp_path / "servers.yaml"
    path.write_text(
        yaml.safe_dump({"servers": [{"name": "fixture", "url": url}], "defaults": defaults})
    )
    return path


CAMPAIGN_COMMON = [
    "--interval", "0",
    "--timeout", "5000",
    "--rate", "500",
    "--tokens", "off",
    "--connections", "1",
]


def campaign_assumptions(out_dir: Path) -> dict:
    return json.loads((out_dir / "results.json").read_text())["servers"][0]["assumptions"]


def test_explicit_samples_flag_beats_the_manifest_defaults(tmp_path: Path) -> None:
    with fixture_server("stable") as url:
        manifest = write_manifest(tmp_path, url, {"samples": 9})
        result = runner.invoke(
            app,
            ["campaign", str(manifest), "--out-dir", str(tmp_path / "out"),
             "--samples", "3", *CAMPAIGN_COMMON],
        )
    assert result.exit_code == EXIT_OK
    assert campaign_assumptions(tmp_path / "out")["samples"] == 3


def test_manifest_defaults_still_apply_when_the_flag_is_absent(tmp_path: Path) -> None:
    with fixture_server("stable") as url:
        manifest = write_manifest(tmp_path, url, {"samples": 9})
        result = runner.invoke(
            app,
            ["campaign", str(manifest), "--out-dir", str(tmp_path / "out"), *CAMPAIGN_COMMON],
        )
    assert result.exit_code == EXIT_OK
    assert campaign_assumptions(tmp_path / "out")["samples"] == 9


def test_session_per_sample_can_be_turned_off_against_a_manifest_that_enables_it(
    tmp_path: Path,
) -> None:
    with fixture_server("stable") as url:
        manifest = write_manifest(tmp_path, url, {"samples": 3, "session_per_sample": True})
        result = runner.invoke(
            app,
            ["campaign", str(manifest), "--out-dir", str(tmp_path / "out"),
             "--no-session-per-sample", *CAMPAIGN_COMMON],
        )
    assert result.exit_code == EXIT_OK
    assert campaign_assumptions(tmp_path / "out")["session_per_sample"] is False


def load_campaign_from_url(url: str):
    import tempfile

    data = {"servers": [{"name": "fixture", "url": url}]}
    path = Path(tempfile.mkdtemp()) / "servers.yaml"
    path.write_text(yaml.safe_dump(data))
    return load_campaign(path)


def test_fail_over_drift_is_opt_in_and_exits_three() -> None:
    with fixture_server("order_drift") as url:
        result = runner.invoke(
            app, ["audit", url, *COMMON, "--format", "json", "--fail-over-drift", "0.1"]
        )
    assert result.exit_code == EXIT_DRIFT_THRESHOLD


def test_fail_over_drift_passes_a_stable_server() -> None:
    with fixture_server("stable") as url:
        result = runner.invoke(
            app, ["audit", url, *COMMON, "--format", "json", "--fail-over-drift", "0.1"]
        )
    assert result.exit_code == EXIT_OK


def test_unreachable_server_exits_two() -> None:
    result = runner.invoke(
        app,
        ["audit", "http://127.0.0.1:1/mcp", "--samples", "1", "--connections", "1",
         "--interval", "0", "--timeout", "1000", "--tokens", "off", "--format", "json"],
    )
    assert result.exit_code == EXIT_UNREACHABLE


def test_bad_header_is_rejected() -> None:
    result = runner.invoke(app, ["audit", "http://example.invalid/mcp", "--header", "nope"])
    assert result.exit_code != EXIT_OK
    assert "K=V" in result.output


def test_missing_auth_env_is_rejected_before_any_request() -> None:
    result = runner.invoke(
        app, ["audit", "http://example.invalid/mcp", "--auth-env", "PREFIXDRIFT_NOT_SET"]
    )
    assert result.exit_code != EXIT_OK
    assert "PREFIXDRIFT_NOT_SET" in result.output


def test_audit_writes_a_snapshot_and_report_reads_it_offline(tmp_path: Path) -> None:
    snapshot_dir = tmp_path / "snapshots"
    with fixture_server("content_drift") as url:
        audit = runner.invoke(
            app, ["audit", url, *COMMON, "--format", "json", "--snapshot", str(snapshot_dir)]
        )
    assert audit.exit_code == EXIT_OK

    # The server is gone now; `report` must still work.
    replay = runner.invoke(
        app,
        ["report", str(snapshot_dir), "--format", "json", "--tokens", "estimate",
         "--pricing", str(FIXTURES / "pricing.toml")],
    )
    assert replay.exit_code == EXIT_OK
    offline = json.loads(replay.stdout)["servers"][0]
    headline = next(d for d in offline["drift"] if d["method"] == "tools/list")
    assert headline["classification"] == "content_drift"


def test_out_writes_to_a_file(tmp_path: Path) -> None:
    target = tmp_path / "nested" / "out.csv"
    with fixture_server("stable") as url:
        result = runner.invoke(
            app, ["audit", url, *COMMON, "--format", "csv", "--out", str(target)]
        )
    assert result.exit_code == EXIT_OK
    assert target.read_text().splitlines()[0].startswith("name,url,status")


def test_campaign_emits_all_artifacts_and_survives_a_dead_target(tmp_path: Path) -> None:
    with fixture_server("order_drift") as good_url:
        config_path = tmp_path / "servers.yaml"
        config_path.write_text(
            yaml.safe_dump(
                {
                    "servers": [
                        {"name": "healthy", "url": good_url, "notes": "fixture"},
                        {"name": "dead", "url": "http://127.0.0.1:1/mcp"},
                    ],
                    "defaults": {"samples": 4, "connections": 1, "interval": 0, "timeout": 2000},
                }
            )
        )
        config = load_campaign(config_path)
        counter = TokenCounter(
            model="test-model", mode="estimate", cache_path=tmp_path / "cache.json"
        )
        from prefix_drift.pricing import load_pricing

        reports = run_campaign(
            config,
            out_dir=tmp_path / "out",
            counter=counter,
            pricing=load_pricing(FIXTURES / "pricing.toml"),
            sessions_per_day=1000,
        )

    statuses = {r.name: r.status for r in reports}
    assert statuses == {"healthy": "ok", "dead": "unreachable"}

    out = tmp_path / "out"
    for artifact in ("report.md", "results.csv", "results.json", "manifest.json"):
        assert (out / artifact).exists(), artifact

    manifest = json.loads((out / "manifest.json").read_text())
    assert manifest["spec_version"] == "2026-07-28"
    assert manifest["assumptions"]["sessions_per_day"] == 1000
    assert manifest["assumptions"]["max_concurrent_servers"] == 2
    assert len(manifest["servers"]) == 2

    # Every raw response was snapshotted under snapshots/<name>/<stamp>/.
    runs = list((out / "snapshots").glob("*/*/manifest.json"))
    assert len(runs) == 2

    csv_text = (out / "results.csv").read_text()
    assert "monthly_waste_usd::test-expensive" in csv_text
    assert "unreachable" in csv_text

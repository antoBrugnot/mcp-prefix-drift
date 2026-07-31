"""Catalog variance across identities, as opposed to across requests.

A server can be perfectly byte-stable for every caller and still hand each of
them a different catalog. That costs a shared prefix cache everything and costs
a per-identity cache nothing, so it is worth naming separately from drift.
"""

from __future__ import annotations

import csv
import io
import json
import os
from pathlib import Path

import yaml
from fixture_server import fixture_server

from prefix_drift.campaign import load_campaign, run_campaign
from prefix_drift.render import render

RUN_KWARGS = {
    "samples": 3,
    "connections": 1,
    "interval_ms": 0,
    "timeout_ms": 5_000,
    "rate_per_sec": 500.0,
}


def manifest(tmp_path: Path, url: str, identities: list[dict]) -> Path:
    path = tmp_path / "servers.yaml"
    path.write_text(
        yaml.safe_dump(
            {"servers": [{"name": "fixture", "url": url, "identities": identities}]}
        )
    )
    return path


IDENTITIES = [
    {"name": "anonymous"},
    {"name": "member", "auth_env": "FIXTURE_TOKEN"},
]


def test_identities_are_parsed_from_the_manifest(tmp_path: Path) -> None:
    config = load_campaign(manifest(tmp_path, "https://example.invalid/mcp", IDENTITIES))
    spec = config.servers[0]
    assert [i.name for i in spec.identities] == ["anonymous", "member"]
    assert spec.identities[1].auth_env == "FIXTURE_TOKEN"


def test_a_scoped_catalog_is_reported_as_disagreeing_between_identities(
    tmp_path: Path,
) -> None:
    os.environ["FIXTURE_TOKEN"] = "secret"
    try:
        with fixture_server("identity_scoped") as url:
            config = load_campaign(manifest(tmp_path, url, IDENTITIES))
            reports = run_campaign(config, out_dir=tmp_path / "out", **RUN_KWARGS)
    finally:
        del os.environ["FIXTURE_TOKEN"]

    report = reports[0]
    assert [i.name for i in report.identities] == ["anonymous", "member"]
    assert [i.item_count for i in report.identities] == [3, 4]
    assert len({i.digest for i in report.identities}) == 2
    assert report.identity_disagreement is True
    # Each identity is still internally stable: this is not drift.
    headline = next(d for d in report.drift if d.method == "tools/list")
    assert headline.classification == "stable"


def test_identical_catalogs_across_identities_are_not_flagged(tmp_path: Path) -> None:
    os.environ["FIXTURE_TOKEN"] = "secret"
    try:
        with fixture_server("stable") as url:
            config = load_campaign(manifest(tmp_path, url, IDENTITIES))
            reports = run_campaign(config, out_dir=tmp_path / "out", **RUN_KWARGS)
    finally:
        del os.environ["FIXTURE_TOKEN"]

    report = reports[0]
    assert len({i.digest for i in report.identities}) == 1
    assert report.identity_disagreement is False


def test_a_server_without_identities_reports_none(tmp_path: Path) -> None:
    with fixture_server("stable") as url:
        path = tmp_path / "servers.yaml"
        path.write_text(yaml.safe_dump({"servers": [{"name": "fixture", "url": url}]}))
        reports = run_campaign(
            load_campaign(path), out_dir=tmp_path / "out", **RUN_KWARGS
        )
    assert reports[0].identities == []
    assert reports[0].identity_disagreement is False


def test_renderers_name_the_identity_that_differs(tmp_path: Path) -> None:
    os.environ["FIXTURE_TOKEN"] = "secret"
    try:
        with fixture_server("identity_scoped") as url:
            config = load_campaign(manifest(tmp_path, url, IDENTITIES))
            reports = run_campaign(config, out_dir=tmp_path / "out", **RUN_KWARGS)
    finally:
        del os.environ["FIXTURE_TOKEN"]

    for fmt in ("table", "md"):
        text = render(reports, fmt)
        assert "member" in text
        assert "anonymous" in text
        assert "identity" in text.lower()

    row = next(iter(csv.DictReader(io.StringIO(render(reports, "csv")))))
    assert row["identities_observed"] == "2"
    assert row["identity_disagreement"] == "True"


def test_every_identity_is_snapshotted_not_just_the_first(tmp_path: Path) -> None:
    """A figure per identity needs a dataset per identity (DISCLOSURE.md rule 3)."""
    os.environ["FIXTURE_TOKEN"] = "secret"
    try:
        with fixture_server("identity_scoped") as url:
            config = load_campaign(manifest(tmp_path, url, IDENTITIES))
            run_campaign(config, out_dir=tmp_path / "out", **RUN_KWARGS)
    finally:
        del os.environ["FIXTURE_TOKEN"]

    runs = sorted(p for p in (tmp_path / "out" / "snapshots").glob("*/*") if p.is_dir())
    names = {p.parent.name for p in runs}
    assert names == {"fixture-anonymous", "fixture-member"}
    for run in runs:
        manifest_json = json.loads((run / "manifest.json").read_text())
        assert manifest_json["identity"] in {"anonymous", "member"}
        assert (run / "samples" / "tools-list").exists()

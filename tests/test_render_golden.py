"""Golden-file tests for each output format.

Regenerate deliberately, never casually:

    PREFIXDRIFT_UPDATE_GOLDEN=1 pytest tests/test_render_golden.py

and read the diff before committing it. These files are the contract for anyone
parsing `--format csv` or `--format json`.
"""

from __future__ import annotations

import csv
import io
import os
from pathlib import Path

import pytest
from conftest import GOLDEN, TOOLS, make_sample

from prefix_drift.analysis import build_report
from prefix_drift.models import ProbeResult, Sample
from prefix_drift.render import render

FORMATS = ["table", "json", "md", "csv"]
EXTENSION = {"table": "txt", "json": "json", "md": "md", "csv": "csv"}


def build_fixture_report(counter, pricing):
    """A drifting server, fixed inputs, no clock and no network."""
    rotated = [TOOLS[1], TOOLS[0]]
    samples = [
        make_sample(0, TOOLS, instance="replica-a"),
        make_sample(1, rotated, instance="replica-b"),
        make_sample(2, TOOLS, instance="replica-a"),
        make_sample(3, rotated, instance="replica-b"),
    ]
    probe = ProbeResult(
        name="example-docs",
        url="https://mcp.example.com/mcp",
        status="ok",
        captured_at="2026-01-01T00:00:00+00:00",
        samples=samples,
        methods=["tools/list"],
        server_info={"name": "example-docs", "version": "2.1.0"},
        negotiated_protocol="2026-07-28",
        requests_made=12,
    )
    report = build_report(
        probe,
        assumptions={"samples": 4, "connections": 2, "interval_ms": 500},
        counter=counter,
        pricing=pricing,
        sessions_per_day=1000,
    )
    # The real value is an absolute path, which would pin the golden to one
    # machine. The golden exists to pin the output *format*.
    report.assumptions["pricing_file"] = "tests/fixtures/pricing.toml"
    return report


@pytest.mark.parametrize("fmt", FORMATS)
def test_golden(fmt: str, estimate_counter, frozen_pricing) -> None:
    report = build_fixture_report(estimate_counter, frozen_pricing)
    rendered = render([report], fmt)

    path: Path = GOLDEN / f"drifting-server.{EXTENSION[fmt]}"
    if os.environ.get("PREFIXDRIFT_UPDATE_GOLDEN"):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(rendered)
        pytest.skip(f"regenerated {path}")

    assert path.exists(), f"missing golden {path}; run with PREFIXDRIFT_UPDATE_GOLDEN=1"
    assert rendered == path.read_text()


@pytest.mark.parametrize("fmt", FORMATS)
def test_render_is_deterministic(fmt: str, estimate_counter, frozen_pricing) -> None:
    a = render([build_fixture_report(estimate_counter, frozen_pricing)], fmt)
    b = render([build_fixture_report(estimate_counter, frozen_pricing)], fmt)
    assert a == b


def test_wording_never_blames_the_client_side_cache(estimate_counter, frozen_pricing) -> None:
    """Spec §3: measure whether the server makes caching possible, nothing more."""
    report = build_fixture_report(estimate_counter, frozen_pricing)
    for fmt in FORMATS:
        text = render([report], fmt).lower()
        assert "broke your cache" not in text
        assert "invalidated your cache" not in text
    md = render([report], "md")
    assert "cannot reuse its prefix" in md
    assert "Projection, not measurement" in md


def build_mostly_failed_report(counter, pricing):
    """One successful sample out of five: a shortfall, not a stability finding."""
    samples = [make_sample(0, TOOLS, instance="replica-a")]
    samples += [
        Sample(
            index=i,
            method="tools/list",
            connection=0,
            captured_at="2026-01-01T00:00:00+00:00",
            elapsed_ms=0.0,
            status=0,
            headers={},
            body="",
            error="TransportError: HTTP 503 from https://mcp.example.com/mcp",
        )
        for i in range(1, 5)
    ]
    probe = ProbeResult(
        name="flaky-docs",
        url="https://mcp.example.com/mcp",
        status="ok",
        captured_at="2026-01-01T00:00:00+00:00",
        samples=samples,
        methods=["tools/list"],
        server_info={"name": "flaky-docs", "version": "1.0.0"},
        negotiated_protocol="2026-07-28",
        requests_made=6,
    )
    return build_report(
        probe,
        assumptions={"samples": 5, "connections": 4},
        counter=counter,
        pricing=pricing,
        sessions_per_day=1000,
    )


@pytest.mark.parametrize("fmt", ["table", "md"])
def test_failed_samples_are_visible_with_their_reason(
    fmt: str, estimate_counter, frozen_pricing
) -> None:
    text = render([build_mostly_failed_report(estimate_counter, frozen_pricing)], fmt)
    assert "4 failed" in text
    assert "HTTP 503" in text


@pytest.mark.parametrize("fmt", ["table", "md"])
def test_one_survivor_is_never_reported_as_byte_stable(
    fmt: str, estimate_counter, frozen_pricing
) -> None:
    text = render([build_mostly_failed_report(estimate_counter, frozen_pricing)], fmt)
    assert "insufficient_samples" in text
    assert "byte-stable across all samples" not in text


@pytest.mark.parametrize("fmt", ["table", "md"])
def test_stable_verdict_says_how_many_samples_it_rests_on(
    fmt: str, estimate_counter, frozen_pricing
) -> None:
    """Two survivors out of five is a stability result, but not one about five samples."""
    samples = [make_sample(i, TOOLS, instance="replica-a") for i in range(2)]
    samples += [
        Sample(
            index=i,
            method="tools/list",
            connection=0,
            captured_at="2026-01-01T00:00:00+00:00",
            elapsed_ms=0.0,
            status=0,
            headers={},
            body="",
            error="TransportError: ReadTimeout",
        )
        for i in range(2, 5)
    ]
    probe = ProbeResult(
        name="flaky-docs",
        url="https://mcp.example.com/mcp",
        status="ok",
        captured_at="2026-01-01T00:00:00+00:00",
        samples=samples,
        methods=["tools/list"],
        negotiated_protocol="2026-07-28",
    )
    report = build_report(
        probe,
        assumptions={"samples": 5},
        counter=estimate_counter,
        pricing=frozen_pricing,
        sessions_per_day=1000,
    )
    text = render([report], fmt)
    assert "stable" in text
    assert "byte-stable across all samples" not in text
    assert "2 samples that returned a catalog" in text


def test_csv_carries_failed_samples_and_top_failure_reason(
    estimate_counter, frozen_pricing
) -> None:
    csv_text = render([build_mostly_failed_report(estimate_counter, frozen_pricing)], "csv")
    rows = list(csv.DictReader(io.StringIO(csv_text)))
    assert rows[0]["failed_samples"] == "4"
    assert rows[0]["classification"] == "insufficient_samples"
    assert "HTTP 503" in rows[0]["top_failure_reason"]


def test_estimate_mode_is_labelled_as_an_estimate(estimate_counter, frozen_pricing) -> None:
    report = build_fixture_report(estimate_counter, frozen_pricing)
    assert report.catalog is not None
    assert report.catalog.token_source == "offline-estimate"
    assert any("OFFLINE ESTIMATE" in note for note in report.catalog.notes)


def test_projection_prints_its_formula_and_provenance(estimate_counter, frozen_pricing) -> None:
    report = build_fixture_report(estimate_counter, frozen_pricing)
    assert len(report.projections) == 2
    for projection in report.projections:
        assert "drift_rate" in projection.formula
        assert "sessions/day" in projection.formula
        assert projection.source
        assert projection.retrieved_on
    assert report.assumptions["sessions_per_day"] == 1000

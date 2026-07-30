from __future__ import annotations

import json

from prefix_drift.metrics import (
    CONTENT_DRIFT,
    COUNT_DRIFT,
    INSUFFICIENT_SAMPLES,
    ORDER_DRIFT,
    STABLE,
    analyse_method,
    classify,
)
from prefix_drift.models import Sample

TOOL_A = {"name": "a", "description": "alpha", "inputSchema": {"type": "object"}}
TOOL_B = {"name": "b", "description": "beta", "inputSchema": {"type": "object"}}


def make_sample(index: int, tools: list[dict], *, instance: str = "r0", **extra) -> Sample:
    result = {"tools": tools, **extra}
    body = json.dumps({"jsonrpc": "2.0", "id": index, "result": result}, separators=(",", ":"))
    return Sample(
        index=index,
        method="tools/list",
        connection=0,
        captured_at="2026-07-29T00:00:00+00:00",
        elapsed_ms=1.0,
        status=200,
        headers={"x-served-by": instance},
        body=body,
    )


# -- classify ---------------------------------------------------------------


def test_classify_order_drift() -> None:
    label, detail = classify([TOOL_A, TOOL_B], [TOOL_B, TOOL_A])
    assert label == ORDER_DRIFT
    assert "different array order" in detail


def test_classify_count_drift() -> None:
    label, detail = classify([TOOL_A], [TOOL_A, TOOL_B])
    assert label == COUNT_DRIFT
    assert "'b'" in detail


def test_classify_content_drift_reports_the_field() -> None:
    changed = {**TOOL_A, "description": "alpha v2"}
    label, detail = classify([TOOL_A], [changed])
    assert label == CONTENT_DRIFT
    assert "description" in detail


def test_classify_key_order_only_is_content_drift_with_a_named_cause() -> None:
    reordered = {k: TOOL_A[k] for k in reversed(list(TOOL_A))}
    label, detail = classify([TOOL_A], [reordered])
    assert label == CONTENT_DRIFT
    assert "key order differs" in detail


def test_classify_truncates_detail() -> None:
    long_tool = {**TOOL_A, "description": "x" * 4000}
    _, detail = classify([TOOL_A], [long_tool])
    assert len(detail) <= 500


# -- analyse_method ---------------------------------------------------------


def test_stable_catalog_has_zero_drift_rate() -> None:
    samples = [make_sample(i, [TOOL_A, TOOL_B], ttlMs=300_000) for i in range(5)]
    drift = analyse_method(samples, "tools/list")
    assert drift.classification == STABLE
    assert drift.drift_rate == 0.0
    assert drift.unique_digests == 1
    assert drift.item_count == 2
    assert drift.hints.ttl_ms_present is True
    assert drift.hints.ttl_ms_consistent is True


def test_drift_rate_formula_matches_spec() -> None:
    # 4 samples, 2 distinct catalogs -> (2 - 1) / 4
    samples = [
        make_sample(0, [TOOL_A, TOOL_B]),
        make_sample(1, [TOOL_B, TOOL_A]),
        make_sample(2, [TOOL_A, TOOL_B]),
        make_sample(3, [TOOL_A, TOOL_B]),
    ]
    drift = analyse_method(samples, "tools/list")
    assert drift.unique_digests == 2
    assert drift.drift_rate == 0.25
    assert drift.classification == ORDER_DRIFT
    assert drift.events[0].occurrences == 1
    assert drift.events[0].first_seen_sample == 1


def test_cross_instance_disagreement_is_its_own_finding() -> None:
    samples = [
        make_sample(0, [TOOL_A, TOOL_B], instance="r0"),
        make_sample(1, [TOOL_B, TOOL_A], instance="r1"),
        make_sample(2, [TOOL_A, TOOL_B], instance="r0"),
        make_sample(3, [TOOL_B, TOOL_A], instance="r1"),
    ]
    drift = analyse_method(samples, "tools/list")
    assert {i.instance for i in drift.instances} == {
        "x-served-by=r0",
        "x-served-by=r1",
    }
    assert all(i.internally_stable for i in drift.instances)
    assert drift.cross_instance_disagreement is True


def test_absent_hints_are_a_finding_not_an_error() -> None:
    samples = [make_sample(i, [TOOL_A]) for i in range(3)]
    drift = analyse_method(samples, "tools/list", protocol="2025-06-18")
    assert drift.hints.ttl_ms_present is False
    assert drift.hints.cache_scope_present is False
    assert any("2025-06-18" in note for note in drift.hints.notes)


def test_replicas_disagreeing_on_ttl_flags_inconsistent_hints() -> None:
    samples = [
        make_sample(0, [TOOL_A], instance="r0", ttlMs=60_000),
        make_sample(1, [TOOL_A], instance="r1", ttlMs=300_000),
    ]
    drift = analyse_method(samples, "tools/list")
    assert drift.hints.inconsistent_hints is True
    assert drift.hints.ttl_ms_consistent is False


def make_failed_sample(index: int, error: str) -> Sample:
    return Sample(
        index=index,
        method="tools/list",
        connection=0,
        captured_at="2026-07-29T00:00:00+00:00",
        elapsed_ms=0.0,
        status=0,
        headers={},
        body="",
        error=error,
    )


def test_failed_samples_are_counted_not_fatal() -> None:
    samples = [make_sample(i, [TOOL_A]) for i in range(3)]
    samples.append(make_failed_sample(3, "TransportError: HTTP 503"))
    drift = analyse_method(samples, "tools/list")
    assert drift.samples == 4
    assert drift.ok_samples == 3
    assert drift.failed_samples == 1
    assert drift.classification == STABLE


def test_failed_samples_record_why_they_failed() -> None:
    samples = [make_sample(i, [TOOL_A]) for i in range(2)]
    samples += [
        make_failed_sample(2, "TransportError: HTTP 503"),
        make_failed_sample(3, "ReadTimeout: timed out"),
        make_failed_sample(4, "TransportError: HTTP 503"),
    ]
    drift = analyse_method(samples, "tools/list")
    assert drift.failed_samples == 3
    assert [(f.reason, f.count) for f in drift.failure_reasons] == [
        ("TransportError: HTTP 503", 2),
        ("ReadTimeout: timed out", 1),
    ]


def test_failure_reasons_are_truncated() -> None:
    samples = [make_sample(0, [TOOL_A]), make_failed_sample(1, "TransportError: " + "x" * 4000)]
    drift = analyse_method(samples, "tools/list")
    assert len(drift.failure_reasons[0].reason) <= 500


def test_a_stable_catalog_needs_at_least_two_successful_samples() -> None:
    """One survivor out of twenty is not a byte-stability measurement."""
    samples = [make_sample(0, [TOOL_A])]
    samples += [make_failed_sample(i, "TransportError: HTTP 503") for i in range(1, 20)]
    drift = analyse_method(samples, "tools/list")
    assert drift.ok_samples == 1
    assert drift.classification == INSUFFICIENT_SAMPLES
    assert drift.item_count == 1


def test_drift_still_wins_over_insufficient_samples() -> None:
    """Two successful samples that disagree is a measurement, not a shortfall."""
    samples = [make_sample(0, [TOOL_A, TOOL_B]), make_sample(1, [TOOL_B, TOOL_A])]
    samples += [make_failed_sample(i, "TransportError: HTTP 503") for i in range(2, 20)]
    drift = analyse_method(samples, "tools/list")
    assert drift.classification == ORDER_DRIFT


def test_no_usable_samples_yields_empty_report() -> None:
    drift = analyse_method([], "tools/list")
    assert drift.samples == 0
    assert drift.classification == INSUFFICIENT_SAMPLES
    assert drift.drift_rate == 0.0

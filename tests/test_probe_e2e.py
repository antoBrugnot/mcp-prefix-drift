"""End-to-end against the fixture server: every mode must be detected."""

from __future__ import annotations

import pytest
from fixture_server import fixture_server

from prefix_drift.analysis import baseline_tools, build_report
from prefix_drift.metrics import CONTENT_DRIFT, COUNT_DRIFT, ORDER_DRIFT, STABLE
from prefix_drift.probe import probe_server

PROBE_KWARGS = {
    "samples": 6,
    "interval_ms": 0,
    "timeout_ms": 5_000,
    # The politeness defaults (2 req/s, 1s retry backoff) are correct against
    # real infrastructure and pointless against a loopback fixture.
    "retry_base_delay": 0.0,
    "rate_per_sec": 500.0,
}


def run(mode: str, *, connections: int = 1, **overrides):
    with fixture_server(mode) as url:
        return probe_server(url, connections=connections, **(PROBE_KWARGS | overrides))


def headline(probe):
    report = build_report(probe, assumptions={}, counter=None, pricing=None)
    drift = report.headline
    assert drift is not None
    return drift


def test_stable_server_is_byte_stable() -> None:
    probe = run("stable")
    assert probe.status == "ok"
    assert probe.negotiated_protocol == "2026-07-28"
    assert probe.methods == ["tools/list", "prompts/list"]
    drift = headline(probe)
    assert drift.classification == STABLE
    assert drift.drift_rate == 0.0
    assert drift.item_count == 3
    assert drift.hints.ttl_ms_present is True
    assert drift.hints.ttl_ms_values == [300_000]


def test_sse_transport_is_parsed() -> None:
    with fixture_server("stable", sse=True) as url:
        probe = probe_server(url, connections=1, **PROBE_KWARGS)
    assert probe.status == "ok"
    drift = headline(probe)
    assert drift.classification == STABLE
    assert drift.item_count == 3


@pytest.mark.parametrize(
    ("mode", "expected"),
    [
        ("order_drift", ORDER_DRIFT),
        ("content_drift", CONTENT_DRIFT),
        ("count_drift", COUNT_DRIFT),
        ("key_order_drift", CONTENT_DRIFT),
    ],
)
def test_each_defect_is_classified(mode: str, expected: str) -> None:
    drift = headline(run(mode))
    assert drift.classification == expected
    assert drift.drift_rate > 0.0
    assert drift.variant_count > 1
    assert drift.events and drift.events[0].detail


def test_per_session_catalogs_look_stable_when_sessions_are_reused() -> None:
    """The blind spot, stated as a test rather than left implicit.

    A server that resolves its catalog once per session returns identical bytes
    for every sample taken on that session. Reusing one session therefore cannot
    see the drift a reconnecting client would pay for.
    """
    drift = headline(run("session_drift", connections=1))
    assert drift.classification == STABLE
    assert drift.variant_count == 1


def test_session_per_sample_sees_per_session_catalogs() -> None:
    drift = headline(run("session_drift", connections=1, session_per_sample=True))
    assert drift.classification == ORDER_DRIFT
    assert drift.variant_count > 1
    # One replica throughout: the drift cannot be attributed to load balancing.
    assert len(drift.instances) == 1


def test_session_per_sample_reconnects_once_per_sample() -> None:
    probe = run("stable", connections=1, samples=4, session_per_sample=True)
    assert probe.status == "ok"
    drift = headline(probe)
    assert drift.ok_samples == 4
    # 4 samples x (initialize + initialized + tools/list + prompts/list).
    assert probe.requests_made == 16


def test_session_per_sample_warns_when_the_budget_cannot_cover_the_samples() -> None:
    probe = run("stable", connections=1, samples=40, session_per_sample=True, request_budget=10)
    assert probe.truncated is True
    assert probe.status == "ok"


def test_a_server_that_negotiates_down_is_probed_on_its_own_version() -> None:
    """github-mcp-server binds the session to the version the client asked for.

    Sending the negotiated version back — which the spec calls for — then gets
    "invalid session" on every later request. Reopening with the server's own
    version is the only interoperable move.
    """
    probe = run("version_downgrade", connections=1)
    assert probe.status == "ok"
    assert probe.negotiated_protocol == "2025-11-25"
    drift = headline(probe)
    assert drift.ok_samples == 6
    assert drift.classification == STABLE


def test_key_order_drift_names_key_ordering_as_the_cause() -> None:
    drift = headline(run("key_order_drift"))
    assert any("key order differs" in e.detail for e in drift.events)


def test_replica_disagreement_is_reported_per_instance() -> None:
    drift = headline(run("replica_disagreement", connections=3))
    assert len(drift.instances) == 3
    assert all(i.internally_stable for i in drift.instances)
    assert drift.cross_instance_disagreement is True


def test_hint_inconsistency_is_detected() -> None:
    drift = headline(run("hint_inconsistent"))
    assert drift.hints.ttl_ms_present is True
    assert drift.hints.ttl_ms_consistent is False
    assert drift.hints.inconsistent_hints is True


def test_missing_hints_reported_in_protocol_context() -> None:
    probe = run("no_hints")
    drift = headline(probe)
    assert drift.hints.ttl_ms_present is False
    assert drift.hints.cache_scope_present is False
    assert any("2026-07-28" in note for note in drift.hints.notes)


def test_unreachable_server_is_recorded_not_raised() -> None:
    # Port 1 on loopback: nothing listens, connection refused.
    probe = probe_server(
        "http://127.0.0.1:1/mcp",
        connections=2,
        samples=2,
        interval_ms=0,
        timeout_ms=1_000,
        retry_base_delay=0.0,
        rate_per_sec=500.0,
    )
    assert probe.status == "unreachable"
    assert probe.error
    assert probe.samples == []


def test_request_budget_is_enforced() -> None:
    probe = run("stable", connections=1, samples=40, request_budget=10)
    assert probe.truncated is True
    assert probe.requests_made <= 10


def test_prompts_list_is_also_sampled() -> None:
    probe = run("stable")
    methods = {s.method for s in probe.samples}
    assert methods == {"tools/list", "prompts/list"}
    report = build_report(probe, assumptions={}, counter=None, pricing=None)
    assert [d.method for d in report.drift] == ["tools/list", "prompts/list"]


def test_baseline_tools_preserves_server_order() -> None:
    probe = run("stable")
    names = [t["name"] for t in baseline_tools(probe)]
    assert names == ["search_documents", "fetch_document", "list_collections"]

"""Prefix-stability metrics, drift classification and cache-hint hygiene."""

from __future__ import annotations

from collections import Counter
from typing import Any

from .canon import canonical, content_hash, digest, items_of
from .models import DriftEvent, FailureReason, HintReport, InstanceDrift, MethodDrift, Sample
from .probe import instance_of

DIFF_TRUNCATE = 500

STABLE = "stable"
ORDER_DRIFT = "order_drift"
CONTENT_DRIFT = "content_drift"
COUNT_DRIFT = "count_drift"
INSUFFICIENT_SAMPLES = "insufficient_samples"

# Worst-first. `count_drift` outranks the others because a differing item count
# means the client's prefix cannot be reused at all, under any ordering fix.
SEVERITY = [COUNT_DRIFT, CONTENT_DRIFT, ORDER_DRIFT, STABLE]

# Byte-stability is a claim about two responses being equal. Below this many
# successful samples there is no pair to compare, so the run reports a shortfall
# rather than `stable` — the same principle as `truncated: true` in DISCLOSURE.md.
MIN_SAMPLES_FOR_STABILITY = 2


def _name_of(item: Any) -> str:
    if isinstance(item, dict):
        for key in ("name", "uri", "title"):
            value = item.get(key)
            if isinstance(value, str):
                return value
    return "<unnamed>"


def classify(baseline: list[Any], variant: list[Any]) -> tuple[str, str]:
    """Label how `variant` differs from `baseline`, plus a truncated detail."""
    if len(baseline) != len(variant):
        detail = (
            f"item count {len(baseline)} -> {len(variant)}; "
            f"added={sorted({_name_of(i) for i in variant} - {_name_of(i) for i in baseline})} "
            f"removed={sorted({_name_of(i) for i in baseline} - {_name_of(i) for i in variant})}"
        )
        return COUNT_DRIFT, detail[:DIFF_TRUNCATE]

    baseline_canon = [canonical(i) for i in baseline]
    variant_canon = [canonical(i) for i in variant]
    if Counter(baseline_canon) == Counter(variant_canon):
        moved = [
            f"{_name_of(baseline[i])}@{i}->{variant_canon.index(baseline_canon[i])}"
            for i in range(len(baseline))
            if baseline_canon[i] != variant_canon[i]
        ]
        detail = "same items, different array order: " + ", ".join(moved[:8])
        return ORDER_DRIFT, detail[:DIFF_TRUNCATE]

    return CONTENT_DRIFT, _first_divergence(baseline, variant)[:DIFF_TRUNCATE]


def _first_divergence(baseline: list[Any], variant: list[Any]) -> str:
    """Field-level description of the first index whose bytes differ."""
    key = "item"
    for index, (left, right) in enumerate(zip(baseline, variant, strict=False)):
        if canonical(left) == canonical(right):
            continue
        label = f"{key}[{index}] ({_name_of(left)})"
        if content_hash(left) == content_hash(right):
            return (
                f"{label}: identical content, JSON key order differs "
                f"({list(left)[:6]} -> {list(right)[:6]}). "
                "A caching client still re-pays: the bytes are not equal."
            )
        if not isinstance(left, dict) or not isinstance(right, dict):
            return f"{label}: {canonical(left)[:200]} != {canonical(right)[:200]}"
        parts: list[str] = []
        for field in sorted(set(left) | set(right)):
            lv, rv = left.get(field, "<absent>"), right.get(field, "<absent>")
            if canonical(lv) != canonical(rv):
                parts.append(f"{field}: {canonical(lv)[:120]} != {canonical(rv)[:120]}")
        return f"{label}: " + "; ".join(parts)
    return "arrays differ but no per-item divergence found (structural difference)"


def _failure_reasons(samples: list[Sample]) -> list[FailureReason]:
    """Group the errors of the samples that never produced a catalog.

    A failed sample is data: without the reason on the report, a run that kept
    one sample out of twenty reads exactly like a run where nothing went wrong.
    """
    counts = Counter(
        (s.error or "unknown error")[:DIFF_TRUNCATE] for s in samples if s.error or not s.body
    )
    return [
        FailureReason(reason=reason, count=count)
        for reason, count in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))
    ]


def _hint_report(
    samples: list[Sample], instances: dict[int, str], protocol: str | None
) -> HintReport:
    report = HintReport()
    ttl_by_instance: dict[str, set[str]] = {}
    scope_by_instance: dict[str, set[str]] = {}
    ttl_seen: list[Any] = []
    scope_seen: list[Any] = []

    for sample in samples:
        payload = sample.payload()
        inst = instances.get(id(sample), "unknown")
        if "ttlMs" in payload:
            report.ttl_ms_present = True
            value = payload["ttlMs"]
            if value not in ttl_seen:
                ttl_seen.append(value)
            ttl_by_instance.setdefault(inst, set()).add(canonical(value))
        if "cacheScope" in payload:
            report.cache_scope_present = True
            value = payload["cacheScope"]
            if value not in scope_seen:
                scope_seen.append(value)
            scope_by_instance.setdefault(inst, set()).add(canonical(value))

    report.ttl_ms_values = ttl_seen
    report.cache_scope_values = scope_seen
    report.ttl_ms_consistent = len(ttl_seen) <= 1
    report.cache_scope_consistent = len(scope_seen) <= 1

    disagree = any(len(v) > 1 for v in ttl_by_instance.values()) or any(
        len(v) > 1 for v in scope_by_instance.values()
    )
    across = len({next(iter(v)) for v in ttl_by_instance.values() if v}) > 1 or (
        len({next(iter(v)) for v in scope_by_instance.values() if v}) > 1
    )
    report.inconsistent_hints = bool(disagree or across)

    if not report.ttl_ms_present and not report.cache_scope_present:
        report.notes.append(
            "No ttlMs or cacheScope on any sample. Absence is a finding, not an error: "
            f"the server responded on protocol version {protocol or 'unknown'}, and these "
            "fields were added in 2026-07-28."
        )
    if report.inconsistent_hints:
        report.notes.append(
            "Replicas disagree on cache hints. A TTL that varies by instance is "
            "effectively unusable regardless of its values."
        )
    return report


def analyse_method(
    samples: list[Sample],
    method: str,
    *,
    instance_header: str | None = None,
    protocol: str | None = None,
) -> MethodDrift:
    """Compute drift metrics for one list method over all its samples."""
    method_samples = [s for s in samples if s.method == method]
    ok = [s for s in method_samples if not s.error and s.body]
    failed = len(method_samples) - len(ok)

    instances = {id(s): instance_of(s.headers, instance_header) for s in ok}

    drift = MethodDrift(
        method=method,
        samples=len(method_samples),
        ok_samples=len(ok),
        failed_samples=failed,
        unique_digests=0,
        variant_count=0,
        drift_rate=0.0,
        classification=STABLE,
    )
    drift.failure_reasons = _failure_reasons(method_samples)
    if len(ok) < MIN_SAMPLES_FOR_STABILITY:
        drift.classification = INSUFFICIENT_SAMPLES
    if not ok:
        drift.hints = _hint_report(ok, instances, protocol)
        return drift

    digests: list[str] = []
    item_lists: dict[str, list[Any]] = {}
    first_seen: dict[str, int] = {}
    for sample in ok:
        items = items_of(sample.payload(), method)
        dig = digest(items)
        digests.append(dig)
        item_lists.setdefault(dig, items)
        first_seen.setdefault(dig, sample.index)

    counts = Counter(digests)
    order = list(dict.fromkeys(digests))  # first-seen order
    baseline_digest = order[0]
    baseline_items = item_lists[baseline_digest]

    drift.unique_digests = len(order)
    drift.variant_count = len(order)
    # Straight from spec §4.1. Denominator is the requested sample count, so the
    # figure answers "what fraction of samples met a new catalog?", not "what
    # fraction of pairs differed".
    #
    # Read "sample" literally. By default the probe opens `--connections`
    # sessions and reuses them, so a sample is a request on a live session, not
    # a reconnect: a server that resolves its catalog once at `initialize` is
    # byte-stable here and still costs a reconnecting client its prefix. Only
    # `--session-per-sample` makes a sample a reconnect.
    drift.drift_rate = (len(order) - 1) / len(method_samples) if method_samples else 0.0
    drift.item_count = len(baseline_items)

    for position, dig in enumerate(order[1:], start=1):
        label, detail = classify(baseline_items, item_lists[dig])
        drift.events.append(
            DriftEvent(
                variant=position,
                digest=dig,
                classification=label,
                first_seen_sample=first_seen[dig],
                occurrences=counts[dig],
                detail=detail,
            )
        )

    labels = {e.classification for e in drift.events}
    if labels:
        # Two samples that disagree is a measurement, so an observed drift
        # outranks the sample shortfall even when most samples failed.
        drift.classification = next(s for s in SEVERITY if s in labels)

    per_instance: dict[str, list[str]] = {}
    for sample, dig in zip(ok, digests, strict=True):
        per_instance.setdefault(instances[id(sample)], []).append(dig)
    for inst, digs in sorted(per_instance.items()):
        unique = len(set(digs))
        drift.instances.append(
            InstanceDrift(
                instance=inst,
                samples=len(digs),
                unique_digests=unique,
                internally_stable=unique == 1,
            )
        )
    # The costly-and-common pattern: every replica is self-consistent, but they
    # do not agree with each other.
    drift.cross_instance_disagreement = (
        len(drift.instances) > 1
        and all(i.internally_stable for i in drift.instances)
        and len({next(iter(set(d))) for d in per_instance.values()}) > 1
    )

    drift.hints = _hint_report(ok, instances, protocol)
    return drift


def analyse(
    samples: list[Sample],
    methods: list[str],
    *,
    instance_header: str | None = None,
    protocol: str | None = None,
) -> list[MethodDrift]:
    """Analyse every method, keeping tools/list first as the headline."""
    ordered = [m for m in ("tools/list", "prompts/list", "resources/list") if m in methods]
    ordered += [m for m in methods if m not in ordered]
    return [
        analyse_method(samples, m, instance_header=instance_header, protocol=protocol)
        for m in ordered
    ]

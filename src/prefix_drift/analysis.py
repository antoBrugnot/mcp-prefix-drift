"""Assemble a ServerReport from captured samples. No network access."""

from __future__ import annotations

from typing import Any

from .canon import items_of
from .metrics import analyse
from .models import ProbeResult, ServerReport
from .pricing import Pricing
from .projection import project_all
from .tokens import TokenCounter, catalog_cost


def baseline_tools(probe: ProbeResult) -> list[dict[str, Any]]:
    """The first successfully observed tools/list array, in server order."""
    for sample in sorted(probe.samples, key=lambda s: (s.index, s.connection)):
        if sample.method != "tools/list" or sample.error or not sample.body:
            continue
        items = items_of(sample.payload(), "tools/list")
        if items:
            return [i for i in items if isinstance(i, dict)]
    return []


def build_report(
    probe: ProbeResult,
    *,
    assumptions: dict[str, Any],
    counter: TokenCounter | None = None,
    pricing: Pricing | None = None,
    models: list[str] | None = None,
    sessions_per_day: int | None = None,
    instance_header: str | None = None,
) -> ServerReport:
    report = ServerReport(
        name=probe.name,
        url=probe.url,
        status=probe.status,
        captured_at=probe.captured_at,
        negotiated_protocol=probe.negotiated_protocol,
        server_info=probe.server_info,
        methods=probe.methods,
        error=probe.error,
        truncated=probe.truncated,
        assumptions=dict(assumptions),
    )
    if probe.status != "ok" and not probe.samples:
        return report

    report.drift = analyse(
        probe.samples,
        probe.methods or sorted({s.method for s in probe.samples}),
        instance_header=instance_header,
        protocol=probe.negotiated_protocol,
    )

    tools = baseline_tools(probe)
    if counter is not None:
        report.catalog = catalog_cost(tools, counter)
        counter.flush()

    headline = report.headline
    if report.catalog and pricing is not None and headline is not None:
        per_day = sessions_per_day if sessions_per_day is not None else pricing.sessions_per_day
        report.assumptions.setdefault("sessions_per_day", per_day)
        report.assumptions.setdefault("days_per_month", pricing.days_per_month)
        report.assumptions.setdefault("pricing_file", str(pricing.path))
        report.projections = project_all(
            drift_rate=headline.drift_rate,
            catalog_tokens=report.catalog.total_tokens,
            sessions_per_day=per_day,
            days_per_month=pricing.days_per_month,
            prices=pricing.select(models),
        )
    return report

"""Output renderers: table, json, md, csv.

Wording rule (spec §3), enforced by review not by code: never claim the server
broke anyone's cache. The client decides whether to honour ttlMs. What this tool
observes is whether a catalog is byte-stable, i.e. whether a caching client
*could* reuse its prefix.
"""

from __future__ import annotations

import csv
import io
import json
from typing import Any

from rich.console import Console
from rich.table import Table

from .models import CatalogCost, MethodDrift, ServerReport
from .projection import DISCLAIMER

VERDICT = {
    "stable": "byte-stable across all samples",
    "order_drift": "not byte-stable: same tools, different array order",
    "content_drift": "not byte-stable: tool content differs between samples",
    "count_drift": "not byte-stable: tool count differs between samples",
}


def verdict_line(drift: MethodDrift) -> str:
    if drift.classification == "insufficient_samples":
        return (
            f"only {drift.ok_samples} of {drift.samples} samples returned a catalog - "
            "too few to compare, so this run says nothing about byte-stability."
        )
    base = VERDICT.get(drift.classification, drift.classification)
    if drift.classification == "stable":
        if drift.failed_samples:
            # "across all samples" would claim the failed ones agreed too.
            return (
                f"byte-stable across the {drift.ok_samples} samples that returned a "
                f"catalog ({drift.failed_samples} of {drift.samples} failed) - "
                "a caching client can reuse its prefix."
            )
        return f"{base} - a caching client can reuse its prefix."
    return f"{base}, so a caching client cannot reuse its prefix."


# ---------------------------------------------------------------------------
# table
# ---------------------------------------------------------------------------


def render_table(reports: list[ServerReport]) -> str:
    buffer = io.StringIO()
    console = Console(file=buffer, width=100, highlight=False, soft_wrap=False)

    for report in reports:
        console.print()
        console.rule(f"[bold]{report.name}[/bold]")
        console.print(f"url                 {report.url}")
        console.print(f"status              {report.status}")
        console.print(f"captured            {report.captured_at}")
        console.print(f"MCP-Protocol-Version {report.negotiated_protocol or 'not reported'}")
        if report.server_info:
            info = report.server_info
            console.print(
                f"server              {info.get('name', '?')} {info.get('version', '')}".rstrip()
            )
        if report.status != "ok":
            console.print(f"[red]unreachable:[/red] {report.error}")
            continue
        if report.truncated:
            console.print(
                "[yellow]note[/yellow]            request budget reached; "
                "fewer samples than requested were taken"
            )

        drift_table = Table(title="Prefix stability", title_justify="left", show_lines=False)
        drift_table.add_column("method")
        drift_table.add_column("items", justify="right")
        drift_table.add_column("ok/samples", justify="right")
        drift_table.add_column("variants", justify="right")
        drift_table.add_column("drift_rate", justify="right")
        drift_table.add_column("classification")
        for drift in report.drift:
            drift_table.add_row(
                drift.method,
                str(drift.item_count),
                f"{drift.ok_samples}/{drift.samples}",
                str(drift.variant_count),
                f"{drift.drift_rate:.3f}",
                drift.classification,
            )
        console.print(drift_table)

        headline = report.headline
        if headline:
            console.print(f"[bold]tools/list:[/bold] {verdict_line(headline)}")
            console.print(
                "drift_rate = (unique_digests - 1) / samples = "
                f"({headline.unique_digests} - 1) / {headline.samples} = {headline.drift_rate:.3f}"
            )

        for drift in report.drift:
            if not drift.failure_reasons:
                continue
            console.print(
                f"\n[bold]{drift.method} failed samples[/bold] "
                f"[yellow]{drift.failed_samples} failed[/yellow] of {drift.samples} requested"
            )
            for failure in drift.failure_reasons:
                console.print(f"  {failure.count}x {failure.reason}")

        for drift in report.drift:
            if not drift.events:
                continue
            console.print(f"\n[bold]{drift.method} drift events[/bold]")
            for event in drift.events:
                # Parentheses, not brackets: rich would parse [content_drift] as
                # a markup tag and silently drop the classification.
                console.print(
                    f"  variant {event.variant} ({event.classification}) "
                    f"first seen at sample {event.first_seen_sample}, "
                    f"seen {event.occurrences}x, digest {event.digest[:12]}"
                )
                if event.detail:
                    console.print(f"    {event.detail}")

        for drift in report.drift:
            if len(drift.instances) <= 1:
                continue
            inst_table = Table(
                title=f"{drift.method} by observed instance",
                title_justify="left",
            )
            inst_table.add_column("instance")
            inst_table.add_column("samples", justify="right")
            inst_table.add_column("variants", justify="right")
            inst_table.add_column("internally stable")
            for inst in drift.instances:
                inst_table.add_row(
                    inst.instance,
                    str(inst.samples),
                    str(inst.unique_digests),
                    "yes" if inst.internally_stable else "no",
                )
            console.print(inst_table)
            if drift.cross_instance_disagreement:
                console.print(
                    "[yellow]finding[/yellow] each observed instance is internally "
                    "stable but they disagree with each other."
                )

        if len(report.identities) > 1:
            identity_table = Table(
                title="tools/list by identity", title_justify="left"
            )
            identity_table.add_column("identity")
            identity_table.add_column("status")
            identity_table.add_column("tools", justify="right")
            identity_table.add_column("digest")
            for identity in report.identities:
                identity_table.add_row(
                    identity.name,
                    identity.status,
                    str(identity.item_count),
                    identity.digest[:12] or "-",
                )
            console.print(identity_table)
            if report.identity_disagreement:
                console.print(
                    "[yellow]finding[/yellow] identities are served different "
                    "catalogs. Each one may still be byte-stable for its own "
                    "caller: a per-identity prefix cache works, a shared one "
                    "cannot."
                )

        for drift in report.drift:
            hints = drift.hints
            console.print(f"\n[bold]{drift.method} cache hints[/bold]")
            console.print(
                f"  ttlMs       present={hints.ttl_ms_present} "
                f"consistent={hints.ttl_ms_consistent} values={hints.ttl_ms_values}"
            )
            console.print(
                f"  cacheScope  present={hints.cache_scope_present} "
                f"consistent={hints.cache_scope_consistent} values={hints.cache_scope_values}"
            )
            if hints.inconsistent_hints:
                console.print("  [yellow]inconsistent_hints[/yellow]")
            for note in hints.notes:
                console.print(f"  note: {note}")

        if report.catalog:
            console.print()
            console.print(_catalog_table(report.catalog))
            for note in report.catalog.notes:
                console.print(f"  note: {note}")

        if report.projections:
            console.print()
            proj = Table(title="Projected monthly re-billing", title_justify="left")
            proj.add_column("model")
            proj.add_column("$/month", justify="right")
            proj.add_column("formula")
            for p in report.projections:
                proj.add_row(p.model, f"${p.monthly_waste_usd:,.2f}", p.formula)
            console.print(proj)
            console.print(f"  {DISCLAIMER}")
            for p in report.projections:
                console.print(f"  prices: {p.model} from {p.source} (retrieved {p.retrieved_on})")
            console.print(f"  assumptions: {json.dumps(report.assumptions, sort_keys=True)}")

    return buffer.getvalue()


def _catalog_table(catalog: CatalogCost) -> Table:
    table = Table(title="Catalog weight (tool bloat)", title_justify="left")
    table.add_column("metric")
    table.add_column("value", justify="right")
    table.add_row("token source", catalog.token_source)
    table.add_row("model", catalog.model)
    table.add_row("tools", str(catalog.tool_count))
    table.add_row("total catalog tokens", f"{catalog.total_tokens:,}")
    table.add_row("mean tokens/tool", f"{catalog.mean_tokens:,.1f}")
    table.add_row("median tokens/tool", f"{catalog.median_tokens:,.1f}")
    table.add_row("schema tokens", f"{catalog.schema_tokens:,}")
    table.add_row("schema_share", f"{catalog.schema_share:.1%}")
    table.add_row("extra-field tokens", f"{catalog.extra_field_tokens:,}")
    table.add_row(
        "longest description",
        f"{catalog.longest_description_tool or '-'} ({catalog.longest_description_tokens:,} tok)",
    )
    for tool in catalog.heaviest:
        table.add_row(f"  heaviest: {tool.name}", f"{tool.tokens:,}")
    return table


# ---------------------------------------------------------------------------
# json / md / csv
# ---------------------------------------------------------------------------


def render_json(reports: list[ServerReport]) -> str:
    payload = {
        "disclaimer": DISCLAIMER,
        "servers": [r.to_json() for r in reports],
    }
    return json.dumps(payload, indent=2, sort_keys=True) + "\n"


def render_markdown(reports: list[ServerReport]) -> str:
    out: list[str] = ["# mcp-prefix-drift report", ""]
    out += [
        "*Prefix drift* — when a server's `tools/list` response is not byte-stable "
        "across calls or replicas, so a caching client cannot reuse its prompt prefix "
        "and re-pays for the whole catalog.",
        "",
        "## Ranked",
        "",
        "| server | status | drift_rate | classification | variants | catalog tokens "
        "| schema_share |",
        "| --- | --- | --- | --- | --- | --- | --- |",
    ]
    for report in _ranked(reports):
        headline = report.headline
        catalog = report.catalog
        out.append(
            "| {name} | {status} | {rate} | {cls} | {variants} | {tokens} | {share} |".format(
                name=report.name,
                status=report.status,
                rate=f"{headline.drift_rate:.3f}" if headline else "-",
                cls=headline.classification if headline else "-",
                variants=headline.variant_count if headline else "-",
                tokens=f"{catalog.total_tokens:,}" if catalog else "-",
                share=f"{catalog.schema_share:.1%}" if catalog else "-",
            )
        )

    for report in _ranked(reports):
        out += ["", f"## {report.name}", "", f"- url: `{report.url}`", f"- status: {report.status}"]
        out.append(f"- captured: {report.captured_at}")
        out.append(f"- MCP-Protocol-Version: {report.negotiated_protocol or 'not reported'}")
        if report.status != "ok":
            out.append(f"- error: {report.error}")
            continue
        if report.truncated:
            out.append("- note: request budget reached; fewer samples than requested were taken")
        for drift in report.drift:
            out += [
                "",
                f"### {drift.method}",
                "",
                f"- items: {drift.item_count}",
                f"- samples: {drift.ok_samples} ok / {drift.samples} requested",
                f"- variants: {drift.variant_count}",
                f"- drift_rate: {drift.drift_rate:.3f} "
                f"= ({drift.unique_digests} - 1) / {drift.samples}",
                f"- classification: `{drift.classification}` — {verdict_line(drift)}",
                *(
                    [f"- {drift.failed_samples} failed of {drift.samples} requested:"]
                    + [f"  - {f.count}x `{f.reason}`" for f in drift.failure_reasons]
                    if drift.failure_reasons
                    else []
                ),
                f"- ttlMs: present={drift.hints.ttl_ms_present} "
                f"consistent={drift.hints.ttl_ms_consistent} values={drift.hints.ttl_ms_values}",
                f"- cacheScope: present={drift.hints.cache_scope_present} "
                f"consistent={drift.hints.cache_scope_consistent} "
                f"values={drift.hints.cache_scope_values}",
            ]
            if drift.hints.inconsistent_hints:
                out.append("- **inconsistent_hints**: replicas disagree on cache hints")
            for note in drift.hints.notes:
                out.append(f"- note: {note}")
            if len(drift.instances) > 1:
                out += [
                    "",
                    "| instance | samples | variants | internally stable |",
                    "| --- | --- | --- | --- |",
                ]
                for inst in drift.instances:
                    out.append(
                        f"| `{inst.instance}` | {inst.samples} | {inst.unique_digests} | "
                        f"{'yes' if inst.internally_stable else 'no'} |"
                    )
                if drift.cross_instance_disagreement:
                    out.append("")
                    out.append(
                        "**Finding:** each observed instance is internally stable but they "
                        "disagree with each other."
                    )
            for event in drift.events:
                out += [
                    "",
                    f"- variant {event.variant} `{event.classification}` "
                    f"(first seen sample {event.first_seen_sample}, {event.occurrences}x, "
                    f"digest `{event.digest[:12]}`)",
                ]
                if event.detail:
                    out.append(f"  - {event.detail}")

        if len(report.identities) > 1:
            out += ["", "### tools/list by identity", "",
                    "| identity | status | tools | digest |", "| --- | --- | --- | --- |"]
            for identity in report.identities:
                out.append(
                    f"| {identity.name} | {identity.status} | {identity.item_count} | "
                    f"`{identity.digest[:12] or '-'}` |"
                )
            if report.identity_disagreement:
                out += ["", "**Finding:** identities are served different catalogs. Each one "
                        "may still be byte-stable for its own caller: a per-identity prefix "
                        "cache works, a shared one cannot."]

        if report.catalog:
            c = report.catalog
            out += [
                "",
                "### Catalog weight (tool bloat)",
                "",
                f"- token source: `{c.token_source}` (model `{c.model}`)",
                f"- tools: {c.tool_count}",
                f"- total catalog tokens: {c.total_tokens:,}",
                f"- mean / median tokens per tool: {c.mean_tokens:,.1f} / {c.median_tokens:,.1f}",
                f"- schema tokens: {c.schema_tokens:,} (schema_share {c.schema_share:.1%})",
                f"- extra-field tokens: {c.extra_field_tokens:,}",
                f"- longest description: `{c.longest_description_tool}` "
                f"({c.longest_description_tokens:,} tokens)",
                "",
                "| heaviest tool | tokens | description tokens |",
                "| --- | --- | --- |",
            ]
            for tool in c.heaviest:
                out.append(f"| `{tool.name}` | {tool.tokens:,} | {tool.description_tokens:,} |")
            for note in c.notes:
                out.append(f"- note: {note}")

        if report.projections:
            out += ["", "### Projected monthly re-billing", "", f"> {DISCLAIMER}", ""]
            out += ["| model | $/month | formula |", "| --- | --- | --- |"]
            for p in report.projections:
                out.append(f"| `{p.model}` | ${p.monthly_waste_usd:,.2f} | {p.formula} |")
            out.append("")
            for p in report.projections:
                out.append(f"- prices for `{p.model}`: {p.source} (retrieved {p.retrieved_on})")
            out.append(f"- assumptions: `{json.dumps(report.assumptions, sort_keys=True)}`")

    return "\n".join(out) + "\n"


CSV_FIELDS = [
    "name",
    "url",
    "status",
    "captured_at",
    "negotiated_protocol",
    "tools",
    "drift_rate",
    "classification",
    "variant_count",
    "unique_digests",
    "samples",
    "ok_samples",
    "failed_samples",
    "top_failure_reason",
    "cross_instance_disagreement",
    "instances_observed",
    "identities_observed",
    "identity_disagreement",
    "prompts_drift_rate",
    "resources_drift_rate",
    "ttl_ms_present",
    "ttl_ms_consistent",
    "cache_scope_present",
    "cache_scope_consistent",
    "inconsistent_hints",
    "catalog_tokens",
    "token_source",
    "mean_tokens_per_tool",
    "median_tokens_per_tool",
    "schema_tokens",
    "schema_share",
    "longest_description_tokens",
    "error",
]


def render_csv(reports: list[ServerReport]) -> str:
    models = sorted({p.model for r in reports for p in r.projections})
    fields = CSV_FIELDS + [f"monthly_waste_usd::{m}" for m in models]

    buffer = io.StringIO()
    # LF, not the csv module's default CRLF: output must be byte-identical across
    # platforms so `report` over one snapshot is reproducible (spec §9).
    writer = csv.DictWriter(
        buffer, fieldnames=fields, extrasaction="ignore", lineterminator="\n"
    )
    writer.writeheader()
    for report in _ranked(reports):
        writer.writerow(_csv_row(report, models))
    return buffer.getvalue()


def _method(report: ServerReport, method: str) -> MethodDrift | None:
    return next((d for d in report.drift if d.method == method), None)


def _csv_row(report: ServerReport, models: list[str]) -> dict[str, Any]:
    headline = report.headline
    prompts = _method(report, "prompts/list")
    resources = _method(report, "resources/list")
    catalog = report.catalog
    hints = headline.hints if headline else None
    row: dict[str, Any] = {
        "name": report.name,
        "url": report.url,
        "status": report.status,
        "captured_at": report.captured_at,
        "negotiated_protocol": report.negotiated_protocol or "",
        "tools": headline.item_count if headline else "",
        "drift_rate": f"{headline.drift_rate:.4f}" if headline else "",
        "classification": headline.classification if headline else "",
        "variant_count": headline.variant_count if headline else "",
        "unique_digests": headline.unique_digests if headline else "",
        "samples": headline.samples if headline else "",
        "ok_samples": headline.ok_samples if headline else "",
        "failed_samples": headline.failed_samples if headline else "",
        "top_failure_reason": (
            headline.failure_reasons[0].reason if headline and headline.failure_reasons else ""
        ),
        "cross_instance_disagreement": headline.cross_instance_disagreement if headline else "",
        "instances_observed": len(headline.instances) if headline else "",
        "identities_observed": len(report.identities),
        "identity_disagreement": report.identity_disagreement,
        "prompts_drift_rate": f"{prompts.drift_rate:.4f}" if prompts else "",
        "resources_drift_rate": f"{resources.drift_rate:.4f}" if resources else "",
        "ttl_ms_present": hints.ttl_ms_present if hints else "",
        "ttl_ms_consistent": hints.ttl_ms_consistent if hints else "",
        "cache_scope_present": hints.cache_scope_present if hints else "",
        "cache_scope_consistent": hints.cache_scope_consistent if hints else "",
        "inconsistent_hints": hints.inconsistent_hints if hints else "",
        "catalog_tokens": catalog.total_tokens if catalog else "",
        "token_source": catalog.token_source if catalog else "",
        "mean_tokens_per_tool": catalog.mean_tokens if catalog else "",
        "median_tokens_per_tool": catalog.median_tokens if catalog else "",
        "schema_tokens": catalog.schema_tokens if catalog else "",
        "schema_share": f"{catalog.schema_share:.4f}" if catalog else "",
        "longest_description_tokens": catalog.longest_description_tokens if catalog else "",
        "error": report.error or "",
    }
    waste = {p.model: p.monthly_waste_usd for p in report.projections}
    for model in models:
        row[f"monthly_waste_usd::{model}"] = f"{waste[model]:.2f}" if model in waste else ""
    return row


def _ranked(reports: list[ServerReport]) -> list[ServerReport]:
    """Order by measured drift, then catalog weight. Measurements, not grades."""

    def key(report: ServerReport) -> tuple[int, float, int, str]:
        headline = report.headline
        return (
            0 if report.status == "ok" else 1,
            -(headline.drift_rate if headline else 0.0),
            -(report.catalog.total_tokens if report.catalog else 0),
            report.name,
        )

    return sorted(reports, key=key)


def render(reports: list[ServerReport], fmt: str) -> str:
    if fmt == "json":
        return render_json(reports)
    if fmt == "md":
        return render_markdown(reports)
    if fmt == "csv":
        return render_csv(reports)
    if fmt == "table":
        return render_table(reports)
    raise ValueError(f"unknown format: {fmt}")


# ---------------------------------------------------------------------------
# watch
# ---------------------------------------------------------------------------

WATCH_CSV_FIELDS = [
    "server",
    "url",
    "method",
    "ticks",
    "ok_ticks",
    "distinct_digests",
    "changes",
    "longest_stable_run",
    "first_tick",
    "last_tick",
    "top_digest",
]


def render_watch(report: Any, fmt: str) -> str:
    """Render a WatchReport. Counts are in ticks, never in wall-clock time.

    A journal is only as regular as whatever schedules it, so converting runs to
    hours would invent a precision the data does not carry.
    """
    if fmt == "json":
        from dataclasses import asdict as _asdict

        return json.dumps(_asdict(report), indent=2, sort_keys=True) + "\n"

    if fmt == "csv":
        buffer = io.StringIO()
        writer = csv.DictWriter(
            buffer, fieldnames=WATCH_CSV_FIELDS, extrasaction="ignore", lineterminator="\n"
        )
        writer.writeheader()
        for s in report.series:
            writer.writerow(
                {
                    "server": s.server,
                    "url": s.url,
                    "method": s.method,
                    "ticks": s.ticks,
                    "ok_ticks": s.ok_ticks,
                    "distinct_digests": s.distinct_digests,
                    "changes": s.changes,
                    "longest_stable_run": s.longest_stable_run,
                    "first_tick": s.first_tick,
                    "last_tick": s.last_tick,
                    "top_digest": s.variants[0].digest[:12] if s.variants else "",
                }
            )
        return buffer.getvalue()

    if fmt == "md":
        out = ["# mcp-prefix-drift watch report", "", f"- journal: `{report.journal}`", ""]
        out += [
            "| server | method | ticks | ok | distinct | changes | longest stable run (ticks) |",
            "| --- | --- | --- | --- | --- | --- | --- |",
        ]
        for s in report.series:
            out.append(
                f"| {s.server} | `{s.method}` | {s.ticks} | {s.ok_ticks} | "
                f"{s.distinct_digests} | {s.changes} | {s.longest_stable_run} |"
            )
        for s in report.series:
            if s.distinct_digests <= 1 and not s.errors:
                continue
            out += ["", f"## {s.server} `{s.method}`", ""]
            for v in s.variants:
                out.append(
                    f"- `{v.digest[:12]}` {v.occurrences}x, {v.item_count} items, "
                    f"first {v.first_seen}, last {v.last_seen}"
                )
            for error in s.errors:
                out.append(f"- error: {error}")
        return "\n".join(out) + "\n"

    buffer = io.StringIO()
    console = Console(file=buffer, width=100, highlight=False, soft_wrap=False)
    table = Table(title=f"Catalog stability across ticks — {report.journal}", title_justify="left")
    table.add_column("server")
    table.add_column("method")
    table.add_column("ticks", justify="right")
    table.add_column("ok", justify="right")
    table.add_column("distinct", justify="right")
    table.add_column("changes", justify="right")
    table.add_column("longest stable run", justify="right")
    for s in report.series:
        table.add_row(
            s.server,
            s.method,
            str(s.ticks),
            str(s.ok_ticks),
            str(s.distinct_digests),
            str(s.changes),
            f"{s.longest_stable_run} ticks",
        )
    console.print(table)
    console.print(
        "Runs are counted in ticks, not hours: the journal is only as regular as "
        "whatever schedules it."
    )
    for s in report.series:
        if s.distinct_digests <= 1 and not s.errors:
            continue
        console.print(f"\n[bold]{s.server} {s.method}[/bold] {s.first_tick} -> {s.last_tick}")
        for v in s.variants:
            console.print(
                f"  {v.digest[:12]} seen {v.occurrences}x, {v.item_count} items, "
                f"first {v.first_seen}, last {v.last_seen}"
            )
        for error in s.errors:
            console.print(f"  [yellow]error[/yellow] {error}")
    return buffer.getvalue()

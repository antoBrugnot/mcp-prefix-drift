"""prefixdrift CLI.

Structured logging goes to stderr, results go to stdout, so `| jq` works.
"""

from __future__ import annotations

import logging
import os
import sys
from pathlib import Path
from typing import Optional

import typer

from . import SPEC_VERSION, __version__
from .analysis import build_report
from .campaign import load_campaign, run_campaign
from .models import ServerReport
from .pricing import PricingError, load_pricing
from .probe import probe_server
from .ratelimit import DEFAULT_RATE_PER_SEC, DEFAULT_REQUEST_BUDGET
from .render import render, render_watch
from .snapshot import find_runs, read_snapshot, run_dir, write_snapshot
from .tokens import TokenCounter, TokenCountingError
from .watch import build_watch_report, tick

app = typer.Typer(
    add_completion=False,
    no_args_is_help=True,
    help=(
        "Measure how much a remote MCP server's tool catalog costs its clients: "
        "prefix drift (is the catalog byte-stable?) and catalog weight (what does "
        "it cost to carry?). Diagnostic only - read-only discovery methods, never "
        "tools/call."
    ),
)

EXIT_OK = 0
EXIT_UNREACHABLE = 2
EXIT_DRIFT_THRESHOLD = 3

log = logging.getLogger("prefixdrift")


def _setup_logging(verbose: bool) -> None:
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format="%(levelname)s %(name)s %(message)s",
        stream=sys.stderr,
    )
    # httpx logs every request at INFO, which buries our own progress lines and
    # makes a 60-sample audit unreadable. Opt in with --verbose.
    for noisy in ("httpx", "httpcore", "anthropic"):
        logging.getLogger(noisy).setLevel(logging.DEBUG if verbose else logging.WARNING)


def _parse_headers(pairs: list[str] | None, auth_env: str | None) -> dict[str, str]:
    headers: dict[str, str] = {}
    for pair in pairs or []:
        if "=" not in pair:
            raise typer.BadParameter(f"--header expects K=V, got {pair!r}")
        key, value = pair.split("=", 1)
        headers[key.strip()] = value.strip()
    if auth_env:
        token = os.environ.get(auth_env)
        if not token:
            raise typer.BadParameter(f"--auth-env {auth_env} is not set in the environment")
        headers.setdefault("Authorization", f"Bearer {token}")
    return headers


def _resolve_verify(insecure: bool, ca_bundle: Path | None) -> bool | str:
    """Turn the two TLS flags into an httpx `verify` value."""
    if insecure and ca_bundle:
        raise typer.BadParameter("--insecure and --ca-bundle are mutually exclusive")
    if insecure:
        log.warning(
            "TLS verification disabled: the sampled bytes are whatever terminates "
            "the connection, which under a TLS-inspecting proxy is not the server. "
            "Fine for a smoke test, not for a published finding."
        )
        return False
    if ca_bundle is not None:
        if not ca_bundle.exists():
            raise typer.BadParameter(f"--ca-bundle {ca_bundle} does not exist")
        return str(ca_bundle)
    # httpx verifies against certifi, which ignores these. curl and requests
    # honour them, and on a proxied network they are usually already set.
    for env in ("SSL_CERT_FILE", "REQUESTS_CA_BUNDLE"):
        value = os.environ.get(env)
        if value and Path(value).exists():
            log.info("trusting CA bundle from %s: %s", env, value)
            return value
    return True


def _warn_if_budget_is_short(
    *, samples: int, request_budget: int, session_per_sample: bool
) -> None:
    """Say up front that the budget cannot cover the requested samples.

    Truncation is already recorded in the result, but discovering it after the
    collection has run is a waste of the operator's time and of the server's.
    Two methods is the common case; the exact figure depends on what the server
    advertises, so this is a floor, not a prediction.
    """
    if not session_per_sample:
        return
    floor = samples * 3  # initialize + initialized + one list method
    if floor > request_budget:
        log.warning(
            "--session-per-sample needs at least %d requests for %d samples but the budget "
            "is %d; the run will stop early and report truncated=true. "
            "Lower --samples or raise --request-budget.",
            floor,
            samples,
            request_budget,
        )


def _tls_assumptions(verify: bool | str) -> dict[str, object]:
    """Only recorded when non-default: it changes what the bytes are worth."""
    if verify is True:
        return {}
    if verify is False:
        return {"tls_verify": False}
    return {"tls_verify": True, "tls_ca_bundle": str(verify)}


def _emit(text: str, out: Path | None) -> None:
    if out:
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(text)
        log.info("wrote %s", out)
    else:
        sys.stdout.write(text)


def _build_counter(tokens: str, model: str) -> TokenCounter | None:
    if tokens == "off":
        return None
    try:
        return TokenCounter(model=model, mode=tokens)
    except TokenCountingError as exc:
        # A missing credential is a usage problem, not a crash.
        raise typer.BadParameter(str(exc), param_hint="--tokens") from exc


def _load_pricing_or_warn(path: str):
    try:
        return load_pricing(path)
    except PricingError as exc:
        log.warning("no cost projection: %s", exc)
        return None


def _exit_code(reports: list[ServerReport], fail_over_drift: float | None) -> int:
    if any(r.status != "ok" for r in reports):
        return EXIT_UNREACHABLE
    if fail_over_drift is not None:
        for report in reports:
            headline = report.headline
            if headline and headline.drift_rate > fail_over_drift:
                log.error(
                    "%s: drift_rate %.4f exceeds --fail-over-drift %.4f",
                    report.name,
                    headline.drift_rate,
                    fail_over_drift,
                )
                return EXIT_DRIFT_THRESHOLD
    return EXIT_OK


@app.command()
def audit(
    url: str = typer.Argument(..., help="Streamable HTTP MCP endpoint, e.g. https://host/mcp"),
    name: Optional[str] = typer.Option(None, help="Label for this server in output."),
    samples: int = typer.Option(20, help="Sequential */list calls per method."),
    connections: int = typer.Option(4, help="Independent connections (replica sampling)."),
    session_per_sample: bool = typer.Option(
        False,
        "--session-per-sample",
        help=(
            "Reconnect for every sample instead of reusing sessions. The only way to see a "
            "catalog resolved once per session. Costs 2 extra requests per sample; "
            "--connections is then ignored."
        ),
    ),
    interval: int = typer.Option(500, "--interval", help="Delay between samples, ms."),
    header: Optional[list[str]] = typer.Option(None, "--header", help="K=V, repeatable."),
    auth_env: Optional[str] = typer.Option(None, "--auth-env", help="Env var holding a bearer token."),
    snapshot: Optional[Path] = typer.Option(None, help="Write raw responses here for reproducibility."),
    fmt: str = typer.Option("table", "--format", help="table|json|md|csv"),
    out: Optional[Path] = typer.Option(None, "--out", help="Write output to this file."),
    pricing: str = typer.Option("pricing.toml", "--pricing", help="Pricing TOML."),
    model: Optional[list[str]] = typer.Option(
        None, "--model", help="Pricing model(s) to project. Repeatable. Default: all in the file."
    ),
    sessions_per_day: Optional[int] = typer.Option(
        None, "--sessions-per-day", help="Projection assumption (default from pricing file: 1000)."
    ),
    timeout: int = typer.Option(30_000, "--timeout", help="Per-request timeout, ms."),
    tokens: str = typer.Option(
        "auto", "--tokens", help="auto|api|estimate|off - how to count catalog tokens."
    ),
    token_model: str = typer.Option(
        "claude-opus-5", "--token-model", help="Model whose tokenizer count_tokens uses."
    ),
    request_budget: int = typer.Option(
        DEFAULT_REQUEST_BUDGET, "--request-budget", help="Hard cap on requests to this server."
    ),
    rate: float = typer.Option(
        DEFAULT_RATE_PER_SEC, "--rate", help="Max requests/second per host. Raising this is on you."
    ),
    instance_header: Optional[str] = typer.Option(
        None, "--instance-header", help="Response header to group replicas by."
    ),
    fail_over_drift: Optional[float] = typer.Option(
        None,
        "--fail-over-drift",
        help="Exit 3 if drift_rate exceeds this. Off by default: this is a measurement tool, not a gate.",
    ),
    ca_bundle: Optional[Path] = typer.Option(
        None, "--ca-bundle", help="CA bundle PEM to trust (e.g. a corporate TLS proxy root)."
    ),
    insecure: bool = typer.Option(
        False,
        "--insecure",
        "-k",
        help="Skip TLS verification. For TLS-inspecting proxies; the bytes are then the proxy's.",
    ),
    verbose: bool = typer.Option(False, "--verbose"),
) -> None:
    """Audit a single server."""
    _setup_logging(verbose)
    if fmt not in {"table", "json", "md", "csv"}:
        raise typer.BadParameter(f"unknown --format {fmt!r}")
    if tokens not in {"auto", "api", "estimate", "off"}:
        raise typer.BadParameter(f"unknown --tokens {tokens!r}")

    verify = _resolve_verify(insecure, ca_bundle)
    headers = _parse_headers(header, auth_env)
    _warn_if_budget_is_short(
        samples=samples, request_budget=request_budget, session_per_sample=session_per_sample
    )
    probe = probe_server(
        url,
        name=name,
        samples=samples,
        connections=connections,
        interval_ms=interval,
        headers=headers,
        timeout_ms=timeout,
        request_budget=request_budget,
        rate_per_sec=rate,
        verify=verify,
        session_per_sample=session_per_sample,
    )

    assumptions = {
        "samples": samples,
        "connections": connections,
        "session_per_sample": session_per_sample,
        "interval_ms": interval,
        "timeout_ms": timeout,
        "request_budget": request_budget,
        "rate_per_sec": rate,
        **_tls_assumptions(verify),
    }
    if snapshot:
        directory = run_dir(snapshot, probe.name, probe.url, probe.captured_at)
        write_snapshot(directory, probe, assumptions)
        log.info("snapshot written to %s", directory)

    counter = _build_counter(tokens, token_model)
    price_table = _load_pricing_or_warn(pricing)
    report = build_report(
        probe,
        assumptions=assumptions,
        counter=counter,
        pricing=price_table,
        models=model,
        sessions_per_day=sessions_per_day,
        instance_header=instance_header,
    )
    _emit(render([report], fmt), out)
    raise typer.Exit(_exit_code([report], fail_over_drift))


@app.command()
def campaign(
    config: Path = typer.Argument(..., help="servers.yaml"),
    out_dir: Path = typer.Option(Path("campaign-out"), "--out-dir", help="Where reports land."),
    snapshot: Optional[Path] = typer.Option(
        None, "--snapshot", help="Snapshot root (default: <out-dir>/snapshots)."
    ),
    samples: Optional[int] = typer.Option(None, help="Overrides the manifest. Default: 20."),
    connections: Optional[int] = typer.Option(None, help="Overrides the manifest. Default: 4."),
    session_per_sample: Optional[bool] = typer.Option(
        None,
        "--session-per-sample/--no-session-per-sample",
        help="Reconnect for every sample. Overrides the manifest. See `audit --help`.",
    ),
    interval: Optional[int] = typer.Option(None, "--interval"),
    timeout: Optional[int] = typer.Option(None, "--timeout"),
    pricing: str = typer.Option("pricing.toml", "--pricing"),
    model: Optional[list[str]] = typer.Option(None, "--model"),
    sessions_per_day: Optional[int] = typer.Option(None, "--sessions-per-day"),
    tokens: str = typer.Option("auto", "--tokens"),
    token_model: str = typer.Option("claude-opus-5", "--token-model"),
    request_budget: int = typer.Option(DEFAULT_REQUEST_BUDGET, "--request-budget"),
    rate: float = typer.Option(DEFAULT_RATE_PER_SEC, "--rate"),
    instance_header: Optional[str] = typer.Option(None, "--instance-header"),
    fmt: str = typer.Option("table", "--format", help="Format echoed to stdout."),
    ca_bundle: Optional[Path] = typer.Option(None, "--ca-bundle", help="CA bundle PEM to trust."),
    insecure: bool = typer.Option(
        False, "--insecure", "-k", help="Skip TLS verification for every target."
    ),
    verbose: bool = typer.Option(False, "--verbose"),
) -> None:
    """Audit many servers from a YAML manifest, at most two at a time."""
    _setup_logging(verbose)
    verify = _resolve_verify(insecure, ca_bundle)
    campaign_config = load_campaign(config)
    _warn_if_budget_is_short(
        samples=samples if samples is not None else campaign_config.defaults.get("samples", 20),
        request_budget=request_budget,
        session_per_sample=bool(
            session_per_sample
            if session_per_sample is not None
            else campaign_config.defaults.get("session_per_sample", False)
        ),
    )
    counter = _build_counter(tokens, token_model)
    price_table = _load_pricing_or_warn(pricing)
    reports = run_campaign(
        campaign_config,
        out_dir=out_dir,
        snapshot_root=snapshot,
        samples=samples,
        connections=connections,
        interval_ms=interval,
        timeout_ms=timeout,
        request_budget=request_budget,
        rate_per_sec=rate,
        counter=counter,
        pricing=price_table,
        models=model,
        sessions_per_day=sessions_per_day,
        instance_header=instance_header,
        verify=verify,
        session_per_sample=session_per_sample,
    )
    log.info("wrote report.md, results.csv, results.json, manifest.json to %s", out_dir)
    sys.stdout.write(render(reports, fmt))
    # Campaign never fails on one unreachable target.
    raise typer.Exit(EXIT_OK)


@app.command()
def watch(
    config: Path = typer.Argument(..., help="servers.yaml, same format as `campaign`."),
    journal: Path = typer.Option(..., "--journal", help="Journal directory to append to."),
    samples: int = typer.Option(3, help="Samples per tick. Short on purpose: the point is between ticks."),
    connections: int = typer.Option(2),
    interval: int = typer.Option(500, "--interval"),
    timeout: int = typer.Option(30_000, "--timeout"),
    request_budget: int = typer.Option(DEFAULT_REQUEST_BUDGET, "--request-budget"),
    rate: float = typer.Option(DEFAULT_RATE_PER_SEC, "--rate"),
    session_per_sample: bool = typer.Option(False, "--session-per-sample"),
    instance_header: Optional[str] = typer.Option(None, "--instance-header"),
    ca_bundle: Optional[Path] = typer.Option(None, "--ca-bundle", help="CA bundle PEM to trust."),
    insecure: bool = typer.Option(False, "--insecure", "-k"),
    verbose: bool = typer.Option(False, "--verbose"),
) -> None:
    """Take one tick and append it to a journal, then exit.

    Nothing stays running: schedule this with cron or a systemd timer. Catalog
    changes that a single audit cannot see - deploys, feature flags, staged
    rollouts - only show up between ticks.
    """
    _setup_logging(verbose)
    verify = _resolve_verify(insecure, ca_bundle)
    entries = tick(
        load_campaign(config),
        journal=journal,
        samples=samples,
        connections=connections,
        interval_ms=interval,
        timeout_ms=timeout,
        request_budget=request_budget,
        rate_per_sec=rate,
        verify=verify,
        session_per_sample=session_per_sample,
        instance_header=instance_header,
    )
    changed = [e for e in entries if e.digest]
    log.info(
        "tick appended %d entries (%d with a catalog) to %s",
        len(entries),
        len(changed),
        journal,
    )
    for entry in entries:
        sys.stdout.write(
            f"{entry.captured_at} {entry.server} {entry.method} "
            f"{entry.digest[:12] or entry.status} items={entry.item_count}\n"
        )
    raise typer.Exit(EXIT_OK)


@app.command("watch-report")
def watch_report(
    journal: Path = typer.Argument(..., help="Journal directory written by `watch`."),
    fmt: str = typer.Option("table", "--format", help="table|json|md|csv"),
    out: Optional[Path] = typer.Option(None, "--out"),
) -> None:
    """Analyse a journal: what changed between ticks, and how often."""
    if fmt not in {"table", "json", "md", "csv"}:
        raise typer.BadParameter(f"unknown --format {fmt!r}")
    report = build_watch_report(journal)
    text = render_watch(report, fmt)
    if out:
        Path(out).write_text(text)
    sys.stdout.write(text)
    raise typer.Exit(EXIT_OK)


@app.command()
def report(
    snapshot_dir: Path = typer.Argument(..., help="A snapshot run dir, or a tree of them."),
    fmt: str = typer.Option("table", "--format", help="table|json|md|csv"),
    out: Optional[Path] = typer.Option(None, "--out"),
    pricing: str = typer.Option("pricing.toml", "--pricing"),
    model: Optional[list[str]] = typer.Option(None, "--model"),
    sessions_per_day: Optional[int] = typer.Option(None, "--sessions-per-day"),
    tokens: str = typer.Option("auto", "--tokens"),
    token_model: str = typer.Option("claude-opus-5", "--token-model"),
    instance_header: Optional[str] = typer.Option(None, "--instance-header"),
    fail_over_drift: Optional[float] = typer.Option(None, "--fail-over-drift"),
    verbose: bool = typer.Option(False, "--verbose"),
) -> None:
    """Re-analyse a snapshot offline. Makes no network requests to the audited server."""
    _setup_logging(verbose)
    runs = find_runs(snapshot_dir)
    if not runs:
        raise typer.BadParameter(f"no snapshot manifests found under {snapshot_dir}")

    counter = _build_counter(tokens, token_model)
    price_table = _load_pricing_or_warn(pricing)
    reports: list[ServerReport] = []
    for directory in runs:
        probe, assumptions = read_snapshot(directory)
        reports.append(
            build_report(
                probe,
                assumptions=assumptions,
                counter=counter,
                pricing=price_table,
                models=model,
                sessions_per_day=sessions_per_day,
                instance_header=instance_header,
            )
        )
    _emit(render(reports, fmt), out)
    raise typer.Exit(_exit_code(reports, fail_over_drift))


@app.command()
def version() -> None:
    """Print tool and target spec version."""
    typer.echo(f"mcp-prefix-drift {__version__} (MCP spec target {SPEC_VERSION})")


def main() -> None:
    try:
        app()
    except TokenCountingError as exc:
        # Raised mid-run under --tokens api (credential expired, endpoint down).
        # A one-line reason beats a traceback through the SDK.
        log.error("%s", exc)
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()

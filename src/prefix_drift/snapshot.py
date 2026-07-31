"""Snapshot write/read.

`prefixdrift report <snapshot-dir>` must reproduce an analysis with no network
access at all (spec §5). That is a hard requirement: the dataset behind any
published figure has to be re-analysable without touching third-party
infrastructure a second time.
"""

from __future__ import annotations

import json
import re
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from . import SPEC_VERSION, __version__
from .models import ProbeResult, Sample

MANIFEST = "manifest.json"
SAMPLE_DIR = "samples"


def slugify(value: str) -> str:
    return re.sub(r"[^a-zA-Z0-9._-]+", "-", value).strip("-").lower() or "server"


def server_slug(name: str, url: str) -> str:
    if name and name != url:
        return slugify(name)
    parsed = urlparse(url)
    return slugify(parsed.netloc + parsed.path)


def run_dir(root: str | Path, name: str, url: str, captured_at: str | None = None) -> Path:
    stamp = captured_at or datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    # Basic-format ISO 8601: colons are illegal in filenames on Windows.
    stamp = re.sub(r"[^0-9TZ]", "", stamp.replace("-", "").replace(":", "")) or stamp
    return Path(root) / server_slug(name, url) / stamp


def write_snapshot(
    directory: str | Path, probe: ProbeResult, assumptions: dict[str, Any]
) -> Path:
    path = Path(directory)
    (path / SAMPLE_DIR).mkdir(parents=True, exist_ok=True)

    manifest = {
        "tool_version": __version__,
        "spec_version": SPEC_VERSION,
        "name": probe.name,
        "url": probe.url,
        "status": probe.status,
        "captured_at": probe.captured_at,
        "negotiated_protocol": probe.negotiated_protocol,
        "server_info": probe.server_info,
        "methods": probe.methods,
        "requests_made": probe.requests_made,
        "truncated": probe.truncated,
        "error": probe.error,
        # Promoted out of assumptions: which caller a dataset belongs to decides
        # whether two snapshots are comparable at all.
        "identity": assumptions.get("identity"),
        "assumptions": assumptions,
    }
    (path / MANIFEST).write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n")

    for sample in probe.samples:
        method_dir = path / SAMPLE_DIR / slugify(sample.method)
        method_dir.mkdir(parents=True, exist_ok=True)
        filename = f"{sample.index:04d}-c{sample.connection}.json"
        (method_dir / filename).write_text(
            json.dumps(asdict(sample), indent=2, sort_keys=True) + "\n"
        )
    return path


def read_snapshot(directory: str | Path) -> tuple[ProbeResult, dict[str, Any]]:
    path = Path(directory)
    manifest_file = path / MANIFEST
    if not manifest_file.exists():
        raise FileNotFoundError(f"{manifest_file} not found; is this a snapshot run dir?")
    manifest = json.loads(manifest_file.read_text())

    samples: list[Sample] = []
    sample_root = path / SAMPLE_DIR
    if sample_root.exists():
        # Sorted so `report` over the same snapshot is byte-identical every run.
        for file in sorted(sample_root.rglob("*.json")):
            samples.append(Sample.from_json(json.loads(file.read_text())))
    samples.sort(key=lambda s: (s.method, s.index, s.connection))

    probe = ProbeResult(
        name=manifest.get("name", manifest.get("url", "unknown")),
        url=manifest.get("url", ""),
        status=manifest.get("status", "ok"),
        captured_at=manifest.get("captured_at", ""),
        samples=samples,
        methods=manifest.get("methods") or [],
        server_info=manifest.get("server_info") or {},
        negotiated_protocol=manifest.get("negotiated_protocol"),
        requests_made=manifest.get("requests_made", 0),
        truncated=manifest.get("truncated", False),
        error=manifest.get("error"),
    )
    return probe, manifest.get("assumptions") or {}


def find_runs(directory: str | Path) -> list[Path]:
    """Every snapshot run under `directory`, newest last.

    Accepts either a single run dir (it holds a manifest.json) or a tree of them,
    which is what campaign mode writes.
    """
    path = Path(directory)
    if (path / MANIFEST).exists():
        return [path]
    return sorted(p.parent for p in path.rglob(MANIFEST))

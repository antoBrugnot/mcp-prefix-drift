from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))

from prefix_drift.models import Sample
from prefix_drift.tokens import TokenCounter

FIXTURES = Path(__file__).parent / "fixtures"
GOLDEN = Path(__file__).parent / "golden"

TOOLS = [
    {
        "name": "search_documents",
        "description": "Search the knowledge base and return matching document stubs.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Full-text query string."},
                "limit": {"type": "integer", "description": "Maximum results.", "default": 10},
            },
            "required": ["query"],
        },
    },
    {
        "name": "fetch_document",
        "description": "Fetch the full body of one document by its identifier.",
        "inputSchema": {
            "type": "object",
            "properties": {"id": {"type": "string", "description": "Document id."}},
            "required": ["id"],
        },
        "title": "Fetch document",
    },
]


def make_sample(index: int, tools: list[dict], *, instance: str, ttl_ms: int = 300_000) -> Sample:
    body = json.dumps(
        {
            "jsonrpc": "2.0",
            "id": index,
            "result": {"tools": tools, "ttlMs": ttl_ms, "cacheScope": "global"},
        },
        separators=(",", ":"),
    )
    return Sample(
        index=index,
        method="tools/list",
        connection=index % 2,
        captured_at="2026-01-01T00:00:00+00:00",
        elapsed_ms=12.5,
        status=200,
        headers={"x-served-by": instance},
        body=body,
    )


@pytest.fixture
def estimate_counter(tmp_path: Path) -> TokenCounter:
    """Deterministic offline token counter with an isolated cache."""
    return TokenCounter(
        model="test-model", mode="estimate", cache_path=tmp_path / "token-cache.json"
    )


@pytest.fixture
def frozen_pricing():
    from prefix_drift.pricing import load_pricing

    return load_pricing(FIXTURES / "pricing.toml")

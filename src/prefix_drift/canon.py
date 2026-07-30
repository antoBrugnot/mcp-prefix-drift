"""Canonical serialization used for every prefix-stability hash.

This module is deliberately tiny because it is the load-bearing part of the
whole tool. Read the comment on `canonical()` before changing anything here.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any

# The list method whose items we hash, mapped to the key holding the array.
ITEM_KEY: dict[str, str] = {
    "tools/list": "tools",
    "prompts/list": "prompts",
    "resources/list": "resources",
}


def canonical(value: Any) -> str:
    """Serialize `value` exactly as received, preserving order everywhere.

    IMPORTANT — `sort_keys=False` and the absence of any array reordering are
    NOT a bug. They are the entire measurement.

    A caching client hashes the *bytes* of the tool catalog it injects into the
    prompt prefix. If a server returns the same set of tools in a different
    array order, or the same tool object with its JSON keys emitted in a
    different order, those bytes differ and the client's prompt cache misses.
    Sorting here would normalize away precisely the defect being measured and
    make every server look stable.

    Do not "fix" this by adding `sort_keys=True`. There is a regression test
    (`tests/test_canon.py`) that fails if you do.
    """
    return json.dumps(value, sort_keys=False, separators=(",", ":"), ensure_ascii=False)


def digest(value: Any) -> str:
    """SHA-256 of the canonical serialization."""
    return hashlib.sha256(canonical(value).encode("utf-8")).hexdigest()


def short(dig: str, width: int = 12) -> str:
    return dig[:width]


def items_of(payload: dict[str, Any], method: str) -> list[Any]:
    """Extract the item array from a list-method result, preserving order."""
    key = ITEM_KEY[method]
    value = payload.get(key)
    return value if isinstance(value, list) else []


def content_hash(value: Any) -> str:
    """Order-insensitive hash of a mapping's content, used only for diagnostics.

    Unlike `digest()` this *does* sort keys — it exists so we can tell a caller
    "these two tool objects hold the same data, only the key order differs",
    which is a distinct and cheaper-to-fix finding than a real content change.
    Never use this for drift detection itself.
    """
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    ).hexdigest()

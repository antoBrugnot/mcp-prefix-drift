"""The canonical serializer must NOT sort keys and must NOT reorder arrays.

If these tests fail, the tool has stopped measuring the thing it exists to
measure: every server would look byte-stable.
"""

from __future__ import annotations

import json

from prefix_drift.canon import canonical, content_hash, digest, items_of


def test_canonical_preserves_key_order() -> None:
    a = {"name": "x", "description": "d"}
    b = {"description": "d", "name": "x"}
    assert canonical(a) != canonical(b)
    assert digest(a) != digest(b)


def test_canonical_preserves_array_order() -> None:
    a = [{"name": "one"}, {"name": "two"}]
    b = [{"name": "two"}, {"name": "one"}]
    assert canonical(a) != canonical(b)
    assert digest(a) != digest(b)


def test_canonical_source_has_no_sort_keys() -> None:
    """A grep-level guard: someone "fixing" this would break the whole tool."""
    from pathlib import Path

    import prefix_drift.canon as module

    source = Path(module.__file__).read_text()
    body = source.split("def canonical(", 1)[1].split("def digest(", 1)[0]
    # Inspect the executable line only; the docstring names the anti-pattern.
    statement = next(line for line in body.splitlines() if line.strip().startswith("return "))
    assert "sort_keys=False" in statement
    assert "sort_keys=True" not in statement


def test_canonical_is_compact_and_unicode_preserving() -> None:
    value = {"description": "café — ok"}
    assert canonical(value) == '{"description":"café — ok"}'
    assert json.loads(canonical(value)) == value


def test_content_hash_ignores_key_order() -> None:
    """The diagnostic-only helper is the one place ordering is normalized."""
    a = {"name": "x", "description": "d"}
    b = {"description": "d", "name": "x"}
    assert content_hash(a) == content_hash(b)


def test_items_of_tolerates_missing_and_wrong_types() -> None:
    assert items_of({}, "tools/list") == []
    assert items_of({"tools": "nope"}, "tools/list") == []
    assert items_of({"tools": [1, 2]}, "tools/list") == [1, 2]

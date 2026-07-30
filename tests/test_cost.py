"""Pricing config, projection arithmetic and token accounting."""

from __future__ import annotations

from pathlib import Path

import pytest
from conftest import FIXTURES, TOOLS

from prefix_drift.pricing import PricingError, load_pricing
from prefix_drift.projection import project
from prefix_drift.tokens import (
    ESTIMATE_SOURCE,
    TokenCounter,
    TokenCountingError,
    catalog_cost,
    extra_field_text,
    to_anthropic_tool,
)


# -- pricing ----------------------------------------------------------------


def test_pricing_requires_source_and_retrieved_on(tmp_path: Path) -> None:
    bad = tmp_path / "pricing.toml"
    bad.write_text(
        "[models.x]\ninput_price_per_mtok = 1.0\ncache_read_price_per_mtok = 0.1\n"
    )
    with pytest.raises(PricingError) as exc:
        load_pricing(bad)
    assert "source" in str(exc.value)
    assert "retrieved_on" in str(exc.value)


def test_explicit_missing_pricing_file_never_falls_back(tmp_path: Path) -> None:
    """A wrong --pricing must fail loudly, not silently use different prices."""
    with pytest.raises(PricingError) as exc:
        load_pricing(tmp_path / "does-not-exist.toml")
    assert "not found" in str(exc.value)


def test_default_pricing_resolves_from_any_working_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`uvx` runs from arbitrary directories; the default table must still load."""
    monkeypatch.chdir(tmp_path)
    pricing = load_pricing("pricing.toml")
    assert pricing.models


def test_shipped_pricing_file_is_complete() -> None:
    pricing = load_pricing("pricing.toml")
    assert pricing.models
    for model in pricing.models:
        assert model.source.startswith("http")
        assert model.retrieved_on
        assert model.cache_read_price_per_mtok < model.input_price_per_mtok


def test_select_rejects_unknown_models() -> None:
    pricing = load_pricing(FIXTURES / "pricing.toml")
    assert [m.model for m in pricing.select(["test-cheap"])] == ["test-cheap"]
    with pytest.raises(PricingError):
        pricing.select(["no-such-model"])


def test_select_defaults_to_every_model_expensive_first() -> None:
    pricing = load_pricing(FIXTURES / "pricing.toml")
    assert [m.model for m in pricing.select(None)] == ["test-expensive", "test-cheap"]


# -- projection -------------------------------------------------------------


def test_projection_arithmetic_and_formula() -> None:
    pricing = load_pricing(FIXTURES / "pricing.toml")
    price = pricing.select(["test-expensive"])[0]
    projection = project(
        drift_rate=0.25,
        catalog_tokens=10_000,
        sessions_per_day=1000,
        days_per_month=30,
        price=price,
    )
    # 0.25 * 1000 * 30 * 10000 * (5.00 - 0.50)/1e6 = 337.50
    assert projection.monthly_waste_usd == pytest.approx(337.50)
    assert "0.2500 (drift_rate)" in projection.formula
    assert "$337.50/month" in projection.formula
    assert projection.source
    assert projection.retrieved_on == "2026-01-01"


def test_zero_drift_projects_zero_waste() -> None:
    pricing = load_pricing(FIXTURES / "pricing.toml")
    projection = project(
        drift_rate=0.0,
        catalog_tokens=50_000,
        sessions_per_day=100_000,
        days_per_month=30,
        price=pricing.models[0],
    )
    assert projection.monthly_waste_usd == 0.0


# -- tokens -----------------------------------------------------------------


def test_mcp_tool_is_projected_onto_the_anthropic_schema() -> None:
    projected = to_anthropic_tool(TOOLS[0])
    assert set(projected) == {"name", "description", "input_schema"}
    assert projected["input_schema"] == TOOLS[0]["inputSchema"]


def test_tool_without_a_schema_gets_a_valid_stub() -> None:
    projected = to_anthropic_tool({"name": "bare"})
    assert projected["input_schema"] == {"type": "object"}
    assert projected["description"] == ""


def test_extra_fields_are_captured_separately() -> None:
    assert extra_field_text(TOOLS[0]) == ""
    assert '"title"' in extra_field_text(TOOLS[1])


def test_catalog_cost_reports_the_expected_shape(estimate_counter) -> None:
    cost = catalog_cost(TOOLS, estimate_counter)
    assert cost.token_source == "offline-estimate"
    assert cost.tool_count == 2
    assert cost.total_tokens > 0
    assert cost.schema_tokens > 0
    assert 0.0 < cost.schema_share <= 1.0
    assert cost.extra_field_tokens > 0  # TOOLS[1] carries a title
    tokens = [t.tokens for t in cost.heaviest]
    assert tokens == sorted(tokens, reverse=True)  # heaviest first
    assert cost.longest_description_tool in {"search_documents", "fetch_document"}


def test_empty_catalog_does_not_divide_by_zero(estimate_counter) -> None:
    cost = catalog_cost([], estimate_counter)
    assert cost.tool_count == 0
    assert cost.total_tokens == 0
    assert cost.schema_share == 0.0
    assert cost.heaviest == []


def test_identical_content_is_counted_once(tmp_path: Path) -> None:
    """Cache by content hash: never re-count the same bytes."""
    calls = {"n": 0}

    class FakeMessages:
        def count_tokens(self, **kwargs):
            calls["n"] += 1

            class Result:
                input_tokens = 42

            return Result()

    class FakeClient:
        messages = FakeMessages()

    counter = TokenCounter(
        model="test-model", mode="api", cache_path=tmp_path / "c.json", client=FakeClient()
    )
    assert counter.source == "anthropic.count_tokens"
    first = counter.count_tools([to_anthropic_tool(TOOLS[0])])
    before = calls["n"]
    second = counter.count_tools([to_anthropic_tool(TOOLS[0])])
    assert first == second
    assert calls["n"] == before  # served from cache, no second API call


def _no_creds_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for var in (
        "ANTHROPIC_API_KEY",
        "ANTHROPIC_AUTH_TOKEN",
        "ANTHROPIC_BASE_URL",
        "ANTHROPIC_PROFILE",
        "ANTHROPIC_CONFIG",
    ):
        monkeypatch.delenv(var, raising=False)
    # An `ant auth login` profile on the dev box would otherwise supply creds.
    monkeypatch.setattr(TokenCounter, "_has_auth", staticmethod(lambda client: False))


def test_missing_credentials_falls_back_to_estimate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`Anthropic()` builds fine with no creds and only fails at request time."""
    _no_creds_env(monkeypatch)
    counter = TokenCounter(model="m", mode="auto", cache_path=tmp_path / "c.json")
    assert counter.source == ESTIMATE_SOURCE
    assert counter.count_tools([to_anthropic_tool(TOOLS[0])]) > 0


def test_missing_credentials_under_tokens_api_is_an_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _no_creds_env(monkeypatch)
    with pytest.raises(TokenCountingError) as exc:
        TokenCounter(model="m", mode="api", cache_path=tmp_path / "c.json")
    assert "ANTHROPIC_API_KEY" in str(exc.value)


def test_api_failure_mid_run_degrades_once(tmp_path: Path) -> None:
    """One dead credential costs one request, not one per tool."""

    class FakeMessages:
        calls = 0

        def count_tokens(self, **kwargs):
            type(self).calls += 1
            raise TypeError("Could not resolve authentication method")

    class FakeClient:
        messages = FakeMessages()

    counter = TokenCounter(
        model="m", mode="auto", cache_path=tmp_path / "c.json", client=FakeClient()
    )
    assert counter.source == "anthropic.count_tokens"
    cost = catalog_cost(TOOLS, counter)
    assert FakeMessages.calls == 1
    assert counter.degraded is True
    assert cost.token_source == ESTIMATE_SOURCE
    assert cost.total_tokens > 0
    assert any("mix measurements with estimates" in note for note in cost.notes)


def test_api_failure_under_tokens_api_raises(tmp_path: Path) -> None:
    class FakeMessages:
        def count_tokens(self, **kwargs):
            raise TypeError("Could not resolve authentication method")

    class FakeClient:
        messages = FakeMessages()

    counter = TokenCounter(
        model="m", mode="api", cache_path=tmp_path / "c.json", client=FakeClient()
    )
    with pytest.raises(TokenCountingError):
        catalog_cost(TOOLS, counter)


def test_token_cache_persists_across_instances(tmp_path: Path) -> None:
    cache = tmp_path / "c.json"
    first = TokenCounter(model="m", mode="estimate", cache_path=cache)
    value = first.count_text("hello world")
    first.flush()
    assert cache.exists()
    second = TokenCounter(model="m", mode="estimate", cache_path=cache)
    assert second.count_text("hello world") == value

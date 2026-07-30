"""Cost projection.

This is a MODEL, not a measurement. Every projection carries its formula with
substituted values so a reader can check the arithmetic and disagree with the
assumptions instead of arguing with a bare dollar figure.
"""

from __future__ import annotations

from .models import Projection
from .pricing import ModelPrice

DISCLAIMER = (
    "Projection, not measurement. It assumes a caching client, that every session "
    "re-fetches the catalog, and the sessions/day figure below. The client decides "
    "whether to honour ttlMs at all; this tool only measures whether the server "
    "makes caching possible."
)


def project(
    *,
    drift_rate: float,
    catalog_tokens: int,
    sessions_per_day: int,
    days_per_month: int,
    price: ModelPrice,
) -> Projection:
    delta = price.input_price_per_token - price.cache_read_price_per_token
    waste = drift_rate * sessions_per_day * days_per_month * catalog_tokens * delta
    formula = (
        f"{drift_rate:.4f} (drift_rate) "
        f"x {sessions_per_day} (sessions/day) x {days_per_month} (days) "
        f"x {catalog_tokens} (catalog tokens) "
        f"x (${price.input_price_per_mtok:.2f} - ${price.cache_read_price_per_mtok:.2f})/MTok "
        f"= ${waste:,.2f}/month"
    )
    return Projection(
        model=price.model,
        input_price_per_mtok=price.input_price_per_mtok,
        cache_read_price_per_mtok=price.cache_read_price_per_mtok,
        source=price.source,
        retrieved_on=price.retrieved_on,
        monthly_waste_usd=round(waste, 2),
        formula=formula,
    )


def project_all(
    *,
    drift_rate: float,
    catalog_tokens: int,
    sessions_per_day: int,
    days_per_month: int,
    prices: tuple[ModelPrice, ...],
) -> list[Projection]:
    """Project across several models so the output reads as a range, not a point."""
    return [
        project(
            drift_rate=drift_rate,
            catalog_tokens=catalog_tokens,
            sessions_per_day=sessions_per_day,
            days_per_month=days_per_month,
            price=price,
        )
        for price in prices
    ]

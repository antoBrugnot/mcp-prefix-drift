"""Load model prices from a TOML file. Nothing here is ever hardcoded."""

from __future__ import annotations

import tomllib
from dataclasses import dataclass
from pathlib import Path

DEFAULT_PRICING_FILE = "pricing.toml"

REQUIRED_FIELDS = (
    "input_price_per_mtok",
    "cache_read_price_per_mtok",
    "source",
    "retrieved_on",
)


class PricingError(RuntimeError):
    pass


@dataclass(frozen=True)
class ModelPrice:
    model: str
    display_name: str
    input_price_per_mtok: float
    cache_read_price_per_mtok: float
    source: str
    retrieved_on: str
    note: str = ""

    @property
    def input_price_per_token(self) -> float:
        return self.input_price_per_mtok / 1_000_000

    @property
    def cache_read_price_per_token(self) -> float:
        return self.cache_read_price_per_mtok / 1_000_000


@dataclass(frozen=True)
class Pricing:
    path: Path
    models: tuple[ModelPrice, ...]
    sessions_per_day: int
    days_per_month: int

    def select(self, names: list[str] | None) -> tuple[ModelPrice, ...]:
        if not names:
            return self.models
        by_name = {m.model: m for m in self.models}
        missing = [n for n in names if n not in by_name]
        if missing:
            raise PricingError(
                f"model(s) {missing} not in {self.path}; available: {sorted(by_name)}"
            )
        return tuple(by_name[n] for n in names)


def load_pricing(path: str | Path = DEFAULT_PRICING_FILE) -> Pricing:
    file = Path(path)
    if not file.exists():
        if str(path) != DEFAULT_PRICING_FILE:
            # An explicit --pricing that does not exist is an error, never a
            # silent fallback to different prices.
            raise PricingError(f"pricing file not found: {file}")
        # Only the default filename falls back: the copy inside the wheel, then
        # the repo root (editable installs and source checkouts).
        candidates = [
            Path(__file__).resolve().parent / "pricing.default.toml",
            Path(__file__).resolve().parents[2] / DEFAULT_PRICING_FILE,
        ]
        file = next((c for c in candidates if c.exists()), None)
        if file is None:
            raise PricingError(
                f"no {DEFAULT_PRICING_FILE} in the working directory and none packaged; "
                "pass --pricing FILE"
            )

    data = tomllib.loads(file.read_text())
    raw_models = data.get("models") or {}
    if not raw_models:
        raise PricingError(f"{file} defines no [models.*] tables")

    models: list[ModelPrice] = []
    for name, entry in raw_models.items():
        missing = [f for f in REQUIRED_FIELDS if f not in entry]
        if missing:
            raise PricingError(f"[models.{name}] in {file} is missing {missing}")
        models.append(
            ModelPrice(
                model=name,
                display_name=entry.get("display_name", name),
                input_price_per_mtok=float(entry["input_price_per_mtok"]),
                cache_read_price_per_mtok=float(entry["cache_read_price_per_mtok"]),
                source=str(entry["source"]),
                retrieved_on=str(entry["retrieved_on"]),
                note=str(entry.get("note", "")),
            )
        )

    defaults = data.get("defaults") or {}
    return Pricing(
        path=file,
        models=tuple(sorted(models, key=lambda m: -m.input_price_per_mtok)),
        sessions_per_day=int(defaults.get("sessions_per_day", 1000)),
        days_per_month=int(defaults.get("days_per_month", 30)),
    )

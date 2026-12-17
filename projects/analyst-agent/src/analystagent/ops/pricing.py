from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from analystagent.config import ConfigError

TOKENS_PER_UNIT = 1_000_000
COST_DECIMALS = 8
PRICE_KEYS = frozenset({"input_per_million", "output_per_million"})


class PricingError(ConfigError):
    pass


@dataclass(frozen=True)
class ModelPrice:
    input_per_million: float
    output_per_million: float


@dataclass(frozen=True)
class CostEstimate:
    cost_usd: float
    known: bool


def _amount(label: str, key: str, value: Any) -> float:
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise PricingError(f"{label}.{key} must be a number.")
    number = float(value)
    if not math.isfinite(number) or number < 0:
        raise PricingError(f"{label}.{key} must be a finite, non-negative number.")
    return number


def _price(label: str, raw: Any) -> ModelPrice:
    if not isinstance(raw, Mapping):
        raise PricingError(
            f"price for '{label}' must be a mapping with input_per_million and output_per_million."
        )
    unknown = set(raw) - PRICE_KEYS
    if unknown:
        raise PricingError(f"price for '{label}' has unknown keys: {sorted(unknown)}.")
    missing = PRICE_KEYS - set(raw)
    if missing:
        raise PricingError(f"price for '{label}' is missing: {sorted(missing)}.")
    return ModelPrice(
        _amount(label, "input_per_million", raw["input_per_million"]),
        _amount(label, "output_per_million", raw["output_per_million"]),
    )


class PricingTable:
    def __init__(
        self,
        prices: Mapping[str, ModelPrice] | None = None,
        default: ModelPrice | None = None,
    ) -> None:
        self._prices = dict(prices or {})
        self._default = default

    @classmethod
    def empty(cls) -> PricingTable:
        return cls()

    @classmethod
    def from_mapping(cls, data: Mapping[str, Any]) -> PricingTable:
        if not isinstance(data, Mapping):
            raise PricingError("pricing file must contain a mapping.")
        unknown = set(data) - {"models", "default"}
        if unknown:
            raise PricingError(f"pricing file has unknown top-level keys: {sorted(unknown)}.")
        models = data.get("models")
        if models is None:
            models = {}
        if not isinstance(models, Mapping):
            raise PricingError("'models' must be a mapping of model id to prices.")
        prices = {str(name): _price(str(name), raw) for name, raw in models.items()}
        default = _price("default", data["default"]) if data.get("default") is not None else None
        return cls(prices, default)

    @classmethod
    def from_file(cls, path: str | Path) -> PricingTable:
        file = Path(path)
        try:
            text = file.read_text(encoding="utf-8")
        except OSError as exc:
            raise PricingError(f"cannot read pricing file {file}: {exc}") from exc
        try:
            data = yaml.safe_load(text)
        except yaml.YAMLError as exc:
            raise PricingError(f"pricing file {file} is not valid YAML: {exc}") from exc
        return cls.from_mapping(data or {})

    @property
    def is_empty(self) -> bool:
        return not self._prices and self._default is None

    @property
    def models(self) -> tuple[str, ...]:
        return tuple(sorted(self._prices))

    def price_for(self, model: str | None) -> ModelPrice | None:
        if model and model in self._prices:
            return self._prices[model]
        return self._default

    def cost(self, model: str | None, prompt_tokens: int, completion_tokens: int) -> CostEstimate:
        if prompt_tokens < 0 or completion_tokens < 0:
            raise ValueError("token counts cannot be negative")
        price = self.price_for(model)
        if price is None:
            return CostEstimate(0.0, False)
        total = (
            prompt_tokens * price.input_per_million + completion_tokens * price.output_per_million
        ) / TOKENS_PER_UNIT
        return CostEstimate(round(total, COST_DECIMALS), True)

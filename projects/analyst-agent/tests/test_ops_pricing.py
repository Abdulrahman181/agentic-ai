from __future__ import annotations

import math

import pytest

from analystagent.config import ConfigError
from analystagent.ops.pricing import ModelPrice, PricingError, PricingTable

VALID = {
    "models": {"m1": {"input_per_million": 0.5, "output_per_million": 1.5}},
    "default": {"input_per_million": 1, "output_per_million": 2},
}


def test_cost_uses_per_million_prices():
    table = PricingTable.from_mapping(VALID)
    estimate = table.cost("m1", 2_000_000, 1_000_000)
    assert estimate.known is True
    assert estimate.cost_usd == pytest.approx(2.5)


def test_cost_rounds_to_eight_decimals():
    table = PricingTable({"m": ModelPrice(0.07, 0.07)})
    assert table.cost("m", 1, 0).cost_usd == 0.00000007


def test_unknown_model_without_default_is_zero_and_unknown():
    table = PricingTable({"m": ModelPrice(1, 1)})
    estimate = table.cost("other", 1000, 1000)
    assert estimate.cost_usd == 0.0 and estimate.known is False


def test_default_price_applies_to_unlisted_models():
    table = PricingTable.from_mapping(VALID)
    assert table.cost("anything", 1_000_000, 0).cost_usd == pytest.approx(1.0)
    assert table.price_for(None) == ModelPrice(1.0, 2.0)


def test_empty_table_is_reported_empty():
    assert PricingTable.empty().is_empty is True
    assert PricingTable.from_mapping(VALID).is_empty is False
    assert PricingTable.from_mapping({}).cost("m", 5, 5).known is False


def test_models_are_listed_sorted():
    table = PricingTable.from_mapping({"models": {"b": VALID["default"], "a": VALID["default"]}})
    assert table.models == ("a", "b")


def test_negative_token_counts_are_rejected():
    with pytest.raises(ValueError):
        PricingTable.empty().cost("m", -1, 0)
    with pytest.raises(ValueError):
        PricingTable.empty().cost("m", 0, -1)


@pytest.mark.parametrize(
    "data",
    [
        [],
        {"unknown": 1},
        {"models": []},
        {"models": {"m": 5}},
        {"models": {"m": {"input_per_million": 1}}},
        {"models": {"m": {"input_per_million": 1, "output_per_million": 1, "extra": 2}}},
        {"models": {"m": {"input_per_million": -1, "output_per_million": 1}}},
        {"models": {"m": {"input_per_million": True, "output_per_million": 1}}},
        {"models": {"m": {"input_per_million": "1", "output_per_million": 1}}},
        {"models": {"m": {"input_per_million": math.nan, "output_per_million": 1}}},
        {"models": {"m": {"input_per_million": math.inf, "output_per_million": 1}}},
        {"default": {"input_per_million": 1}},
    ],
)
def test_invalid_pricing_data_is_rejected(data):
    with pytest.raises(PricingError):
        PricingTable.from_mapping(data)


def test_pricing_errors_are_config_errors():
    assert issubclass(PricingError, ConfigError)


def test_from_file_reads_yaml(tmp_path):
    path = tmp_path / "pricing.yaml"
    path.write_text(
        "models:\n  m:\n    input_per_million: 2\n    output_per_million: 4\n", encoding="utf-8"
    )
    table = PricingTable.from_file(path)
    assert table.cost("m", 1_000_000, 1_000_000).cost_usd == pytest.approx(6.0)


def test_from_file_accepts_an_empty_file(tmp_path):
    path = tmp_path / "pricing.yaml"
    path.write_text("", encoding="utf-8")
    assert PricingTable.from_file(path).is_empty is True


def test_from_file_reports_missing_and_malformed_files(tmp_path):
    with pytest.raises(PricingError, match="cannot read"):
        PricingTable.from_file(tmp_path / "missing.yaml")
    bad = tmp_path / "bad.yaml"
    bad.write_text("models: [unclosed", encoding="utf-8")
    with pytest.raises(PricingError, match="not valid YAML"):
        PricingTable.from_file(bad)

from __future__ import annotations

from pathlib import Path

import pytest

from analystagent.config import ConfigError
from analystagent.ops.settings import DEMO_DEFAULTS, OpsSettings

DEMO_ENV = {"ANALYST_ENV": "demo", "ANALYST_DAILY_MAX_RUNS": "100"}
PROD_ENV = {"ANALYST_ENV": "production", "ANALYST_API_KEY": "prod-key-12345"}


def test_defaults_are_permissive_for_development():
    settings = OpsSettings.from_env({})
    assert settings.env == "dev" and settings.is_dev
    assert settings.max_concurrency == 64
    assert settings.rate_limit_per_min == 0 and settings.has_daily_cap is False
    assert settings.log_format == "text" and settings.ui_enabled is True
    assert settings.effective_rate_burst == 0


def test_demo_mode_applies_conservative_defaults():
    settings = OpsSettings.from_env(DEMO_ENV)
    assert settings.is_demo
    assert settings.max_concurrency == DEMO_DEFAULTS["max_concurrency"]
    assert settings.rate_limit_per_min == DEMO_DEFAULTS["rate_limit_per_min"]
    assert settings.effective_rate_burst == DEMO_DEFAULTS["rate_limit_burst"]
    assert settings.max_question_chars == DEMO_DEFAULTS["max_question_chars"]
    assert settings.run_max_tokens == DEMO_DEFAULTS["run_max_tokens"]
    assert settings.log_format == "json"


def test_demo_defaults_can_be_overridden():
    settings = OpsSettings.from_env({**DEMO_ENV, "ANALYST_RATE_LIMIT_PER_MIN": "30"})
    assert settings.rate_limit_per_min == 30


def test_burst_defaults_to_the_per_minute_rate():
    settings = OpsSettings.from_env({"ANALYST_RATE_LIMIT_PER_MIN": "12"})
    assert settings.effective_rate_burst == 12
    settings = OpsSettings.from_env(
        {"ANALYST_RATE_LIMIT_PER_MIN": "12", "ANALYST_RATE_LIMIT_BURST": "4"}
    )
    assert settings.effective_rate_burst == 4


def test_production_requires_an_api_key():
    with pytest.raises(ConfigError, match="requires ANALYST_API_KEY"):
        OpsSettings.from_env({"ANALYST_ENV": "production"})
    settings = OpsSettings.from_env(PROD_ENV)
    assert settings.is_production and settings.ui_enabled is False


def test_demo_requires_a_daily_cap_and_a_rate_limit():
    with pytest.raises(ConfigError, match="daily cap"):
        OpsSettings.from_env({"ANALYST_ENV": "demo"})
    with pytest.raises(ConfigError, match="RATE_LIMIT"):
        OpsSettings.from_env({**DEMO_ENV, "ANALYST_RATE_LIMIT_PER_MIN": "0"})


@pytest.mark.parametrize(
    "cap",
    [
        {"ANALYST_DAILY_BUDGET_USD": "1.5"},
        {"ANALYST_DAILY_MAX_TOKENS": "1000"},
        {"ANALYST_DAILY_MAX_RUNS": "10"},
    ],
)
def test_any_single_daily_cap_satisfies_demo_mode(cap):
    assert OpsSettings.from_env({"ANALYST_ENV": "demo", **cap}).has_daily_cap is True


def test_short_api_keys_are_only_tolerated_in_dev():
    assert OpsSettings.from_env({"ANALYST_API_KEY": "k-123"}).api_key == "k-123"
    with pytest.raises(ConfigError, match="at least 8"):
        OpsSettings.from_env({"ANALYST_ENV": "production", "ANALYST_API_KEY": "short"})
    with pytest.raises(ConfigError, match="at least 8"):
        OpsSettings.from_env({**DEMO_ENV, "ANALYST_API_KEY": "short"})


def test_metrics_token_must_be_long_enough_everywhere():
    with pytest.raises(ConfigError, match="METRICS_TOKEN"):
        OpsSettings.from_env({"ANALYST_METRICS_TOKEN": "tiny"})


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("ANALYST_ENV", "staging"),
        ("ANALYST_MAX_CONCURRENCY", "0"),
        ("ANALYST_MAX_CONCURRENCY", "many"),
        ("ANALYST_QUEUE_WAIT_S", "-1"),
        ("ANALYST_QUEUE_WAIT_S", "nan"),
        ("ANALYST_QUEUE_WAIT_S", "inf"),
        ("ANALYST_DAILY_BUDGET_USD", "cheap"),
        ("ANALYST_TRUST_PROXY", "maybe"),
        ("ANALYST_LOG_FORMAT", "xml"),
        ("ANALYST_LOG_LEVEL", "LOUD"),
        ("ANALYST_MAX_BODY_BYTES", "10"),
        ("ANALYST_BREAKER_FAILURES", "0"),
        ("ANALYST_BREAKER_RESET_S", "0"),
    ],
)
def test_invalid_values_are_rejected_with_a_clear_error(key, value):
    with pytest.raises(ConfigError, match=key.split("_")[0] if key == "ANALYST_ENV" else key):
        OpsSettings.from_env({key: value})


def test_boolean_parsing_accepts_common_spellings():
    for text, expected in (("1", True), ("YES", True), ("off", False), ("False", False)):
        assert OpsSettings.from_env({"ANALYST_TRUST_PROXY": text}).trust_proxy is expected


def test_blank_values_fall_back_to_defaults():
    settings = OpsSettings.from_env({"ANALYST_MAX_CONCURRENCY": "  ", "ANALYST_API_KEY": ""})
    assert settings.max_concurrency == 64 and settings.api_key is None


def test_fallback_provider_needs_a_model():
    with pytest.raises(ConfigError, match="FALLBACK_MODEL"):
        OpsSettings.from_env({"LLM_FALLBACK_PROVIDER": "openai"})
    settings = OpsSettings.from_env({"LLM_FALLBACK_MODEL": "small-model"})
    assert settings.fallback_model == "small-model" and settings.fallback_provider is None


def test_wildcard_cors_is_refused_together_with_an_api_key():
    with pytest.raises(ConfigError, match="CORS"):
        OpsSettings.from_env({"ANALYST_CORS_ORIGINS": "*", "ANALYST_API_KEY": "key-key-key"})
    settings = OpsSettings.from_env(
        {"ANALYST_CORS_ORIGINS": "https://a.example, https://b.example"}
    )
    assert settings.cors_origins == ("https://a.example", "https://b.example")


def test_pricing_file_becomes_a_path():
    assert OpsSettings.from_env({"ANALYST_PRICING_FILE": "p.yaml"}).pricing_file == Path("p.yaml")


def test_warnings_flag_risky_configuration():
    notes = OpsSettings.from_env(PROD_ENV).warnings()
    assert any("/metrics is open" in note for note in notes)
    assert any("No daily cap" in note for note in notes)
    quiet = OpsSettings.from_env(
        {**PROD_ENV, "ANALYST_METRICS_TOKEN": "metrics-token", "ANALYST_DAILY_MAX_RUNS": "5"}
    ).warnings()
    assert quiet == []
    assert any(
        "ANALYST_TRUST_PROXY" in note
        for note in OpsSettings.from_env({"ANALYST_TRUST_PROXY": "1"}).warnings()
    )
    assert any(
        "shorter than" in note
        for note in OpsSettings.from_env({"ANALYST_API_KEY": "k-1"}).warnings()
    )


def test_with_overrides_revalidates():
    base = OpsSettings.from_env(DEMO_ENV)
    assert base.with_overrides(daily_max_runs=7).daily_max_runs == 7
    with pytest.raises(ConfigError):
        base.with_overrides(daily_max_runs=0)
    with pytest.raises(ConfigError, match="Unknown environment"):
        OpsSettings(env="lab").validate()


def test_settings_are_immutable():
    settings = OpsSettings()
    with pytest.raises(AttributeError):
        settings.env = "demo"  # type: ignore[misc]

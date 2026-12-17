from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass, replace
from pathlib import Path

from analystagent.config import ConfigError
from analystagent.ops.auth import ApiKeys, parse_api_keys

VALID_ENVS = ("dev", "demo", "production")
VALID_LOG_FORMATS = ("text", "json")
TRUE_VALUES = frozenset({"1", "true", "yes", "on"})
FALSE_VALUES = frozenset({"0", "false", "no", "off"})

MIN_KEY_LENGTH = 8

DEMO_DEFAULTS = {
    "max_concurrency": 4,
    "rate_limit_per_min": 6,
    "rate_limit_burst": 3,
    "max_question_chars": 300,
    "run_max_tokens": 20_000,
}


def _raw(env: Mapping[str, str], key: str) -> str | None:
    value = env.get(key)
    if value is None:
        return None
    value = value.strip()
    return value or None


def _int(env: Mapping[str, str], key: str, default: int, minimum: int = 0) -> int:
    value = _raw(env, key)
    if value is None:
        return default
    try:
        parsed = int(value)
    except ValueError:
        raise ConfigError(f"{key} must be an integer, got '{value}'.") from None
    if parsed < minimum:
        raise ConfigError(f"{key} must be at least {minimum}, got {parsed}.")
    return parsed


def _float(env: Mapping[str, str], key: str, default: float, minimum: float = 0.0) -> float:
    value = _raw(env, key)
    if value is None:
        return default
    try:
        parsed = float(value)
    except ValueError:
        raise ConfigError(f"{key} must be a number, got '{value}'.") from None
    if parsed != parsed or parsed in (float("inf"), float("-inf")):
        raise ConfigError(f"{key} must be a finite number.")
    if parsed < minimum:
        raise ConfigError(f"{key} must be at least {minimum}, got {parsed}.")
    return parsed


def _bool(env: Mapping[str, str], key: str, default: bool) -> bool:
    value = _raw(env, key)
    if value is None:
        return default
    lowered = value.lower()
    if lowered in TRUE_VALUES:
        return True
    if lowered in FALSE_VALUES:
        return False
    raise ConfigError(f"{key} must be one of 1/0/true/false/yes/no/on/off, got '{value}'.")


def store_text_enabled(environ: Mapping[str, str] | None = None) -> bool:
    env = os.environ if environ is None else environ
    return _bool(env, "ANALYST_STORE_TEXT", True)


@dataclass(frozen=True)
class OpsSettings:
    env: str = "dev"
    api_key: str | None = None
    api_keys: tuple[tuple[str, str], ...] = ()
    max_concurrency: int = 64
    queue_wait_s: float = 2.0
    rate_limit_per_min: int = 0
    rate_limit_burst: int = 0
    daily_budget_usd: float = 0.0
    daily_max_tokens: int = 0
    daily_max_runs: int = 0
    max_question_chars: int = 1000
    max_body_bytes: int = 16_384
    run_max_tokens: int = 0
    cors_origins: tuple[str, ...] = ()
    trust_proxy: bool = False
    metrics_enabled: bool = True
    metrics_token: str | None = None
    ui_enabled: bool = True
    log_format: str = "text"
    log_level: str = "INFO"
    pricing_file: Path | None = None
    breaker_failures: int = 5
    breaker_reset_s: float = 30.0
    fallback_provider: str | None = None
    fallback_model: str | None = None
    retention_days: int = 0
    store_text: bool = True

    @property
    def key_ring(self) -> ApiKeys:
        return ApiKeys.build(self.api_key, self.api_keys)

    @property
    def is_demo(self) -> bool:
        return self.env == "demo"

    @property
    def is_production(self) -> bool:
        return self.env == "production"

    @property
    def has_daily_cap(self) -> bool:
        return bool(self.daily_budget_usd or self.daily_max_tokens or self.daily_max_runs)

    @property
    def effective_rate_burst(self) -> int:
        if not self.rate_limit_per_min:
            return 0
        return self.rate_limit_burst or self.rate_limit_per_min

    @classmethod
    def from_env(cls, environ: Mapping[str, str] | None = None) -> OpsSettings:
        env = os.environ if environ is None else environ
        name = (_raw(env, "ANALYST_ENV") or "dev").lower()
        if name not in VALID_ENVS:
            raise ConfigError(f"ANALYST_ENV must be one of {', '.join(VALID_ENVS)}, got '{name}'.")
        defaults = DEMO_DEFAULTS if name == "demo" else {}
        default_format = "text" if name == "dev" else "json"
        log_format = (_raw(env, "ANALYST_LOG_FORMAT") or default_format).lower()
        if log_format not in VALID_LOG_FORMATS:
            raise ConfigError(f"ANALYST_LOG_FORMAT must be text or json, got '{log_format}'.")
        origins = tuple(
            part.strip()
            for part in (_raw(env, "ANALYST_CORS_ORIGINS") or "").split(",")
            if part.strip()
        )
        pricing = _raw(env, "ANALYST_PRICING_FILE")
        settings = cls(
            env=name,
            api_key=_raw(env, "ANALYST_API_KEY"),
            api_keys=parse_api_keys(_raw(env, "ANALYST_API_KEYS")),
            max_concurrency=_int(
                env, "ANALYST_MAX_CONCURRENCY", defaults.get("max_concurrency", 64), 1
            ),
            queue_wait_s=_float(env, "ANALYST_QUEUE_WAIT_S", 2.0),
            rate_limit_per_min=_int(
                env, "ANALYST_RATE_LIMIT_PER_MIN", defaults.get("rate_limit_per_min", 0)
            ),
            rate_limit_burst=_int(
                env, "ANALYST_RATE_LIMIT_BURST", defaults.get("rate_limit_burst", 0)
            ),
            daily_budget_usd=_float(env, "ANALYST_DAILY_BUDGET_USD", 0.0),
            daily_max_tokens=_int(env, "ANALYST_DAILY_MAX_TOKENS", 0),
            daily_max_runs=_int(env, "ANALYST_DAILY_MAX_RUNS", 0),
            max_question_chars=_int(
                env, "ANALYST_MAX_QUESTION_CHARS", defaults.get("max_question_chars", 1000), 1
            ),
            max_body_bytes=_int(env, "ANALYST_MAX_BODY_BYTES", 16_384, 256),
            run_max_tokens=_int(env, "ANALYST_RUN_MAX_TOKENS", defaults.get("run_max_tokens", 0)),
            cors_origins=origins,
            trust_proxy=_bool(env, "ANALYST_TRUST_PROXY", False),
            metrics_enabled=_bool(env, "ANALYST_METRICS_ENABLED", True),
            metrics_token=_raw(env, "ANALYST_METRICS_TOKEN"),
            ui_enabled=_bool(env, "ANALYST_UI_ENABLED", name != "production"),
            log_format=log_format,
            log_level=(_raw(env, "ANALYST_LOG_LEVEL") or "INFO").upper(),
            pricing_file=Path(pricing) if pricing else None,
            breaker_failures=_int(env, "ANALYST_BREAKER_FAILURES", 5, 1),
            breaker_reset_s=_float(env, "ANALYST_BREAKER_RESET_S", 30.0, 0.1),
            fallback_provider=_raw(env, "LLM_FALLBACK_PROVIDER"),
            fallback_model=_raw(env, "LLM_FALLBACK_MODEL"),
            retention_days=_int(env, "ANALYST_RETENTION_DAYS", 0),
            store_text=store_text_enabled(env),
        )
        settings.validate()
        return settings

    def validate(self) -> None:
        if self.env not in VALID_ENVS:
            raise ConfigError(f"Unknown environment '{self.env}'.")
        ring = self.key_ring
        if self.is_production and not ring:
            raise ConfigError(
                "ANALYST_ENV=production requires ANALYST_API_KEY or ANALYST_API_KEYS."
            )
        if self.is_demo:
            if not self.has_daily_cap:
                raise ConfigError(
                    "ANALYST_ENV=demo requires at least one daily cap: ANALYST_DAILY_BUDGET_USD, "
                    "ANALYST_DAILY_MAX_TOKENS or ANALYST_DAILY_MAX_RUNS."
                )
            if not self.rate_limit_per_min:
                raise ConfigError("ANALYST_ENV=demo requires ANALYST_RATE_LIMIT_PER_MIN > 0.")
        if not self.is_dev:
            for name, key in ring.entries:
                if len(key) < MIN_KEY_LENGTH:
                    label = "ANALYST_API_KEY" if name == "default" else f"API key '{name}'"
                    raise ConfigError(f"{label} must be at least {MIN_KEY_LENGTH} characters.")
        if self.metrics_token and len(self.metrics_token) < MIN_KEY_LENGTH:
            raise ConfigError(
                f"ANALYST_METRICS_TOKEN must be at least {MIN_KEY_LENGTH} characters."
            )
        if self.log_level not in ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"):
            raise ConfigError(f"ANALYST_LOG_LEVEL is invalid: '{self.log_level}'.")
        if self.fallback_provider and not self.fallback_model:
            raise ConfigError("LLM_FALLBACK_PROVIDER needs LLM_FALLBACK_MODEL as well.")
        if "*" in self.cors_origins and ring:
            raise ConfigError("ANALYST_CORS_ORIGINS='*' is not allowed together with an API key.")

    def warnings(self) -> list[str]:
        notes: list[str] = []
        if self.is_production and self.metrics_enabled and not self.metrics_token:
            notes.append("/metrics is open: set ANALYST_METRICS_TOKEN or use a private network.")
        short = [name for name, key in self.key_ring.entries if len(key) < MIN_KEY_LENGTH]
        if short:
            notes.append(f"API key(s) {', '.join(short)} shorter than {MIN_KEY_LENGTH} characters.")
        if not self.store_text:
            notes.append("ANALYST_STORE_TEXT=0: questions, answers and SQL are not stored.")
        if self.trust_proxy:
            notes.append("ANALYST_TRUST_PROXY is on: use it only behind a trusted proxy.")
        if not self.has_daily_cap and not self.is_dev:
            notes.append("No daily cap configured.")
        return notes

    @property
    def is_dev(self) -> bool:
        return self.env == "dev"

    def with_overrides(self, **changes: object) -> OpsSettings:
        updated = replace(self, **changes)
        updated.validate()
        return updated

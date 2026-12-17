from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path


class ConfigError(Exception):
    pass


PROVIDER_PRESETS: dict[str, dict[str, str | None]] = {
    "groq": {"base_url": "https://api.groq.com/openai/v1", "key_env": "GROQ_API_KEY"},
    "ollama": {"base_url": "http://localhost:11434/v1", "key_env": None},
    "openai": {"base_url": "https://api.openai.com/v1", "key_env": "OPENAI_API_KEY"},
    "gemini": {
        "base_url": "https://generativelanguage.googleapis.com/v1beta",
        "key_env": "GEMINI_API_KEY",
        "alt_key_env": "GOOGLE_API_KEY",
    },
}
MODEL_DOCS = {
    "groq": "for Groq check the current model ids at console.groq.com/docs/models",
    "gemini": "check the current model ids at ai.google.dev/gemini-api/docs/models",
    "openai": "check the current model ids in your provider's documentation",
    "ollama": "run `ollama list` to see the installed models",
}
DEFAULT_MAX_TOKENS = {"gemini": 4096}
OMIT_TEMPERATURE_BY_DEFAULT = frozenset({"gemini"})
THINKING_LEVELS = frozenset({"minimal", "low", "medium", "high", "xhigh"})


def load_env_file(path: str | Path = ".env", environ: dict[str, str] | None = None) -> int:
    target = os.environ if environ is None else environ
    file = Path(path)
    if not file.is_file():
        return 0
    loaded = 0
    for raw in file.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key and key not in target:
            target[key] = value
            loaded += 1
    return loaded


@dataclass(frozen=True)
class LLMSettings:
    provider: str
    model: str
    base_url: str
    api_key: str | None
    temperature: float | None = 0.0
    max_tokens: int = 1024
    timeout_s: float = 60.0
    max_retries: int = 4
    thinking: str | None = None

    @classmethod
    def from_env(
        cls,
        provider: str | None = None,
        model: str | None = None,
        environ: Mapping[str, str] | None = None,
    ) -> LLMSettings:
        env = os.environ if environ is None else environ
        explicit = provider or env.get("LLM_PROVIDER")
        name = (explicit or _detect_provider(env)).lower()
        if name not in PROVIDER_PRESETS:
            raise ConfigError(
                f"Unknown provider '{name}'. Choose one of: {', '.join(sorted(PROVIDER_PRESETS))}."
            )
        preset = PROVIDER_PRESETS[name]
        chosen_model = model or env.get("LLM_MODEL")
        if not chosen_model:
            raise ConfigError(
                f"No model configured. Set LLM_MODEL or pass --model ({MODEL_DOCS[name]})."
            )
        key_env = preset["key_env"]
        alt_key_env = preset.get("alt_key_env")
        api_key = (
            env.get("LLM_API_KEY")
            or (env.get(key_env) if key_env else None)
            or (env.get(alt_key_env) if alt_key_env else None)
        )
        if key_env and not api_key:
            hint = (
                ""
                if explicit
                else " For Google AI Studio set LLM_PROVIDER=gemini and GEMINI_API_KEY."
            )
            raise ConfigError(f"No API key found. Set {key_env} (or LLM_API_KEY).{hint}")
        thinking = _thinking(name, env.get("LLM_THINKING"))
        raw_temperature = env.get("LLM_TEMPERATURE")
        if raw_temperature:
            temperature: float | None = float(raw_temperature)
        else:
            temperature = None if name in OMIT_TEMPERATURE_BY_DEFAULT else 0.0
        return cls(
            provider=name,
            model=chosen_model,
            base_url=env.get("LLM_BASE_URL") or str(preset["base_url"]),
            api_key=api_key,
            temperature=temperature,
            max_tokens=int(env.get("LLM_MAX_TOKENS", str(DEFAULT_MAX_TOKENS.get(name, 1024)))),
            timeout_s=float(env.get("LLM_TIMEOUT_S", "60")),
            max_retries=int(env.get("LLM_MAX_RETRIES", "4")),
            thinking=thinking,
        )


def _detect_provider(env: Mapping[str, str]) -> str:
    has_gemini = bool(env.get("GEMINI_API_KEY") or env.get("GOOGLE_API_KEY"))
    return "gemini" if has_gemini and not env.get("GROQ_API_KEY") else "groq"


def _thinking(provider: str, raw: str | None) -> str | None:
    value = (raw or "").strip().lower()
    if not value:
        return None
    if provider != "gemini":
        raise ConfigError("LLM_THINKING is only supported with LLM_PROVIDER=gemini.")
    if value in THINKING_LEVELS:
        return value
    try:
        budget = int(value)
    except ValueError:
        budget = None
    if budget is None or budget < -1:
        levels = ", ".join(sorted(THINKING_LEVELS))
        raise ConfigError(f"LLM_THINKING must be one of {levels} or a token budget (-1, 0, 1...).")
    return str(budget)


@dataclass(frozen=True)
class Budget:
    max_steps: int = 10
    max_total_tokens: int = 60_000
    max_wall_s: float = 120.0
    max_sql_calls: int = 6
    max_grounding_rejections: int = 2
    max_guard_blocks: int = 3
    max_repeat_actions: int = 3
    max_rows: int = 200
    sql_timeout_s: float = 5.0

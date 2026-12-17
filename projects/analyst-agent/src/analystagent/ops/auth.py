from __future__ import annotations

import hmac
import re
from collections.abc import Iterable
from dataclasses import dataclass

from analystagent.config import ConfigError

LEGACY_KEY_NAME = "default"
ANONYMOUS = "anonymous"
NAME_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,31}$")
SEPARATORS = re.compile(r"[,\s]+")


def secrets_equal(candidate: str | None, expected: str | None) -> bool:
    if not candidate or not expected:
        return False
    return hmac.compare_digest(candidate.encode("utf-8"), expected.encode("utf-8"))


def parse_api_keys(raw: str | None) -> tuple[tuple[str, str], ...]:
    if not raw or not raw.strip():
        return ()
    entries: list[tuple[str, str]] = []
    for position, token in enumerate((t for t in SEPARATORS.split(raw.strip()) if t), start=1):
        name, separator, key = token.partition("=")
        if not separator or not key:
            raise ConfigError(f"ANALYST_API_KEYS entry {position} must look like name=key.")
        if not NAME_PATTERN.match(name):
            raise ConfigError(
                f"ANALYST_API_KEYS entry {position}: the name must be 1-32 characters from "
                "letters, digits, '_', '.' or '-', starting with a letter or digit."
            )
        entries.append((name, key))
    names = [name for name, _ in entries]
    duplicated = sorted({name for name in names if names.count(name) > 1})
    if duplicated:
        raise ConfigError(f"ANALYST_API_KEYS repeats the name '{duplicated[0]}'.")
    if LEGACY_KEY_NAME in names:
        raise ConfigError(
            f"ANALYST_API_KEYS may not use the name '{LEGACY_KEY_NAME}': it is reserved for "
            "ANALYST_API_KEY."
        )
    return tuple(entries)


@dataclass(frozen=True)
class ApiKeys:
    entries: tuple[tuple[str, str], ...] = ()

    @classmethod
    def build(cls, legacy_key: str | None, named: Iterable[tuple[str, str]] = ()) -> ApiKeys:
        entries = list(named)
        if legacy_key:
            entries.insert(0, (LEGACY_KEY_NAME, legacy_key))
        values = [key for _, key in entries]
        if len(set(values)) != len(values):
            raise ConfigError("Two API keys have the same value; every key must be unique.")
        return cls(tuple(entries))

    def __bool__(self) -> bool:
        return bool(self.entries)

    @property
    def names(self) -> tuple[str, ...]:
        return tuple(name for name, _ in self.entries)

    @property
    def values(self) -> tuple[str, ...]:
        return tuple(key for _, key in self.entries)

    def identify(self, candidate: str | None) -> str | None:
        if not candidate:
            return None
        matched: str | None = None
        for name, key in self.entries:
            if secrets_equal(candidate, key) and matched is None:
                matched = name
        return matched

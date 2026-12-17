from __future__ import annotations

import json
import logging
import re
import sys
import threading
from contextvars import ContextVar
from datetime import UTC, datetime
from typing import IO, Any

request_id_var: ContextVar[str | None] = ContextVar("analyst_request_id", default=None)

REDACTED = "[REDACTED]"
LOGGER_NAME = "analystagent"
HANDLER_MARK = "_analystagent_handler"
FRAMEWORK_LOGGERS = ("uvicorn", "uvicorn.error")
MIN_SECRET_LENGTH = 4
MAX_EXCEPTION_CHARS = 4000

RESERVED = frozenset(logging.LogRecord("", 0, "", 0, "", (), None).__dict__) | {
    "message",
    "asctime",
    "taskName",
}
SECRET_KEY_NAMES = frozenset(
    {"api_key", "apikey", "x_api_key", "token", "secret", "password", "passwd", "authorization"}
)
PATTERNS = (
    (re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]+"), f"Bearer {REDACTED}"),
    (re.compile(r"\bgsk_[A-Za-z0-9]{8,}"), REDACTED),
    (re.compile(r"\bsk-[A-Za-z0-9_-]{8,}"), REDACTED),
    (re.compile(r"\bAIza[A-Za-z0-9_-]{20,}"), REDACTED),
    (
        re.compile(
            r"(?i)\b(api[_-]?key|token|secret|password|passwd|authorization)(\"?\s*[:=]\s*\"?)"
            r"(?!\[REDACTED\])[^\s,;\"'}\]]+"
        ),
        rf"\1\2{REDACTED}",
    ),
)

_secrets: set[str] = set()
_secrets_lock = threading.Lock()


def register_secret(value: str | None) -> None:
    if value and len(value) >= MIN_SECRET_LENGTH:
        with _secrets_lock:
            _secrets.add(value)


def clear_secrets() -> None:
    with _secrets_lock:
        _secrets.clear()


def redact(text: str) -> str:
    cleaned = text
    with _secrets_lock:
        known = sorted(_secrets, key=len, reverse=True)
    for secret in known:
        cleaned = cleaned.replace(secret, REDACTED)
    for pattern, replacement in PATTERNS:
        cleaned = pattern.sub(replacement, cleaned)
    return cleaned


def _scrub(value: Any) -> Any:
    if isinstance(value, str):
        return redact(value)
    if isinstance(value, bool | int | float) or value is None:
        return value
    if isinstance(value, dict):
        return {str(key): _scrub_field(str(key), item) for key, item in value.items()}
    if isinstance(value, list | tuple | set | frozenset):
        return [_scrub(item) for item in value]
    return redact(str(value))


def _scrub_field(key: str, value: Any) -> Any:
    if key.lower().replace("-", "_") in SECRET_KEY_NAMES and value is not None:
        return REDACTED
    return _scrub(value)


def _extras(record: logging.LogRecord) -> dict[str, Any]:
    return {
        key: _scrub_field(key, value)
        for key, value in record.__dict__.items()
        if key not in RESERVED and not key.startswith("_")
    }


def _exception_text(record: logging.LogRecord, formatter: logging.Formatter) -> str | None:
    if not record.exc_info:
        return None
    text = redact(formatter.formatException(record.exc_info))
    return text[:MAX_EXCEPTION_CHARS]


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "ts": datetime.fromtimestamp(record.created, UTC).isoformat(timespec="milliseconds"),
            "level": record.levelname,
            "logger": record.name,
            "msg": redact(record.getMessage()),
            "request_id": request_id_var.get(),
        }
        payload.update(_extras(record))
        if record.exc_info:
            payload["exc_type"] = record.exc_info[0].__name__ if record.exc_info[0] else None
            payload["exc"] = _exception_text(record, self)
        return json.dumps(payload, ensure_ascii=False, default=str)


class TextFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        stamp = datetime.fromtimestamp(record.created, UTC).strftime("%H:%M:%S")
        request_id = request_id_var.get()
        head = f"{stamp} {record.levelname:<7} {record.name}"
        if request_id:
            head += f" [{request_id}]"
        message = redact(record.getMessage()).replace("\n", "\\n")
        extras = " ".join(f"{key}={value}" for key, value in _extras(record).items())
        line = f"{head} {message}" + (f" {extras}" if extras else "")
        line = line.replace("\n", "\\n")
        text = _exception_text(record, self)
        if text:
            line += " | " + text.replace("\n", "\\n")
        return line


def _managed_loggers() -> list[logging.Logger]:
    return [logging.getLogger(name) for name in (LOGGER_NAME, *FRAMEWORK_LOGGERS)]


def unconfigure_logging() -> None:
    for target in _managed_loggers():
        for handler in list(target.handlers):
            if getattr(handler, HANDLER_MARK, False):
                target.removeHandler(handler)
        target.propagate = True
        target.setLevel(logging.NOTSET)


def configure_logging(
    level: str = "INFO", fmt: str = "text", stream: IO[str] | None = None
) -> logging.Logger:
    handler = logging.StreamHandler(stream or sys.stderr)
    setattr(handler, HANDLER_MARK, True)
    handler.setFormatter(JsonFormatter() if fmt == "json" else TextFormatter())
    for target in _managed_loggers():
        for existing in list(target.handlers):
            if getattr(existing, HANDLER_MARK, False):
                target.removeHandler(existing)
        target.addHandler(handler)
        target.setLevel(level.upper())
        target.propagate = False
    return logging.getLogger(LOGGER_NAME)

from __future__ import annotations

import io
import json
import logging

import pytest

from analystagent.ops import logs
from analystagent.ops.logs import (
    JsonFormatter,
    TextFormatter,
    configure_logging,
    redact,
    register_secret,
    request_id_var,
)


@pytest.fixture(autouse=True)
def clean_secrets():
    logs.clear_secrets()
    yield
    logs.clear_secrets()
    logs.unconfigure_logging()


def record(message="hello", level=logging.INFO, exc_info=None, **extra):
    rec = logging.LogRecord("analystagent.test", level, __file__, 1, message, (), exc_info)
    for key, value in extra.items():
        setattr(rec, key, value)
    return rec


@pytest.mark.parametrize(
    ("raw", "must_not_contain"),
    [
        ("Authorization: Bearer abc.def-123", "abc.def-123"),
        ("curl -H 'Authorization: Bearer abcdefghijkl'", "abcdefghijkl"),
        ("key gsk_AbCdEf1234567890 leaked", "gsk_AbCdEf1234567890"),
        ("key sk-proj_abcdef1234567890 leaked", "sk-proj_abcdef1234567890"),
        (
            "key AIzaSyA1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6 leaked",
            "AIzaSyA1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6",
        ),
        (
            "GET /models?key=AIzaSyA1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6",
            "AIzaSyA1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6",
        ),
        ("api_key=supersecretvalue", "supersecretvalue"),
        ("API-KEY: supersecretvalue", "supersecretvalue"),
        ('{"password": "hunter2hunter2"}', "hunter2hunter2"),
        ("token=abc123xyz789", "abc123xyz789"),
        ("secret = topsecret99", "topsecret99"),
    ],
)
def test_common_secret_shapes_are_redacted(raw, must_not_contain):
    cleaned = redact(raw)
    assert must_not_contain not in cleaned
    assert "[REDACTED]" in cleaned


def test_innocent_text_is_left_alone():
    text = "run 12 finished: 3 steps, 1500 tokens, tokens=1500, max_tokens limit"
    assert redact(text) == text


def test_registered_secret_values_are_removed_everywhere():
    register_secret("my-very-private-value")
    assert redact("prefix my-very-private-value suffix") == "prefix [REDACTED] suffix"


def test_very_short_values_are_not_registered():
    register_secret("ab")
    register_secret(None)
    assert redact("ab ab ab") == "ab ab ab"


def test_longer_secrets_are_replaced_before_their_substrings():
    register_secret("abcd")
    register_secret("abcdefgh")
    assert redact("x abcdefgh y") == "x [REDACTED] y"


def test_json_formatter_emits_one_valid_object_per_line():
    token = request_id_var.set("req-1234abcd")
    try:
        line = JsonFormatter().format(record("done", run_id=7, status="answered"))
    finally:
        request_id_var.reset(token)
    payload = json.loads(line)
    assert "\n" not in line
    assert payload["msg"] == "done" and payload["level"] == "INFO"
    assert payload["logger"] == "analystagent.test"
    assert payload["request_id"] == "req-1234abcd"
    assert payload["run_id"] == 7 and payload["status"] == "answered"
    assert payload["ts"].endswith("+00:00")


def test_json_formatter_redacts_messages_and_extra_fields():
    register_secret("registered-secret")
    line = JsonFormatter().format(
        record(
            "calling with Bearer abc.def",
            api_key="plain-key-value",
            note="contains registered-secret",
            nested={"authorization": "x", "ok": 1, "text": "token=zzzzzz"},
            items=["gsk_AAAAAAAAAAAA"],
        )
    )
    assert "abc.def" not in line and "plain-key-value" not in line
    assert "registered-secret" not in line and "zzzzzz" not in line
    assert "gsk_AAAAAAAAAAAA" not in line
    payload = json.loads(line)
    assert payload["api_key"] == "[REDACTED]"
    assert payload["nested"]["authorization"] == "[REDACTED]" and payload["nested"]["ok"] == 1


def test_json_formatter_handles_unserialisable_extras():
    payload = json.loads(JsonFormatter().format(record(thing=object())))
    assert isinstance(payload["thing"], str)


def test_json_formatter_includes_a_redacted_exception():
    try:
        raise ValueError("failed with api_key=leakedvalue123")
    except ValueError:
        import sys

        line = JsonFormatter().format(record("boom", level=logging.ERROR, exc_info=sys.exc_info()))
    payload = json.loads(line)
    assert payload["exc_type"] == "ValueError"
    assert "leakedvalue123" not in line and "Traceback" in payload["exc"]


def test_text_formatter_is_single_line_and_redacted():
    token = request_id_var.set("req-text0001")
    try:
        line = TextFormatter().format(record("line one\nline two token=abcdef12345", user="a\nb"))
    finally:
        request_id_var.reset(token)
    assert "\n" not in line
    assert "req-text0001" in line and "abcdef12345" not in line
    assert "line one\\nline two" in line and "user=a\\nb" in line


def test_configure_logging_is_idempotent_and_does_not_propagate():
    stream = io.StringIO()
    first = configure_logging("INFO", "json", stream)
    second = configure_logging("INFO", "json", stream)
    assert first is second and first.propagate is False
    marked = [h for h in first.handlers if getattr(h, logs.HANDLER_MARK, False)]
    assert len(marked) == 1
    logging.getLogger("analystagent.sub").info("one line", extra={"k": "v"})
    lines = stream.getvalue().strip().splitlines()
    assert len(lines) == 1 and json.loads(lines[0])["k"] == "v"


def test_configure_logging_respects_the_level_and_text_format():
    stream = io.StringIO()
    configure_logging("WARNING", "text", stream)
    child = logging.getLogger("analystagent.level")
    child.info("hidden")
    child.warning("shown")
    output = stream.getvalue()
    assert "hidden" not in output and "shown" in output


def test_framework_loggers_use_the_same_structured_handler():
    stream = io.StringIO()
    configure_logging("INFO", "json", stream)
    logging.getLogger("uvicorn.error").info("Application startup complete.")
    logging.getLogger("uvicorn").warning("shutting down")
    lines = [json.loads(line) for line in stream.getvalue().strip().splitlines()]
    assert [line["msg"] for line in lines] == ["Application startup complete.", "shutting down"]
    assert {line["logger"] for line in lines} == {"uvicorn.error", "uvicorn"}
    assert all(line["level"] in {"INFO", "WARNING"} for line in lines)


def test_unconfigure_logging_restores_default_propagation():
    configure_logging("INFO", "json", io.StringIO())
    logs.unconfigure_logging()
    for name in ("analystagent", "uvicorn", "uvicorn.error"):
        logger = logging.getLogger(name)
        assert logger.propagate is True
        assert not [h for h in logger.handlers if getattr(h, logs.HANDLER_MARK, False)]

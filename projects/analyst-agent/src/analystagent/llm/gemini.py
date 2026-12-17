from __future__ import annotations

import copy
import json
import re
import threading
import time
import uuid
from collections import OrderedDict
from collections.abc import Callable
from typing import Any

import httpx

from analystagent.config import THINKING_LEVELS, LLMSettings
from analystagent.llm.base import (
    LLMError,
    LLMQuotaError,
    LLMResponse,
    LLMToolFormatError,
    ToolCall,
    Usage,
)

RETRYABLE_STATUS = frozenset({408, 429, 500, 502, 503, 504})
BACKOFF_BASE_S = 1.0
BACKOFF_CAP_S = 30.0
SKIP_SIGNATURE = "skip_thought_signature_validator"
TOOL_FORMAT_FINISH = frozenset(
    {
        "MALFORMED_FUNCTION_CALL",
        "UNEXPECTED_TOOL_CALL",
        "TOO_MANY_TOOL_CALLS",
        "MISSING_THOUGHT_SIGNATURE",
        "MALFORMED_RESPONSE",
    }
)
BLOCKED_FINISH = frozenset(
    {"SAFETY", "RECITATION", "LANGUAGE", "BLOCKLIST", "PROHIBITED_CONTENT", "SPII", "MODEL_ARMOR"}
)
MODEL_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
SCHEMA_KEYS = (
    "description",
    "enum",
    "format",
    "nullable",
    "minimum",
    "maximum",
    "minItems",
    "maxItems",
    "minLength",
    "maxLength",
    "required",
)
SCHEMA_TYPES = {
    "string": "STRING",
    "integer": "INTEGER",
    "number": "NUMBER",
    "boolean": "BOOLEAN",
    "array": "ARRAY",
    "object": "OBJECT",
}
RETRY_DELAY = re.compile(r"^(\d+(?:\.\d+)?)s$")


class PartStore:
    def __init__(self, capacity: int = 4096) -> None:
        self._capacity = capacity
        self._items: OrderedDict[str, dict[str, Any]] = OrderedDict()
        self._lock = threading.Lock()

    def put(self, key: str, part: dict[str, Any]) -> None:
        with self._lock:
            self._items[key] = copy.deepcopy(part)
            self._items.move_to_end(key)
            while len(self._items) > self._capacity:
                self._items.popitem(last=False)

    def get(self, key: str) -> dict[str, Any] | None:
        with self._lock:
            part = self._items.get(key)
            if part is None:
                return None
            self._items.move_to_end(key)
            return copy.deepcopy(part)

    def __len__(self) -> int:
        with self._lock:
            return len(self._items)


SHARED_PARTS = PartStore()


def convert_schema(schema: Any, definitions: dict[str, Any] | None = None, depth: int = 0) -> Any:
    if not isinstance(schema, dict) or depth > 12:
        return {"type": "STRING"}
    defs = definitions if definitions is not None else dict(schema.get("$defs") or {})
    reference = schema.get("$ref")
    if isinstance(reference, str) and reference.startswith("#/$defs/"):
        target = defs.get(reference.rsplit("/", 1)[-1])
        return convert_schema(target, defs, depth + 1) if target else {"type": "STRING"}
    nullable = False
    options = schema.get("anyOf") or schema.get("oneOf")
    if isinstance(options, list):
        concrete = [o for o in options if not (isinstance(o, dict) and o.get("type") == "null")]
        nullable = len(concrete) != len(options)
        base = dict(concrete[0]) if concrete else {"type": "string"}
        for key in ("description", "default"):
            if key in schema and key not in base:
                base[key] = schema[key]
        converted = convert_schema(base, defs, depth + 1)
        if nullable and isinstance(converted, dict):
            converted["nullable"] = True
        return converted
    raw_type = schema.get("type")
    if isinstance(raw_type, list):
        kinds = [k for k in raw_type if k != "null"]
        nullable = len(kinds) != len(raw_type)
        raw_type = kinds[0] if kinds else "string"
    out: dict[str, Any] = {"type": SCHEMA_TYPES.get(str(raw_type), "STRING")}
    if raw_type is None and "properties" in schema:
        out["type"] = "OBJECT"
    for key in SCHEMA_KEYS:
        if key in schema and key != "required":
            out[key] = schema[key]
    if "enum" in out:
        out["enum"] = [str(v) for v in out["enum"]]
        out["type"] = "STRING"
    if nullable:
        out["nullable"] = True
    properties = schema.get("properties")
    if isinstance(properties, dict):
        out["properties"] = {
            str(name): convert_schema(sub, defs, depth + 1) for name, sub in properties.items()
        }
        required = [str(r) for r in schema.get("required") or [] if r in properties]
        if required:
            out["required"] = required
    items = schema.get("items")
    if out["type"] == "ARRAY":
        out["items"] = convert_schema(items, defs, depth + 1) if items else {"type": "STRING"}
    return out


def convert_tools(tools: list[dict[str, Any]]) -> list[dict[str, Any]]:
    declarations = []
    for tool in tools:
        function = tool.get("function") or {}
        declaration: dict[str, Any] = {
            "name": str(function.get("name") or ""),
            "description": str(function.get("description") or ""),
        }
        parameters = convert_schema(function.get("parameters") or {})
        if parameters.get("properties"):
            declaration["parameters"] = parameters
        declarations.append(declaration)
    return [{"functionDeclarations": declarations}] if declarations else []


def _scrub(text: str, secret: str | None) -> str:
    return text.replace(secret, "***") if secret else text


def _error_body(response: httpx.Response) -> dict[str, Any]:
    try:
        data = response.json()
    except ValueError:
        return {}
    if isinstance(data, list) and data:
        data = data[0]
    error = data.get("error") if isinstance(data, dict) else None
    return error if isinstance(error, dict) else {}


def _retry_delay_s(error: dict[str, Any]) -> float | None:
    for detail in error.get("details") or []:
        if not isinstance(detail, dict):
            continue
        match = RETRY_DELAY.match(str(detail.get("retryDelay") or ""))
        if match:
            return float(match.group(1))
    return None


def _daily_quota_exhausted(error: dict[str, Any]) -> bool:
    for detail in error.get("details") or []:
        if not isinstance(detail, dict):
            continue
        for violation in detail.get("violations") or []:
            quota = str(violation.get("quotaId", "")) if isinstance(violation, dict) else ""
            if "perday" in quota.lower():
                return True
    return False


class GeminiClient:
    def __init__(
        self,
        settings: LLMSettings,
        http_client: httpx.Client | None = None,
        sleep: Callable[[float], None] = time.sleep,
        parts: PartStore | None = None,
        new_id: Callable[[], str] | None = None,
    ) -> None:
        model = settings.model.removeprefix("models/")
        if not MODEL_PATTERN.match(model):
            raise LLMError(f"invalid model id '{settings.model}'")
        self._settings = settings
        self._model = model
        self._http = http_client or httpx.Client(timeout=settings.timeout_s)
        self._sleep = sleep
        self._parts = parts if parts is not None else SHARED_PARTS
        self._new_id = new_id or (lambda: f"gc_{uuid.uuid4().hex[:16]}")

    @property
    def endpoint(self) -> str:
        return f"{self._settings.base_url.rstrip('/')}/models/{self._model}:generateContent"

    def chat(self, messages: list[dict[str, Any]], tools: list[dict[str, Any]]) -> LLMResponse:
        payload = self.build_payload(messages, tools)
        started = time.perf_counter()
        response = self._post(payload)
        return self._parse(response, time.perf_counter() - started)

    def build_payload(
        self, messages: list[dict[str, Any]], tools: list[dict[str, Any]]
    ) -> dict[str, Any]:
        system, contents = self._translate(messages)
        settings = self._settings
        config: dict[str, Any] = {"maxOutputTokens": settings.max_tokens}
        if settings.temperature is not None:
            config["temperature"] = settings.temperature
        if settings.thinking:
            if settings.thinking in THINKING_LEVELS:
                config["thinkingConfig"] = {"thinkingLevel": settings.thinking.upper()}
            else:
                config["thinkingConfig"] = {"thinkingBudget": int(settings.thinking)}
        payload: dict[str, Any] = {"contents": contents, "generationConfig": config}
        if system:
            payload["systemInstruction"] = {"parts": [{"text": system}]}
        declared = convert_tools(tools)
        if declared:
            payload["tools"] = declared
            payload["toolConfig"] = {"functionCallingConfig": {"mode": "AUTO"}}
        return payload

    def _translate(self, messages: list[dict[str, Any]]) -> tuple[str, list[dict[str, Any]]]:
        system: list[str] = []
        contents: list[dict[str, Any]] = []
        names: dict[str, tuple[str, str | None]] = {}

        def push(role: str, parts: list[dict[str, Any]]) -> None:
            if not parts:
                return
            if contents and contents[-1]["role"] == role:
                contents[-1]["parts"].extend(parts)
            else:
                contents.append({"role": role, "parts": list(parts)})

        for message in messages:
            role = message.get("role")
            text = message.get("content")
            if role == "system":
                if isinstance(text, str) and text.strip():
                    system.append(text)
            elif role == "user":
                if isinstance(text, str) and text.strip():
                    push("user", [{"text": text}])
            elif role == "assistant":
                push("model", self._assistant_parts(message, names))
            elif role == "tool":
                call_id = str(message.get("tool_call_id") or "")
                name, server_id = names.get(call_id, ("tool_result", None))
                response: dict[str, Any] = {
                    "name": name,
                    "response": {"result": text if isinstance(text, str) else json.dumps(text)},
                }
                if server_id:
                    response["id"] = server_id
                push("user", [{"functionResponse": response}])
        return "\n\n".join(system), contents

    def _assistant_parts(
        self, message: dict[str, Any], names: dict[str, tuple[str, str | None]]
    ) -> list[dict[str, Any]]:
        parts: list[dict[str, Any]] = []
        text = message.get("content")
        if isinstance(text, str) and text.strip():
            parts.append({"text": text})
        first_call = True
        for call in message.get("tool_calls") or []:
            call_id = str(call.get("id") or "")
            function = call.get("function") or {}
            part = self._parts.get(call_id)
            if part is None:
                try:
                    args = json.loads(function.get("arguments") or "{}")
                except ValueError:
                    args = {}
                part = {
                    "functionCall": {
                        "name": str(function.get("name") or ""),
                        "args": args if isinstance(args, dict) else {},
                    }
                }
                if first_call:
                    part["thoughtSignature"] = SKIP_SIGNATURE
            first_call = False
            call_body = part.get("functionCall") or {}
            names[call_id] = (str(call_body.get("name") or ""), call_body.get("id"))
            parts.append(part)
        return parts

    def _post(self, payload: dict[str, Any]) -> httpx.Response:
        settings = self._settings
        headers = {"content-type": "application/json"}
        if settings.api_key:
            headers["x-goog-api-key"] = settings.api_key
        last_error = "no attempt made"
        last_status: int | None = None
        for attempt in range(settings.max_retries + 1):
            try:
                response = self._http.post(self.endpoint, json=payload, headers=headers)
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                last_error = type(exc).__name__
                last_status = None
                self._backoff(attempt, None)
                continue
            if response.status_code < 400:
                return response
            error = _error_body(response)
            if response.status_code == 429 and _daily_quota_exhausted(error):
                raise LLMQuotaError(
                    "daily quota exhausted for this model: "
                    + _scrub(str(error.get("message") or "")[:200], settings.api_key),
                    status=429,
                )
            if response.status_code in RETRYABLE_STATUS:
                last_error = f"HTTP {response.status_code}"
                last_status = response.status_code
                header = response.headers.get("retry-after")
                hinted = _retry_delay_s(error)
                self._backoff(attempt, header if header else (str(hinted) if hinted else None))
                continue
            raise self._failure(response, error)
        raise LLMError(f"retries exhausted ({last_error})", status=last_status)

    def _failure(self, response: httpx.Response, error: dict[str, Any]) -> LLMError:
        key = self._settings.api_key
        status = response.status_code
        message = _scrub(str(error.get("message") or response.text)[:300], key)
        text = f"{error.get('status', '')} {message}".lower()
        if "api key not valid" in text or "api_key_invalid" in text or "api key expired" in text:
            return LLMError("Google rejected the API key (check GEMINI_API_KEY)", status=401)
        if status == 404:
            return LLMError(f"model not found: check LLM_MODEL ({message})", status=404)
        if status == 400 and "thought_signature" in text:
            return LLMError(f"thought signature rejected: {message}", status=400)
        return LLMError(f"HTTP {status}: {message}", status=status)

    def _backoff(self, attempt: int, retry_after: str | None) -> None:
        if attempt >= self._settings.max_retries:
            return
        delay = min(BACKOFF_CAP_S, BACKOFF_BASE_S * (2**attempt))
        if retry_after:
            try:
                delay = min(BACKOFF_CAP_S, max(0.0, float(retry_after)))
            except ValueError:
                pass
        self._sleep(delay)

    def _parse(self, response: httpx.Response, latency: float) -> LLMResponse:
        try:
            data = response.json()
        except ValueError as exc:
            raise LLMError("unexpected response shape from provider") from exc
        if not isinstance(data, dict):
            raise LLMError("unexpected response shape from provider")
        usage = _usage(data.get("usageMetadata"))
        candidates = data.get("candidates") or []
        if not candidates:
            feedback = data.get("promptFeedback") or {}
            reason = feedback.get("blockReason")
            if reason:
                raise LLMError(f"prompt blocked by Google ({reason})", status=400)
            raise LLMError("unexpected response shape from provider")
        candidate = candidates[0] if isinstance(candidates[0], dict) else {}
        finish = str(candidate.get("finishReason") or "")
        content = candidate.get("content") if isinstance(candidate.get("content"), dict) else {}
        texts: list[str] = []
        calls: list[ToolCall] = []
        for part in content.get("parts") or []:
            if not isinstance(part, dict):
                continue
            if isinstance(part.get("functionCall"), dict):
                calls.append(self._register(part, len(calls)))
            elif isinstance(part.get("text"), str) and not part.get("thought"):
                texts.append(part["text"])
        text = "".join(texts) or None
        if not calls and text is None:
            self._raise_empty(finish)
        mapped = (
            "tool_calls"
            if calls
            else {"STOP": "stop", "MAX_TOKENS": "length"}.get(finish, finish.lower())
        )
        return LLMResponse(
            content=text,
            tool_calls=tuple(calls),
            usage=usage,
            finish_reason=mapped,
            latency_s=latency,
        )

    def _register(self, part: dict[str, Any], index: int) -> ToolCall:
        body = part["functionCall"]
        call_id = self._new_id()
        self._parts.put(call_id, part)
        name = str(body.get("name") or "")
        args = body.get("args")
        if args is None:
            args = {}
        if not isinstance(args, dict):
            return ToolCall(call_id, name, None, str(args), "arguments must be a JSON object")
        return ToolCall(call_id, name, args, json.dumps(args, ensure_ascii=False))

    @staticmethod
    def _raise_empty(finish: str) -> None:
        if finish in TOOL_FORMAT_FINISH:
            raise LLMToolFormatError(f"model produced an unusable tool call ({finish})")
        if finish == "MAX_TOKENS":
            raise LLMToolFormatError(
                "model reached the output token limit before answering; raise LLM_MAX_TOKENS "
                "or lower LLM_THINKING"
            )
        if finish in BLOCKED_FINISH:
            raise LLMError(f"response blocked by Google ({finish})", status=400)
        raise LLMError(f"model returned no content (finishReason={finish or 'none'})")


def _usage(raw: Any) -> Usage:
    data = raw if isinstance(raw, dict) else {}
    prompt = int(data.get("promptTokenCount") or 0)
    output = int(data.get("candidatesTokenCount") or 0) + int(data.get("thoughtsTokenCount") or 0)
    return Usage(prompt_tokens=prompt, completion_tokens=output)

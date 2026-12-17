from __future__ import annotations

import base64
import json
import re
from typing import TYPE_CHECKING, Any

from analystagent.ops.preflight import INVALID_KEY, PROBE_NUMBER, PROBE_OK, PROBE_TOOL

if TYPE_CHECKING:
    from analystagent.ops.stub_llm import StubState

MODEL_ROUTE = re.compile(r"^/v1beta/models/([^/:]+)(:generateContent)?$")
SKIP_VALUES = frozenset(
    {"skip_thought_signature_validator", "context_engineering_is_the_way_to_go"}
)
TOP_LEVEL = frozenset(
    {
        "contents",
        "systemInstruction",
        "tools",
        "toolConfig",
        "generationConfig",
        "safetySettings",
        "cachedContent",
    }
)
GENERATION_KEYS = frozenset(
    {
        "temperature",
        "maxOutputTokens",
        "thinkingConfig",
        "topP",
        "topK",
        "candidateCount",
        "stopSequences",
        "responseMimeType",
        "seed",
    }
)
THINKING_KEYS = frozenset({"thinkingLevel", "thinkingBudget", "includeThoughts"})
SCHEMA_TYPES = frozenset({"STRING", "NUMBER", "INTEGER", "BOOLEAN", "ARRAY", "OBJECT", "NULL"})


def error_body(code: int, message: str, status: str, details: list[Any] | None = None) -> dict:
    error: dict[str, Any] = {"code": code, "message": message, "status": status}
    if details:
        error["details"] = details
    return {"error": error}


def _signature(state: StubState) -> str:
    state.counter += 1
    value = base64.b64encode(f"stub-signature-{state.counter}".encode()).decode()
    state.issued.add(value)
    return value


def _check_schema(schema: Any, path: str) -> str | None:
    if not isinstance(schema, dict):
        return f"Invalid value at '{path}' (type must be an object)"
    kind = schema.get("type")
    if kind is not None and kind not in SCHEMA_TYPES:
        return f"Invalid value at '{path}.type' (Type), \"{kind}\""
    for name, sub in (schema.get("properties") or {}).items():
        problem = _check_schema(sub, f"{path}.properties[{name}]")
        if problem:
            return problem
    if isinstance(schema.get("items"), dict):
        return _check_schema(schema["items"], f"{path}.items")
    return None


def _validate_tools(tools: Any) -> str | None:
    if tools is None:
        return None
    if not isinstance(tools, list):
        return "Invalid value at 'tools'"
    for ti, tool in enumerate(tools):
        for di, declaration in enumerate((tool or {}).get("functionDeclarations") or []):
            where = f"tools[{ti}].function_declarations[{di}]"
            if not declaration.get("name"):
                return f"Invalid value at '{where}.name' (empty)"
            if "parameters" in declaration:
                problem = _check_schema(declaration["parameters"], f"{where}.parameters")
                if problem:
                    return problem
    return None


def _validate_config(config: Any) -> str | None:
    if config is None:
        return None
    unknown = set(config) - GENERATION_KEYS
    if unknown:
        return f"Unknown name \"{sorted(unknown)[0]}\" at 'generation_config': Cannot find field."
    unknown = set(config.get("thinkingConfig") or {}) - THINKING_KEYS
    if unknown:
        return f"Unknown name \"{sorted(unknown)[0]}\" at 'generation_config.thinking_config'"
    return None


def _validate_contents(state: StubState, contents: Any) -> str | None:
    if not isinstance(contents, list) or not contents:
        return "contents is not specified"
    for index, content in enumerate(contents):
        parts = content.get("parts") if isinstance(content, dict) else None
        if content.get("role") not in ("user", "model") or not parts:
            return f"Invalid contents[{index}]: role must be user or model and parts non-empty"
    for index, content in enumerate(contents):
        if content["role"] != "model":
            continue
        calls = [p["functionCall"] for p in content["parts"] if "functionCall" in p]
        if not calls:
            continue
        follow = contents[index + 1] if index + 1 < len(contents) else None
        responses = (
            [p["functionResponse"] for p in follow["parts"] if "functionResponse" in p]
            if follow and follow["role"] == "user"
            else []
        )
        if follow is not None and len(responses) != len(calls):
            return (
                "Please ensure that the number of function response parts is equal to the "
                "number of function call parts of the function call turn."
            )
        for call, response in zip(calls, responses, strict=False):
            if not response.get("name"):
                return (
                    f"GenerateContentRequest.contents[{index + 1}].parts[0].function_response."
                    "name: Name cannot be empty."
                )
            if response["name"] != call.get("name"):
                return "function_response.name does not match the function call"
    turn_start = max(
        (
            i
            for i, c in enumerate(contents)
            if c["role"] == "user" and any("text" in p for p in c["parts"])
        ),
        default=-1,
    )
    for index in range(turn_start + 1, len(contents)):
        content = contents[index]
        if content["role"] != "model":
            continue
        calls = [p for p in content["parts"] if "functionCall" in p]
        if not calls:
            continue
        first = calls[0]
        signature = first.get("thoughtSignature")
        name = first["functionCall"].get("name")
        if state.require_signature and not signature:
            return (
                f"Function call `{name}` in the `{index}.` content block is missing a "
                "`thought_signature`."
            )
        if signature and signature not in state.issued and signature not in SKIP_VALUES:
            return "Corrupted thought signature."
        if any("thoughtSignature" in extra for extra in calls[1:]):
            return "Only the first function call part may carry a thought_signature."
    return None


def _to_messages(contents: list[dict[str, Any]]) -> list[dict[str, Any]]:
    messages: list[dict[str, Any]] = []
    for content in contents:
        parts = content["parts"]
        if content["role"] == "user" and any("functionResponse" in p for p in parts):
            messages.append({"role": "tool", "content": "result"})
            continue
        text = " ".join(str(p["text"]) for p in parts if "text" in p)
        messages.append(
            {"role": "user" if content["role"] == "user" else "assistant", "content": text}
        )
    return messages


def _reply(state: StubState, contents: list[dict[str, Any]]) -> dict[str, Any]:
    from analystagent.ops.stub_llm import build_reply

    messages = _to_messages(contents)
    first_user = next((m["content"] for m in messages if m["role"] == "user"), "")
    last_is_tool = messages[-1]["role"] == "tool"
    parts: list[dict[str, Any]]
    prompt_tokens = max(1, len(str(contents)) // 4)
    if PROBE_OK in first_user:
        parts = [{"text": "OK"}]
    elif PROBE_TOOL in first_user:
        if last_is_tool:
            parts = [{"text": f"The number is {PROBE_NUMBER}."}]
        else:
            state.counter += 1
            parts = [
                {
                    "functionCall": {
                        "id": f"stubcall-{state.counter}",
                        "name": PROBE_TOOL,
                        "args": {},
                    },
                    "thoughtSignature": _signature(state),
                }
            ]
    else:
        reply = build_reply(state, messages)
        prompt_tokens = int(reply["usage"]["prompt_tokens"])
        call = reply["choices"][0]["message"]["tool_calls"][0]["function"]
        state.counter += 1
        parts = [
            {
                "functionCall": {
                    "id": f"stubcall-{state.counter}",
                    "name": call["name"],
                    "args": json.loads(call["arguments"]),
                },
                "thoughtSignature": _signature(state),
            }
        ]
    return {
        "candidates": [{"content": {"role": "model", "parts": parts}, "finishReason": "STOP"}],
        "usageMetadata": {
            "promptTokenCount": prompt_tokens,
            "candidatesTokenCount": 14,
            "thoughtsTokenCount": 10,
            "totalTokenCount": prompt_tokens + 24,
        },
        "modelVersion": "stub-gemini",
    }


def quota_failure(mode: str) -> tuple[int, dict[str, Any]]:
    if mode == "daily":
        details = [
            {
                "@type": "type.googleapis.com/google.rpc.QuotaFailure",
                "violations": [
                    {
                        "quotaMetric": "generate_content_free_tier_requests",
                        "quotaId": "GenerateRequestsPerDayPerProjectPerModel-FreeTier",
                    }
                ],
            }
        ]
        message = "You exceeded your current quota, please check your plan and billing details."
        return 429, error_body(429, message, "RESOURCE_EXHAUSTED", details)
    details = [{"@type": "type.googleapis.com/google.rpc.RetryInfo", "retryDelay": "1s"}]
    return 429, error_body(
        429, "Resource has been exhausted (e.g. check quota).", "RESOURCE_EXHAUSTED", details
    )


def handle_gemini(
    state: StubState, method: str, path: str, headers: dict[str, str], body: dict[str, Any]
) -> tuple[int, dict[str, Any]] | None:
    match = MODEL_ROUTE.match(path.split("?", 1)[0])
    if match is None:
        return None
    key = headers.get("x-goog-api-key", "")
    if not key or key == INVALID_KEY or (state.valid_key and key != state.valid_key):
        return 400, error_body(
            400, "API key not valid. Please pass a valid API key.", "INVALID_ARGUMENT"
        )
    if method == "GET":
        model = match.group(1)
        return 200, {
            "name": f"models/{model}",
            "supportedGenerationMethods": ["generateContent", "countTokens"],
            "inputTokenLimit": 1048576,
            "outputTokenLimit": 65536,
        }
    if state.quota_mode:
        return quota_failure(state.quota_mode)
    unknown = set(body) - TOP_LEVEL
    if unknown:
        return 400, error_body(
            400, f'Unknown name "{sorted(unknown)[0]}": Cannot find field.', "INVALID_ARGUMENT"
        )
    for check in (
        _validate_config(body.get("generationConfig")),
        _validate_tools(body.get("tools")),
        _validate_contents(state, body.get("contents")),
    ):
        if check:
            return 400, error_body(400, check, "INVALID_ARGUMENT")
    return 200, _reply(state, body["contents"])

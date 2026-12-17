from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from analystagent import cli
from analystagent.agent.tools import ToolRegistry
from analystagent.config import ConfigError, LLMSettings
from analystagent.llm import (
    GeminiClient,
    LLMError,
    LLMQuotaError,
    LLMToolFormatError,
    OpenAICompatClient,
)
from analystagent.llm.gemini import SKIP_SIGNATURE, PartStore, convert_schema, convert_tools

FIXTURES = Path(__file__).parent / "fixtures" / "gemini"
SECRET = "AIzaSyTestSecretKey0123456789"
ALLOWED_KEYS = {
    "type",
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
    "properties",
    "items",
}
SCHEMA_TYPES = {"STRING", "NUMBER", "INTEGER", "BOOLEAN", "ARRAY", "OBJECT"}
RUN_SQL = {
    "type": "function",
    "function": {
        "name": "run_sql",
        "description": "Run SQL",
        "parameters": {
            "type": "object",
            "properties": {"sql": {"type": "string", "description": "query"}},
            "required": ["sql"],
        },
    },
}
LIST_TABLES = {
    "type": "function",
    "function": {
        "name": "list_tables",
        "description": "List",
        "parameters": {"type": "object", "properties": {}},
    },
}


def load(name: str) -> dict:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def settings(**overrides) -> LLMSettings:
    base = {
        "provider": "gemini",
        "model": "gemini-test",
        "base_url": "https://generativelanguage.example/v1beta",
        "api_key": SECRET,
        "temperature": None,
        "max_tokens": 4096,
        "max_retries": 3,
    }
    base.update(overrides)
    return LLMSettings(**base)


def make_client(handler, **overrides):
    sleeps: list[float] = []
    requests: list[httpx.Request] = []
    counter = iter(range(1, 10_000))

    def recording(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return handler(request)

    http = httpx.Client(transport=httpx.MockTransport(recording))
    client = GeminiClient(
        settings(**overrides),
        http_client=http,
        sleep=sleeps.append,
        parts=PartStore(),
        new_id=lambda: f"call-{next(counter)}",
    )
    return client, sleeps, requests


def text_body(text: str, finish: str = "STOP", usage: dict | None = None) -> dict:
    return {
        "candidates": [
            {"content": {"role": "model", "parts": [{"text": text}]}, "finishReason": finish}
        ],
        "usageMetadata": usage or {"promptTokenCount": 10, "candidatesTokenCount": 4},
    }


def empty_body(finish: str) -> dict:
    return {"candidates": [{"content": {"role": "model", "parts": []}, "finishReason": finish}]}


def error_body(code: int, message: str, status: str, details=None) -> dict:
    error = {"code": code, "message": message, "status": status}
    if details:
        error["details"] = details
    return {"error": error}


def daily_quota() -> dict:
    return error_body(
        429,
        "You exceeded your current quota",
        "RESOURCE_EXHAUSTED",
        [
            {
                "@type": "type.googleapis.com/google.rpc.QuotaFailure",
                "violations": [{"quotaId": "GenerateRequestsPerDayPerProjectPerModel-FreeTier"}],
            }
        ],
    )


def minute_quota(delay: str = "2s") -> dict:
    return error_body(
        429,
        "Resource has been exhausted",
        "RESOURCE_EXHAUSTED",
        [{"@type": "type.googleapis.com/google.rpc.RetryInfo", "retryDelay": delay}],
    )


def user(text: str = "hi") -> dict:
    return {"role": "user", "content": text}


def assistant_calls(calls) -> dict:
    return {
        "role": "assistant",
        "content": None,
        "tool_calls": [
            {
                "id": c.id,
                "type": "function",
                "function": {"name": c.name, "arguments": c.raw_arguments},
            }
            for c in calls
        ],
    }


def test_the_request_matches_the_wire_format_the_official_sdk_sends():
    golden = load("sdk_request.json")
    response = load("tool_calls_response.json")
    client, _, requests = make_client(
        lambda request: httpx.Response(200, json=response),
        max_tokens=2048,
        temperature=0.2,
        thinking="low",
    )
    opening = [{"role": "system", "content": "be brief"}, user("how many?")]
    first = client.chat(opening, [RUN_SQL, LIST_TABLES])
    follow_up = [
        *opening,
        assistant_calls(first.tool_calls),
        {"role": "tool", "tool_call_id": first.tool_calls[0].id, "content": "1 row"},
        {"role": "tool", "tool_call_id": first.tool_calls[1].id, "content": "Album"},
    ]
    client.chat(follow_up, [RUN_SQL, LIST_TABLES])
    sent = json.loads(requests[-1].content)
    assert sent["contents"] == golden["contents"]
    assert sent["systemInstruction"]["parts"] == golden["systemInstruction"]["parts"]
    assert sent["toolConfig"] == golden["toolConfig"]
    sent_sql = sent["tools"][0]["functionDeclarations"][0]
    assert sent_sql == golden["tools"][0]["functionDeclarations"][0]
    assert "parameters" not in sent["tools"][0]["functionDeclarations"][1]
    config = sent["generationConfig"]
    assert config["temperature"] == golden["generationConfig"]["temperature"]
    assert config["maxOutputTokens"] == golden["generationConfig"]["maxOutputTokens"]
    assert list(config["thinkingConfig"].values()) == ["LOW"]
    assert set(sent) <= {
        "contents",
        "systemInstruction",
        "tools",
        "toolConfig",
        "generationConfig",
    }


def test_the_key_travels_in_a_header_and_the_url_names_the_model():
    client, _, requests = make_client(lambda r: httpx.Response(200, json=text_body("ok")))
    client.chat([user()], [])
    request = requests[0]
    assert str(request.url) == (
        "https://generativelanguage.example/v1beta/models/gemini-test:generateContent"
    )
    assert request.headers["x-goog-api-key"] == SECRET
    assert SECRET not in str(request.url) and "authorization" not in request.headers


def test_the_models_prefix_returned_by_google_is_accepted():
    client, _, requests = make_client(
        lambda r: httpx.Response(200, json=text_body("ok")), model="models/gemini-test"
    )
    client.chat([user()], [])
    assert requests[0].url.path.endswith("/models/gemini-test:generateContent")


@pytest.mark.parametrize("model", ["", "a/b", "x?y=1", "..", "m:generateContent", "a b"])
def test_an_unsafe_model_id_is_rejected_before_any_request(model):
    with pytest.raises(LLMError, match="invalid model id"):
        GeminiClient(settings(model=model))


def test_a_tool_call_response_is_parsed_with_usage_and_unique_ids():
    response = load("tool_calls_response.json")
    client, _, _ = make_client(lambda r: httpx.Response(200, json=response))
    result = client.chat([user()], [RUN_SQL])
    assert [c.name for c in result.tool_calls] == ["run_sql", "list_tables"]
    assert result.tool_calls[0].arguments == {"sql": "SELECT 1"}
    assert result.tool_calls[1].arguments == {}
    assert len({c.id for c in result.tool_calls}) == 2
    assert result.finish_reason == "tool_calls" and result.content is None
    assert result.usage.prompt_tokens == 11
    assert result.usage.completion_tokens == 12


def test_thinking_tokens_count_as_completion_tokens():
    body = text_body(
        "ok", usage={"promptTokenCount": 3, "candidatesTokenCount": 2, "thoughtsTokenCount": 40}
    )
    client, _, _ = make_client(lambda r: httpx.Response(200, json=body))
    assert client.chat([user()], []).usage.completion_tokens == 42


def test_missing_usage_is_reported_as_zero():
    body = text_body("ok")
    del body["usageMetadata"]
    client, _, _ = make_client(lambda r: httpx.Response(200, json=body))
    assert client.chat([user()], []).usage.total == 0


def test_text_is_returned_and_thought_parts_are_ignored():
    body = {
        "candidates": [
            {
                "content": {
                    "role": "model",
                    "parts": [{"text": "hidden reasoning", "thought": True}, {"text": "42"}],
                },
                "finishReason": "STOP",
            }
        ]
    }
    client, _, _ = make_client(lambda r: httpx.Response(200, json=body))
    result = client.chat([user()], [])
    assert result.content == "42" and result.finish_reason == "stop" and not result.tool_calls


def test_the_thought_signature_is_echoed_back_on_the_next_request():
    response = load("tool_calls_response.json")
    client, _, requests = make_client(lambda r: httpx.Response(200, json=response))
    first = client.chat([user()], [RUN_SQL])
    follow_up = [
        user(),
        assistant_calls(first.tool_calls[:1]),
        {"role": "tool", "tool_call_id": first.tool_calls[0].id, "content": "x"},
    ]
    client.chat(follow_up, [RUN_SQL])
    model_turn = json.loads(requests[-1].content)["contents"][1]
    assert model_turn["role"] == "model"
    assert model_turn["parts"][0]["thoughtSignature"] == "c2lnLUE="
    assert model_turn["parts"][0]["functionCall"]["id"] == "fc-1"


def test_an_unknown_call_id_gets_the_documented_dummy_signature_on_the_first_call_only():
    client, _, _ = make_client(lambda r: httpx.Response(200, json=text_body("ok")))
    messages = [
        user(),
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {"id": "a", "type": "function", "function": {"name": "f", "arguments": "{}"}},
                {"id": "b", "type": "function", "function": {"name": "g", "arguments": '{"x": 1}'}},
            ],
        },
        {"role": "tool", "tool_call_id": "a", "content": "one"},
        {"role": "tool", "tool_call_id": "b", "content": "two"},
    ]
    parts = client.build_payload(messages, [])["contents"][1]["parts"]
    assert parts[0]["thoughtSignature"] == SKIP_SIGNATURE
    assert "thoughtSignature" not in parts[1]
    assert parts[1]["functionCall"] == {"name": "g", "args": {"x": 1}}


def test_tool_results_are_grouped_in_one_user_turn_in_call_order():
    client, _, _ = make_client(lambda r: httpx.Response(200, json=text_body("ok")))
    messages = [
        user(),
        {
            "role": "assistant",
            "content": "thinking out loud",
            "tool_calls": [
                {"id": "a", "type": "function", "function": {"name": "f", "arguments": "{}"}},
                {"id": "b", "type": "function", "function": {"name": "g", "arguments": "{}"}},
            ],
        },
        {"role": "tool", "tool_call_id": "a", "content": "one"},
        {"role": "tool", "tool_call_id": "b", "content": "two"},
    ]
    contents = client.build_payload(messages, [])["contents"]
    assert [c["role"] for c in contents] == ["user", "model", "user"]
    assert contents[1]["parts"][0] == {"text": "thinking out loud"}
    responses = [p["functionResponse"] for p in contents[2]["parts"]]
    assert [(r["name"], r["response"]) for r in responses] == [
        ("f", {"result": "one"}),
        ("g", {"result": "two"}),
    ]


def test_empty_messages_are_skipped_and_consecutive_turns_merge():
    client, _, _ = make_client(lambda r: httpx.Response(200, json=text_body("ok")))
    messages = [
        {"role": "system", "content": "rules"},
        {"role": "system", "content": "more rules"},
        user("first"),
        {"role": "assistant", "content": ""},
        user("nudge"),
        user("   "),
    ]
    payload = client.build_payload(messages, [])
    assert payload["systemInstruction"] == {"parts": [{"text": "rules\n\nmore rules"}]}
    assert payload["contents"] == [
        {"role": "user", "parts": [{"text": "first"}, {"text": "nudge"}]}
    ]


def test_a_tool_result_for_an_unknown_call_still_has_a_function_name():
    client, _, _ = make_client(lambda r: httpx.Response(200, json=text_body("ok")))
    messages = [user(), {"role": "tool", "tool_call_id": "ghost", "content": "r"}]
    part = client.build_payload(messages, [])["contents"][0]["parts"][1]["functionResponse"]
    assert part["name"] == "tool_result" and "id" not in part


def test_generation_settings_are_sent_only_when_configured():
    plain, _, _ = make_client(lambda r: httpx.Response(200, json=text_body("ok")))
    assert plain.build_payload([user()], [])["generationConfig"] == {"maxOutputTokens": 4096}
    warm, _, _ = make_client(lambda r: httpx.Response(200, json=text_body("ok")), temperature=0.0)
    assert warm.build_payload([user()], [])["generationConfig"]["temperature"] == 0.0


@pytest.mark.parametrize(
    ("thinking", "expected"),
    [
        ("minimal", {"thinkingLevel": "MINIMAL"}),
        ("high", {"thinkingLevel": "HIGH"}),
        ("0", {"thinkingBudget": 0}),
        ("-1", {"thinkingBudget": -1}),
        ("1024", {"thinkingBudget": 1024}),
    ],
)
def test_the_thinking_setting_maps_to_level_or_budget(thinking, expected):
    client, _, _ = make_client(
        lambda r: httpx.Response(200, json=text_body("ok")), thinking=thinking
    )
    assert client.build_payload([user()], [])["generationConfig"]["thinkingConfig"] == expected


def test_the_real_tool_specs_convert_to_the_gemini_schema_subset():
    declared = convert_tools(ToolRegistry().specs())[0]["functionDeclarations"]
    assert {d["name"] for d in declared} == {
        "list_tables",
        "describe_table",
        "sample_rows",
        "run_sql",
        "final_answer",
    }

    def check(schema: dict) -> None:
        assert set(schema) <= ALLOWED_KEYS, set(schema) - ALLOWED_KEYS
        assert schema["type"] in SCHEMA_TYPES
        for sub in schema.get("properties", {}).values():
            check(sub)
        if "items" in schema:
            check(schema["items"])

    for declaration in declared:
        assert declaration["description"]
        if "parameters" in declaration:
            check(declaration["parameters"])
    final = next(d for d in declared if d["name"] == "final_answer")["parameters"]
    assert set(final["required"]) <= set(final["properties"])


def test_nullable_unions_refs_enums_and_arrays_are_converted():
    schema = {
        "$defs": {"Mode": {"type": "string", "enum": ["a", "b"], "title": "Mode"}},
        "type": "object",
        "title": "Args",
        "properties": {
            "maybe": {
                "anyOf": [{"type": "integer", "minimum": 1}, {"type": "null"}],
                "default": None,
            },
            "mode": {"$ref": "#/$defs/Mode"},
            "tags": {"type": "array", "items": {"type": "string"}},
            "level": {"type": ["number", "null"]},
            "code": {"enum": [1, 2]},
            "bare": {"type": "array"},
            "loose": {},
        },
        "required": ["mode", "ghost"],
        "additionalProperties": False,
    }
    converted = convert_schema(schema)
    props = converted["properties"]
    assert converted["type"] == "OBJECT" and converted["required"] == ["mode"]
    assert props["maybe"] == {"type": "INTEGER", "minimum": 1, "nullable": True}
    assert props["mode"] == {"type": "STRING", "enum": ["a", "b"]}
    assert props["tags"] == {"type": "ARRAY", "items": {"type": "STRING"}}
    assert props["level"] == {"type": "NUMBER", "nullable": True}
    assert props["code"] == {"type": "STRING", "enum": ["1", "2"]}
    assert props["bare"]["items"] == {"type": "STRING"}
    assert props["loose"] == {"type": "STRING"}
    assert "title" not in json.dumps(converted) and "additionalProperties" not in json.dumps(
        converted
    )


def test_a_cyclic_reference_terminates():
    schema = {"$defs": {"A": {"$ref": "#/$defs/A"}}, "$ref": "#/$defs/A"}
    assert convert_schema(schema) == {"type": "STRING"}


def test_a_function_without_parameters_has_no_parameter_block():
    declared = convert_tools([LIST_TABLES])[0]["functionDeclarations"][0]
    assert declared == {"name": "list_tables", "description": "List"}
    assert convert_tools([]) == []


def test_a_rate_limit_waits_for_the_delay_google_asks_for():
    replies = iter(
        [httpx.Response(429, json=minute_quota("2s")), httpx.Response(200, json=text_body("ok"))]
    )
    client, sleeps, requests = make_client(lambda r: next(replies))
    assert client.chat([user()], []).content == "ok"
    assert sleeps == [2.0] and len(requests) == 2


def test_the_retry_after_header_is_honoured():
    replies = iter(
        [
            httpx.Response(
                503, headers={"retry-after": "7"}, json=error_body(503, "busy", "UNAVAILABLE")
            ),
            httpx.Response(200, json=text_body("ok")),
        ]
    )
    client, sleeps, _ = make_client(lambda r: next(replies))
    client.chat([user()], [])
    assert sleeps == [7.0]


def test_the_wait_is_capped():
    replies = iter(
        [httpx.Response(429, json=minute_quota("900s")), httpx.Response(200, json=text_body("ok"))]
    )
    client, sleeps, _ = make_client(lambda r: next(replies))
    client.chat([user()], [])
    assert sleeps == [30.0]


def test_an_exhausted_daily_quota_fails_fast_without_retrying():
    client, sleeps, requests = make_client(lambda r: httpx.Response(429, json=daily_quota()))
    with pytest.raises(LLMQuotaError, match="daily quota") as raised:
        client.chat([user()], [])
    assert raised.value.status == 429 and isinstance(raised.value, LLMError)
    assert sleeps == [] and len(requests) == 1


def test_a_list_shaped_error_body_is_understood():
    client, sleeps, _ = make_client(lambda r: httpx.Response(429, json=[daily_quota()]))
    with pytest.raises(LLMQuotaError):
        client.chat([user()], [])
    assert sleeps == []


def test_server_errors_are_retried_with_backoff_then_reported():
    client, sleeps, requests = make_client(
        lambda r: httpx.Response(503, json=error_body(503, "overloaded", "UNAVAILABLE"))
    )
    with pytest.raises(LLMError, match="retries exhausted") as raised:
        client.chat([user()], [])
    assert raised.value.status == 503
    assert sleeps == [1.0, 2.0, 4.0] and len(requests) == 4


def test_network_failures_are_retried_and_reported_without_a_status():
    def boom(request):
        raise httpx.ConnectError("refused")

    client, sleeps, requests = make_client(boom)
    with pytest.raises(LLMError, match="retries exhausted") as raised:
        client.chat([user()], [])
    assert raised.value.status is None and len(requests) == 4 and len(sleeps) == 3


def test_a_rejected_key_is_reported_as_unauthorised_and_never_echoed():
    body = error_body(
        400,
        f"API key not valid. Please pass a valid API key. ({SECRET})",
        "INVALID_ARGUMENT",
        [{"@type": "type.googleapis.com/google.rpc.ErrorInfo", "reason": "API_KEY_INVALID"}],
    )
    client, sleeps, requests = make_client(lambda r: httpx.Response(400, json=body))
    with pytest.raises(LLMError) as raised:
        client.chat([user()], [])
    assert raised.value.status == 401 and "GEMINI_API_KEY" in str(raised.value)
    assert SECRET not in str(raised.value) and sleeps == [] and len(requests) == 1


def test_an_unknown_model_points_at_the_setting():
    body = error_body(404, "models/nope is not found", "NOT_FOUND")
    client, _, _ = make_client(lambda r: httpx.Response(404, json=body))
    with pytest.raises(LLMError, match="LLM_MODEL") as raised:
        client.chat([user()], [])
    assert raised.value.status == 404


def test_other_client_errors_keep_their_status_and_scrub_the_key():
    body = error_body(400, f"bad request {SECRET}", "INVALID_ARGUMENT")
    client, sleeps, _ = make_client(lambda r: httpx.Response(400, json=body))
    with pytest.raises(LLMError) as raised:
        client.chat([user()], [])
    assert (
        raised.value.status == 400
        and SECRET not in str(raised.value)
        and "***" in str(raised.value)
    )
    assert sleeps == []


def test_a_signature_error_is_labelled_and_request_scoped():
    body = error_body(
        400, "Function call `f` is missing a `thought_signature`.", "INVALID_ARGUMENT"
    )
    client, _, _ = make_client(lambda r: httpx.Response(400, json=body))
    with pytest.raises(LLMError, match="thought signature") as raised:
        client.chat([user()], [])
    assert raised.value.status == 400


def test_a_non_json_error_page_is_reported():
    client, _, _ = make_client(lambda r: httpx.Response(403, text="<html>forbidden</html>"))
    with pytest.raises(LLMError) as raised:
        client.chat([user()], [])
    assert raised.value.status == 403 and "forbidden" in str(raised.value)


@pytest.mark.parametrize(
    "finish",
    [
        "MALFORMED_FUNCTION_CALL",
        "UNEXPECTED_TOOL_CALL",
        "TOO_MANY_TOOL_CALLS",
        "MISSING_THOUGHT_SIGNATURE",
        "MALFORMED_RESPONSE",
    ],
)
def test_unusable_tool_calls_become_format_errors_the_loop_can_nudge(finish):
    client, _, _ = make_client(lambda r: httpx.Response(200, json=empty_body(finish)))
    with pytest.raises(LLMToolFormatError, match=finish):
        client.chat([user()], [RUN_SQL])


def test_running_out_of_output_tokens_explains_the_fix():
    client, _, _ = make_client(lambda r: httpx.Response(200, json=empty_body("MAX_TOKENS")))
    with pytest.raises(LLMToolFormatError, match="LLM_MAX_TOKENS"):
        client.chat([user()], [])


@pytest.mark.parametrize("finish", ["SAFETY", "RECITATION", "PROHIBITED_CONTENT", "SPII"])
def test_blocked_responses_are_request_scoped(finish):
    client, _, _ = make_client(lambda r: httpx.Response(200, json=empty_body(finish)))
    with pytest.raises(LLMError, match="blocked") as raised:
        client.chat([user()], [])
    assert raised.value.status == 400


def test_a_blocked_prompt_is_request_scoped():
    body = {"promptFeedback": {"blockReason": "SAFETY"}}
    client, _, _ = make_client(lambda r: httpx.Response(200, json=body))
    with pytest.raises(LLMError, match="prompt blocked") as raised:
        client.chat([user()], [])
    assert raised.value.status == 400


def test_an_empty_answer_without_a_reason_counts_as_a_provider_failure():
    client, _, _ = make_client(lambda r: httpx.Response(200, json=empty_body("OTHER")))
    with pytest.raises(LLMError, match="no content") as raised:
        client.chat([user()], [])
    assert raised.value.status is None


@pytest.mark.parametrize("body", [{}, {"candidates": []}, []])
def test_unexpected_response_shapes_are_errors(body):
    client, _, _ = make_client(lambda r: httpx.Response(200, json=body))
    with pytest.raises(LLMError, match="unexpected response"):
        client.chat([user()], [])


def test_a_non_json_success_body_is_an_error():
    client, _, _ = make_client(lambda r: httpx.Response(200, text="not json"))
    with pytest.raises(LLMError, match="unexpected response"):
        client.chat([user()], [])


def test_function_arguments_that_are_not_an_object_are_flagged_for_the_loop():
    body = {
        "candidates": [
            {
                "content": {
                    "role": "model",
                    "parts": [{"functionCall": {"name": "f", "args": [1, 2]}}],
                },
                "finishReason": "STOP",
            }
        ]
    }
    client, _, _ = make_client(lambda r: httpx.Response(200, json=body))
    call = client.chat([user()], []).tool_calls[0]
    assert call.arguments is None and call.parse_error


def test_missing_function_arguments_become_an_empty_object():
    body = {
        "candidates": [
            {
                "content": {"parts": [{"functionCall": {"name": "list_tables"}}]},
                "finishReason": "STOP",
            }
        ]
    }
    client, _, _ = make_client(lambda r: httpx.Response(200, json=body))
    call = client.chat([user()], []).tool_calls[0]
    assert call.arguments == {} and call.raw_arguments == "{}"


def test_the_part_store_is_bounded_and_returns_independent_copies():
    store = PartStore(capacity=2)
    store.put("a", {"functionCall": {"name": "a"}})
    store.put("b", {"functionCall": {"name": "b"}})
    store.get("a")
    store.put("c", {"functionCall": {"name": "c"}})
    assert store.get("b") is None and len(store) == 2
    copy = store.get("a")
    copy["functionCall"]["name"] = "mutated"
    assert store.get("a")["functionCall"]["name"] == "a"


def test_the_provider_factory_picks_the_native_client_for_gemini():
    assert isinstance(cli._make_llm(settings()), GeminiClient)
    groq = settings(provider="groq", base_url="https://api.groq.com/openai/v1", temperature=0.0)
    assert isinstance(cli._make_llm(groq), OpenAICompatClient)
    http = httpx.Client()
    assert isinstance(cli._make_llm(groq, http), OpenAICompatClient)


def test_the_gemini_preset_reads_the_ai_studio_key_names():
    env = {"LLM_PROVIDER": "gemini", "LLM_MODEL": "m", "GEMINI_API_KEY": "primary"}
    loaded = LLMSettings.from_env(environ=env)
    assert loaded.provider == "gemini" and loaded.api_key == "primary"
    assert loaded.base_url == "https://generativelanguage.googleapis.com/v1beta"
    assert loaded.temperature is None and loaded.max_tokens == 4096 and loaded.thinking is None
    alias = LLMSettings.from_env(
        environ={"LLM_PROVIDER": "gemini", "LLM_MODEL": "m", "GOOGLE_API_KEY": "alias"}
    )
    assert alias.api_key == "alias"
    both = LLMSettings.from_env(environ={**env, "GOOGLE_API_KEY": "alias"})
    assert both.api_key == "primary"


def test_the_provider_is_detected_from_the_key_that_is_set():
    assert (
        LLMSettings.from_env(environ={"LLM_MODEL": "m", "GEMINI_API_KEY": "k"}).provider == "gemini"
    )
    assert (
        LLMSettings.from_env(environ={"LLM_MODEL": "m", "GOOGLE_API_KEY": "k"}).provider == "gemini"
    )
    both = {"LLM_MODEL": "m", "GEMINI_API_KEY": "k", "GROQ_API_KEY": "g"}
    assert LLMSettings.from_env(environ=both).provider == "groq"
    assert LLMSettings.from_env(environ={"LLM_MODEL": "m", "GROQ_API_KEY": "g"}).provider == "groq"


def test_a_missing_key_without_a_provider_mentions_ai_studio():
    with pytest.raises(ConfigError, match="LLM_PROVIDER=gemini"):
        LLMSettings.from_env(environ={"LLM_MODEL": "m"})
    with pytest.raises(ConfigError, match="GEMINI_API_KEY") as raised:
        LLMSettings.from_env(environ={"LLM_PROVIDER": "gemini", "LLM_MODEL": "m"})
    assert "LLM_PROVIDER=gemini" not in str(raised.value)


def test_the_missing_model_message_points_at_the_right_documentation():
    with pytest.raises(ConfigError, match="ai.google.dev/gemini-api/docs/models"):
        LLMSettings.from_env(environ={"LLM_PROVIDER": "gemini", "GEMINI_API_KEY": "k"})


def test_temperature_for_gemini_is_sent_only_when_asked_for():
    env = {"LLM_PROVIDER": "gemini", "LLM_MODEL": "m", "GEMINI_API_KEY": "k"}
    assert LLMSettings.from_env(environ={**env, "LLM_TEMPERATURE": "0.3"}).temperature == 0.3
    assert LLMSettings.from_env(environ={**env, "LLM_TEMPERATURE": ""}).temperature is None
    groq = {"LLM_PROVIDER": "groq", "LLM_MODEL": "m", "GROQ_API_KEY": "k"}
    assert LLMSettings.from_env(environ=groq).temperature == 0.0


@pytest.mark.parametrize("value", ["minimal", "LOW", "xhigh", "0", "-1", "2048"])
def test_valid_thinking_values_are_accepted(value):
    env = {"LLM_PROVIDER": "gemini", "LLM_MODEL": "m", "GEMINI_API_KEY": "k", "LLM_THINKING": value}
    assert LLMSettings.from_env(environ=env).thinking == value.lower()


@pytest.mark.parametrize("value", ["extreme", "-5", "1.5"])
def test_invalid_thinking_values_are_rejected(value):
    env = {"LLM_PROVIDER": "gemini", "LLM_MODEL": "m", "GEMINI_API_KEY": "k", "LLM_THINKING": value}
    with pytest.raises(ConfigError, match="LLM_THINKING"):
        LLMSettings.from_env(environ=env)


def test_thinking_is_rejected_for_other_providers():
    env = {"LLM_PROVIDER": "groq", "LLM_MODEL": "m", "GROQ_API_KEY": "k", "LLM_THINKING": "low"}
    with pytest.raises(ConfigError, match="only supported with LLM_PROVIDER=gemini"):
        LLMSettings.from_env(environ=env)

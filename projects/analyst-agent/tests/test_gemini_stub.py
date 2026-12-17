from __future__ import annotations

import base64

import httpx
import pytest
from conftest import QUESTIONS
from fastapi.testclient import TestClient

from analystagent.agent.loop import AnalystAgent
from analystagent.api import create_app
from analystagent.config import LLMSettings
from analystagent.eval.dataset import load_items
from analystagent.llm import GeminiClient, LLMError, LLMQuotaError
from analystagent.llm.gemini import PartStore
from analystagent.ops.stub_gemini import INVALID_KEY
from analystagent.ops.stub_llm import StubLLMServer
from analystagent.store import RunStore

KEY = "stub-key-0001"
ANSWERABLE = [
    item
    for item in load_items(QUESTIONS, ["en", "ar"])
    if item.golden_sql and item.expect != "decline"
]


@pytest.fixture
def stub(items):
    server = StubLLMServer(items, port=0).start()
    yield server
    server.stop()


def settings(stub, **overrides) -> LLMSettings:
    base = {
        "provider": "gemini",
        "model": "stub-gemini",
        "base_url": stub.gemini_url,
        "api_key": KEY,
        "temperature": None,
        "max_tokens": 4096,
        "max_retries": 2,
        "timeout_s": 15,
    }
    base.update(overrides)
    return LLMSettings(**base)


def client_for(stub, parts=None, sleeps=None, **overrides) -> GeminiClient:
    return GeminiClient(
        settings(stub, **overrides),
        http_client=httpx.Client(timeout=15),
        sleep=(sleeps.append if sleeps is not None else (lambda _: None)),
        parts=parts if parts is not None else PartStore(),
    )


def configure(stub, **changes) -> None:
    httpx.post(stub.gemini_url.removesuffix("/v1beta") + "/__stub/config", json=changes, timeout=10)


def post(stub, body: dict, key: str = KEY, model: str = "stub-gemini") -> httpx.Response:
    return httpx.post(
        f"{stub.gemini_url}/models/{model}:generateContent",
        json=body,
        headers={"x-goog-api-key": key},
        timeout=10,
    )


class NoSignatureStore(PartStore):
    def get(self, key):
        part = super().get(key)
        if part is not None:
            part.pop("thoughtSignature", None)
        return part


def test_the_agent_answers_a_benchmark_question_through_the_native_client(chinook, stub):
    item = ANSWERABLE[0]
    agent = AnalystAgent(client_for(stub), chinook)
    outcome = agent.ask(item.question)
    assert outcome.status == "answered" and outcome.grounded is True


def test_every_answerable_benchmark_question_works_through_the_gemini_path(chinook, stub):
    client = client_for(stub)
    failures = []
    for item in ANSWERABLE:
        outcome = AnalystAgent(client, chinook).ask(item.question)
        if outcome.status != "answered" or outcome.grounded is not True:
            failures.append((item.question, outcome.status))
    assert not failures and len(ANSWERABLE) >= 40


def test_the_step_after_a_tool_call_carries_the_signature_the_server_issued(chinook, stub):
    client = client_for(stub)
    AnalystAgent(client, chinook).ask(ANSWERABLE[0].question)
    assert len(stub.state.issued) >= 2


def test_a_dropped_signature_is_rejected_by_the_server_and_surfaced(chinook, stub):
    client = client_for(stub, parts=NoSignatureStore())
    outcome = AnalystAgent(client, chinook).ask(ANSWERABLE[0].question)
    assert outcome.status != "answered"


def test_the_documented_dummy_signature_is_accepted_when_the_cache_misses(chinook, stub):
    client = client_for(stub, parts=PartStore(capacity=0))
    outcome = AnalystAgent(client, chinook).ask(ANSWERABLE[0].question)
    assert outcome.status == "answered"


def test_a_model_that_needs_no_signature_also_works(chinook, stub):
    configure(stub, require_signature=False)
    outcome = AnalystAgent(client_for(stub, parts=NoSignatureStore()), chinook).ask(
        ANSWERABLE[0].question
    )
    assert outcome.status == "answered"


def test_a_rejected_key_surfaces_as_unauthorised(stub):
    client = client_for(stub, api_key=INVALID_KEY)
    with pytest.raises(LLMError) as raised:
        client.chat([{"role": "user", "content": "hi"}], [])
    assert raised.value.status == 401


def test_a_specific_expected_key_is_enforced(stub):
    configure(stub, valid_key="the-right-key")
    with pytest.raises(LLMError) as raised:
        client_for(stub).chat([{"role": "user", "content": "hi"}], [])
    assert raised.value.status == 401


def test_the_daily_free_tier_quota_fails_fast(stub):
    configure(stub, quota_mode="daily")
    sleeps: list[float] = []
    with pytest.raises(LLMQuotaError):
        client_for(stub, sleeps=sleeps).chat([{"role": "user", "content": "hi"}], [])
    assert sleeps == [] and stub.state.requests == 1


def test_a_per_minute_quota_is_retried_then_reported(stub):
    configure(stub, quota_mode="rpm")
    sleeps: list[float] = []
    with pytest.raises(LLMError, match="retries exhausted") as raised:
        client_for(stub, sleeps=sleeps).chat([{"role": "user", "content": "hi"}], [])
    assert raised.value.status == 429 and sleeps == [1.0, 1.0]


def test_the_service_serves_a_gemini_backed_question_and_counts_thinking_tokens(chinook, stub):
    store = RunStore()
    shared = httpx.Client(timeout=15)
    app = create_app(
        chinook,
        lambda: GeminiClient(settings(stub), http_client=shared, parts=PartStore()),
        store,
        run_meta={"provider": "gemini", "model": "stub-gemini"},
    )
    response = TestClient(app).post("/v1/ask", json={"question": ANSWERABLE[0].question})
    body = response.json()
    assert response.status_code == 200 and body["status"] == "answered" and body["grounded"]
    assert body["model"] == "stub-gemini"
    assert body["completion_tokens"] >= 24 * 2


def test_the_model_metadata_endpoint_describes_the_model(stub):
    response = httpx.get(
        f"{stub.gemini_url}/models/stub-gemini", headers={"x-goog-api-key": KEY}, timeout=10
    )
    body = response.json()
    assert response.status_code == 200 and "generateContent" in body["supportedGenerationMethods"]


def minimal_body(**changes) -> dict:
    body = {"contents": [{"role": "user", "parts": [{"text": "Reply with the single word OK"}]}]}
    body.update(changes)
    return body


def test_the_test_double_rejects_lowercase_schema_types(stub):
    declaration = {"name": "f", "parameters": {"type": "object", "properties": {}}}
    response = post(stub, minimal_body(tools=[{"functionDeclarations": [declaration]}]))
    assert response.status_code == 400 and "type" in response.json()["error"]["message"]


def test_the_test_double_rejects_unknown_request_fields(stub):
    assert post(stub, minimal_body(temperatureX=1)).status_code == 400
    bad = minimal_body(generationConfig={"max_tokens": 5})
    assert post(stub, bad).status_code == 400
    thinking = minimal_body(generationConfig={"thinkingConfig": {"effort": "low"}})
    assert post(stub, thinking).status_code == 400


def test_the_test_double_rejects_a_mismatched_number_of_function_responses(stub):
    signature = base64.b64encode(b"x").decode()
    stub.state.issued.add(signature)
    contents = [
        {"role": "user", "parts": [{"text": "q"}]},
        {
            "role": "model",
            "parts": [
                {"functionCall": {"name": "a", "args": {}}, "thoughtSignature": signature},
                {"functionCall": {"name": "b", "args": {}}},
            ],
        },
        {"role": "user", "parts": [{"functionResponse": {"name": "a", "response": {}}}]},
    ]
    response = post(stub, {"contents": contents})
    assert response.status_code == 400 and "number of function response parts" in response.text


def test_the_test_double_rejects_empty_function_response_names_and_bad_roles(stub):
    signature = base64.b64encode(b"y").decode()
    stub.state.issued.add(signature)
    contents = [
        {"role": "user", "parts": [{"text": "q"}]},
        {
            "role": "model",
            "parts": [{"functionCall": {"name": "a", "args": {}}, "thoughtSignature": signature}],
        },
        {"role": "user", "parts": [{"functionResponse": {"name": "", "response": {}}}]},
    ]
    assert "Name cannot be empty" in post(stub, {"contents": contents}).text
    assert (
        post(stub, {"contents": [{"role": "system", "parts": [{"text": "x"}]}]}).status_code == 400
    )
    assert post(stub, {"contents": []}).status_code == 400


def test_the_test_double_rejects_a_missing_or_corrupted_signature(stub):
    call = {"functionCall": {"name": "a", "args": {}}}
    base = [
        {"role": "user", "parts": [{"text": "q"}]},
        {"role": "model", "parts": [call]},
        {"role": "user", "parts": [{"functionResponse": {"name": "a", "response": {}}}]},
    ]
    assert "missing a `thought_signature`" in post(stub, {"contents": base}).text
    forged = [
        base[0],
        {"role": "model", "parts": [{**call, "thoughtSignature": "Zm9yZ2Vk"}]},
        base[2],
    ]
    assert "Corrupted thought signature" in post(stub, {"contents": forged}).text

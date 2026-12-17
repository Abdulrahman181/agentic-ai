from __future__ import annotations

import json
import re
from pathlib import Path

import httpx
import pytest
from conftest import QUESTIONS
from typer.testing import CliRunner

from analystagent import cli
from analystagent.config import LLMSettings
from analystagent.eval.dataset import load_items
from analystagent.llm import GeminiClient, LLMError, LLMResponse, ToolCall, Usage
from analystagent.llm.gemini import PartStore
from analystagent.ops.preflight import (
    INVALID_KEY,
    PROBE_NUMBER,
    PreflightCheck,
    _pick,
    preflight_ok,
    report_payload,
    run_preflight,
    write_report,
)
from analystagent.ops.pricing import ModelPrice, PricingTable
from analystagent.ops.stub_llm import StubLLMServer

ROOT = Path(__file__).resolve().parents[1]
KEY = "preflight-secret-key-9876"
ITEMS = load_items(QUESTIONS, ["en", "ar"])


@pytest.fixture
def stub(items):
    server = StubLLMServer(items, port=0).start()
    yield server
    server.stop()


def gemini_settings(stub, **overrides) -> LLMSettings:
    base = {
        "provider": "gemini",
        "model": "stub-gemini",
        "base_url": stub.gemini_url,
        "api_key": KEY,
        "temperature": None,
        "max_tokens": 4096,
        "max_retries": 0,
        "timeout_s": 15,
    }
    base.update(overrides)
    return LLMSettings(**base)


def gemini_factory(http):
    return lambda settings: GeminiClient(settings, http_client=http, parts=PartStore())


def by_name(checks: list[PreflightCheck]) -> dict[str, PreflightCheck]:
    return {check.name: check for check in checks}


def text(content: str | None, prompt: int = 5, completion: int = 3) -> LLMResponse:
    return LLMResponse(content=content, usage=Usage(prompt, completion), finish_reason="stop")


def tool_call() -> LLMResponse:
    call = ToolCall("c1", "get_number", {}, "{}")
    return LLMResponse(
        content=None, tool_calls=(call,), usage=Usage(5, 3), finish_reason="tool_calls"
    )


class Scripted:
    def __init__(self, replies, key_error: LLMError | None = None) -> None:
        self.replies = list(replies)
        self.key_error = key_error
        self.seen: list[LLMSettings] = []

    def factory(self, settings: LLMSettings):
        self.seen.append(settings)
        outer = self

        class Client:
            def chat(self, messages, tools):
                if settings.api_key == INVALID_KEY:
                    if outer.key_error is not None:
                        raise outer.key_error
                    return text("accepted")
                reply = outer.replies.pop(0)
                if isinstance(reply, Exception):
                    raise reply
                return reply

        return Client()


def openai_settings(**overrides) -> LLMSettings:
    base = {
        "provider": "openai",
        "model": "m",
        "base_url": "https://x.example/v1",
        "api_key": KEY,
        "max_retries": 0,
    }
    base.update(overrides)
    return LLMSettings(**base)


def test_every_check_passes_against_the_gemini_test_double(chinook, stub):
    http = httpx.Client(timeout=15)
    checks = run_preflight(
        gemini_settings(stub),
        gemini_factory(http),
        http=http,
        database=chinook,
        items=ITEMS,
        agent_questions=3,
    )
    assert preflight_ok(checks), [(c.name, c.detail) for c in checks if c.failed]
    names = [c.name for c in checks]
    assert names[:6] == [
        "configuration",
        "model metadata",
        "plain completion",
        "usage reported",
        "tool call round trip",
        "bad key classified",
    ]
    assert len(names) == 9 and all(c.status == "pass" for c in checks)


def test_the_report_contains_no_secrets_and_names_the_run(chinook, stub, tmp_path):
    http = httpx.Client(timeout=15)
    settings = gemini_settings(stub)
    checks = run_preflight(settings, gemini_factory(http), http=http, agent_questions=0)
    payload = report_payload(checks, settings)
    path = write_report(payload, tmp_path / "reports")
    body = path.read_text(encoding="utf-8")
    assert KEY not in body and re.fullmatch(r"preflight-\d{14}\.json", path.name)
    parsed = json.loads(body)
    assert parsed["provider"] == "gemini" and parsed["model"] == "stub-gemini"
    assert parsed["passed"] is True and parsed["analystagent_version"]
    assert any(c["status"] == "skip" and c["name"] == "agent runs" for c in parsed["checks"])


def test_an_unknown_model_fails_the_metadata_check(stub):
    http = httpx.Client(timeout=15)
    handler = httpx.MockTransport(lambda request: httpx.Response(404, json={"error": {}}))
    settings = gemini_settings(stub)
    checks = run_preflight(
        settings,
        gemini_factory(http),
        http=httpx.Client(transport=handler),
        agent_questions=0,
    )
    result = by_name(checks)["model metadata"]
    assert result.failed and "LLM_MODEL" in result.detail


def test_a_model_without_generate_content_fails_the_metadata_check(stub):
    def handler(request):
        return httpx.Response(200, json={"supportedGenerationMethods": ["embedContent"]})

    http = httpx.Client(transport=httpx.MockTransport(handler))
    checks = run_preflight(
        gemini_settings(stub), gemini_factory(httpx.Client()), http=http, agent_questions=0
    )
    assert by_name(checks)["model metadata"].failed


def test_other_metadata_statuses_are_reported(stub):
    http = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(403)))
    checks = run_preflight(
        gemini_settings(stub), gemini_factory(httpx.Client()), http=http, agent_questions=0
    )
    assert "HTTP 403" in by_name(checks)["model metadata"].detail


def test_a_provider_exception_is_a_failed_check_not_a_crash():
    scripted = Scripted([LLMError("boom", status=500), tool_call(), text(f"{PROBE_NUMBER}")])
    checks = run_preflight(openai_settings(), scripted.factory, agent_questions=0)
    plain = by_name(checks)["plain completion"]
    assert plain.failed and "LLMError" in plain.detail and "boom" in plain.detail


def test_unexpected_exceptions_are_contained():
    scripted = Scripted([RuntimeError("weird"), tool_call(), text(f"{PROBE_NUMBER}")])
    checks = run_preflight(openai_settings(), scripted.factory, agent_questions=0)
    assert "RuntimeError: weird" in by_name(checks)["plain completion"].detail


def test_an_empty_completion_fails_the_plain_check():
    scripted = Scripted([text(None), text("x")])
    checks = by_name(run_preflight(openai_settings(), scripted.factory, agent_questions=0))
    assert checks["plain completion"].failed and "no text" in checks["plain completion"].detail


def test_missing_token_usage_fails_the_usage_check():
    scripted = Scripted([text("OK", prompt=0, completion=0), text("x")])
    checks = by_name(run_preflight(openai_settings(), scripted.factory, agent_questions=0))
    assert checks["usage reported"].failed and "cost tracking" in checks["usage reported"].detail


def test_a_model_that_never_calls_the_tool_fails_the_round_trip():
    scripted = Scripted([text("OK"), text("I do not need tools")])
    checks = by_name(run_preflight(openai_settings(), scripted.factory, agent_questions=0))
    assert checks["tool call round trip"].failed
    assert "did not call the tool" in checks["tool call round trip"].detail


def test_a_reply_without_the_tool_result_fails_the_round_trip():
    scripted = Scripted([text("OK"), tool_call(), text("I could not read it")])
    checks = by_name(run_preflight(openai_settings(), scripted.factory, agent_questions=0))
    assert "did not contain" in checks["tool call round trip"].detail


def test_a_model_that_loops_on_the_tool_fails_the_round_trip():
    scripted = Scripted([text("OK"), tool_call(), tool_call(), tool_call()])
    checks = by_name(run_preflight(openai_settings(), scripted.factory, agent_questions=0))
    assert "no final reply" in checks["tool call round trip"].detail


def test_the_result_may_be_formatted_with_separators():
    scripted = Scripted([text("OK"), tool_call(), text("The number is 4,217.")])
    checks = by_name(run_preflight(openai_settings(), scripted.factory, agent_questions=0))
    assert checks["tool call round trip"].status == "pass"


def test_an_unknown_tool_name_fails_the_round_trip():
    wrong = LLMResponse(None, (ToolCall("c", "other", {}, "{}"),), Usage(1, 1), "tool_calls")
    scripted = Scripted([text("OK"), wrong])
    checks = by_name(run_preflight(openai_settings(), scripted.factory, agent_questions=0))
    assert "unknown tool 'other'" in checks["tool call round trip"].detail


def test_an_accepted_made_up_key_is_a_failure():
    scripted = Scripted([text("OK"), tool_call(), text(f"{PROBE_NUMBER}")])
    checks = by_name(run_preflight(openai_settings(), scripted.factory, agent_questions=0))
    assert checks["bad key classified"].failed
    assert scripted.seen[-1].api_key == INVALID_KEY and scripted.seen[-1].max_retries == 0


def test_an_unexpected_status_for_a_made_up_key_is_a_failure():
    scripted = Scripted([text("OK")], key_error=LLMError("server error", status=500))
    checks = by_name(run_preflight(openai_settings(), scripted.factory, agent_questions=0))
    assert checks["bad key classified"].failed and "500" in checks["bad key classified"].detail


def test_a_keyless_provider_skips_the_key_check():
    scripted = Scripted([text("OK"), tool_call(), text(f"{PROBE_NUMBER}")])
    checks = by_name(
        run_preflight(
            openai_settings(api_key=None, provider="ollama"), scripted.factory, agent_questions=0
        )
    )
    assert checks["bad key classified"].status == "skip"
    assert checks["model metadata"].status == "skip"


def test_a_failed_agent_run_fails_preflight(chinook, stub):
    stub_http = httpx.Client(timeout=15)
    httpx.post(
        stub.gemini_url.removesuffix("/v1beta") + "/__stub/config",
        json={"error_rate": 0},
        timeout=5,
    )
    items = [i for i in ITEMS if i.language == "en"]
    broken = [
        type(items[0])(
            id="x",
            intent_id="x",
            language="en",
            question="A question the stub does not know about",
            category="c",
            difficulty="easy",
            expect="answer",
            golden_sql="SELECT 1",
            ordered=False,
        )
    ]
    checks = run_preflight(
        gemini_settings(stub),
        gemini_factory(stub_http),
        http=stub_http,
        database=chinook,
        items=broken,
        agent_questions=1,
    )
    agent = [c for c in checks if c.name.startswith("agent")]
    assert len(agent) == 1 and agent[0].failed and not preflight_ok(checks)


def test_agent_runs_report_cost_when_a_price_is_known(chinook, stub):
    http = httpx.Client(timeout=15)
    pricing = PricingTable({"stub-gemini": ModelPrice(1.0, 2.0)})
    checks = run_preflight(
        gemini_settings(stub),
        gemini_factory(http),
        http=http,
        database=chinook,
        items=ITEMS,
        agent_questions=1,
        pricing=pricing,
    )
    agent = next(c for c in checks if c.name.startswith("agent"))
    assert "cost $" in agent.detail
    unpriced = run_preflight(
        gemini_settings(stub),
        gemini_factory(http),
        http=http,
        database=chinook,
        items=ITEMS,
        agent_questions=1,
        pricing=PricingTable({"other-model": ModelPrice(1.0, 2.0)}),
    )
    assert "model unpriced" in next(c for c in unpriced if c.name.startswith("agent")).detail


def test_the_sample_covers_both_languages_and_a_decline():
    chosen = _pick(ITEMS, 4)
    languages = {item.language for item in chosen}
    assert languages == {"en", "ar"} and len({item.id for item in chosen}) == len(chosen)
    assert any(item.expect == "decline" or not item.golden_sql for item in chosen)
    assert len(_pick(ITEMS, 2)) == 2 and _pick([], 3) == []


def test_an_empty_result_is_never_a_pass():
    assert preflight_ok([]) is False
    assert preflight_ok([PreflightCheck("a", "skip", "", 0.0)]) is True
    assert preflight_ok([PreflightCheck("a", "fail", "", 0.0)]) is False


def cli_env(monkeypatch, stub, **extra) -> None:
    monkeypatch.setenv("LLM_PROVIDER", "gemini")
    monkeypatch.setenv("LLM_MODEL", "stub-gemini")
    monkeypatch.setenv("LLM_BASE_URL", stub.gemini_url)
    monkeypatch.setenv("GEMINI_API_KEY", KEY)
    monkeypatch.chdir(ROOT)
    for name, value in extra.items():
        monkeypatch.setenv(name, value)


def test_the_command_passes_and_writes_a_report(monkeypatch, stub, tmp_path):
    cli_env(monkeypatch, stub)
    result = CliRunner().invoke(cli.app, ["preflight", "--out", str(tmp_path)])
    assert result.exit_code == 0, result.output
    assert "PREFLIGHT PASSED" in result.output and "[FAIL]" not in result.output
    assert KEY not in result.output
    reports = list(tmp_path.glob("preflight-*.json"))
    assert len(reports) == 1 and KEY not in reports[0].read_text(encoding="utf-8")


def test_the_command_can_skip_the_agent_runs(monkeypatch, stub, tmp_path):
    cli_env(monkeypatch, stub)
    result = CliRunner().invoke(cli.app, ["preflight", "--agent-runs", "0", "--out", str(tmp_path)])
    assert result.exit_code == 0, result.output
    assert "agent runs" in result.output and "[SKIP]" in result.output


def test_the_command_fails_with_a_nonzero_exit_when_the_provider_is_out_of_quota(
    monkeypatch, stub, tmp_path
):
    cli_env(monkeypatch, stub)
    httpx.post(
        stub.gemini_url.removesuffix("/v1beta") + "/__stub/config",
        json={"quota_mode": "daily"},
        timeout=5,
    )
    result = CliRunner().invoke(cli.app, ["preflight", "--agent-runs", "0", "--out", str(tmp_path)])
    assert result.exit_code == 1 and "PREFLIGHT FAILED" in result.output
    assert "LLMQuotaError" in result.output


def test_the_command_prints_costs_from_a_pricing_file(monkeypatch, stub, tmp_path):
    cli_env(monkeypatch, stub)
    pricing = tmp_path / "pricing.yaml"
    pricing.write_text(
        "models:\n  stub-gemini:\n    input_per_million: 1.0\n    output_per_million: 2.0\n",
        encoding="utf-8",
    )
    result = CliRunner().invoke(
        cli.app,
        ["preflight", "--agent-runs", "1", "--pricing", str(pricing), "--out", str(tmp_path)],
    )
    assert result.exit_code == 0 and "cost $" in result.output


def test_a_broken_pricing_file_is_a_usage_error(monkeypatch, stub, tmp_path):
    cli_env(monkeypatch, stub)
    pricing = tmp_path / "pricing.yaml"
    pricing.write_text("models: [not, a, mapping]\n", encoding="utf-8")
    result = CliRunner().invoke(cli.app, ["preflight", "--pricing", str(pricing)])
    assert result.exit_code == 2 and "pricing file" in result.output


def test_the_command_needs_a_configured_provider(monkeypatch):
    for name in ("LLM_PROVIDER", "LLM_MODEL", "GEMINI_API_KEY", "GOOGLE_API_KEY", "GROQ_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.chdir(ROOT)
    result = CliRunner().invoke(cli.app, ["preflight"])
    assert result.exit_code == 2

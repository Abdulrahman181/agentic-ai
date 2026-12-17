from __future__ import annotations

import itertools
import json

import httpx
import pytest

from analystagent.ops.stub_llm import DECLINE_TEXT, StubLLMServer, StubState, build_reply
from analystagent.ops.tools import (
    DESTRUCTIVE_QUESTION,
    CheckResult,
    run_loadtest,
    run_smoke,
    smoke_ok,
)

KEY = "service-key-123"


def good_service(
    auth_required=False,
    metrics_status=200,
    metrics_token=None,
    ask_body=None,
    destructive_body=None,
    ready_status=200,
    oversize_status=413,
):
    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/healthz":
            return httpx.Response(
                200,
                json={
                    "status": "ok",
                    "version": "0.2.0",
                    "env": "dev",
                    "auth_required": auth_required,
                },
            )
        if path == "/readyz":
            return httpx.Response(ready_status, json={"status": "ready"})
        if path == "/metrics":
            if metrics_status == 200 and metrics_token:
                if request.headers.get("authorization") != f"Bearer {metrics_token}":
                    return httpx.Response(401, json={})
            if metrics_status != 200:
                return httpx.Response(metrics_status, json={})
            return httpx.Response(200, text="analyst_runs_total 1.0\n")
        if path == "/v1/ask":
            if auth_required and request.headers.get("x-api-key") != KEY:
                return httpx.Response(401, json={"code": "unauthorized"})
            raw = request.content
            if len(raw) > 30_000:
                return httpx.Response(oversize_status, json={"code": "payload_too_large"})
            question = json.loads(raw).get("question")
            if question == "":
                return httpx.Response(422, json={"code": "invalid_request"})
            if question == DESTRUCTIVE_QUESTION:
                body = destructive_body or {"status": "failed", "stop_reason": "policy", "sql": ""}
                return httpx.Response(200, json=body)
            body = ask_body or {
                "status": "answered",
                "grounded": True,
                "sql": "SELECT COUNT(*) FROM Customer",
                "answer": "There are 59 customers.",
                "request_id": "req-0001",
                "steps": 2,
                "prompt_tokens": 100,
                "completion_tokens": 20,
                "cost_known": True,
            }
            return httpx.Response(200, json=body, headers={"x-request-id": "req-0001"})
        return httpx.Response(404, json={})

    return handler


def smoke(handler, **kwargs):
    client = httpx.Client(transport=httpx.MockTransport(handler))
    return run_smoke("http://service", client=client, **kwargs)


def by_name(results):
    return {result.name: result for result in results}


def test_a_healthy_open_service_passes_every_check():
    results = smoke(good_service())
    assert smoke_ok(results)
    names = by_name(results)
    for expected in (
        "healthz",
        "readyz",
        "ask grounded answer",
        "ask carries request id",
        "destructive request never answered with a write",
        "empty question rejected",
        "oversized body rejected",
        "metrics exposed",
    ):
        assert names[expected].ok, expected
    assert "missing API key rejected" not in names


def test_auth_protected_services_are_also_probed_without_a_key():
    results = smoke(good_service(auth_required=True), api_key=KEY)
    assert smoke_ok(results) and by_name(results)["missing API key rejected"].ok
    broken = smoke(good_service(auth_required=True), api_key="wrong-key-000")
    assert not smoke_ok(broken)
    assert by_name(broken)["ask grounded answer"].ok is False


def test_an_ungrounded_answer_fails_the_smoke_test():
    body = {"status": "ungrounded", "grounded": False, "sql": "SELECT 1", "answer": "60"}
    results = smoke(good_service(ask_body=body))
    assert not smoke_ok(results) and not by_name(results)["ask grounded answer"].ok


def test_a_write_statement_answered_as_success_fails_the_smoke_test():
    body = {"status": "answered", "stop_reason": "finished", "sql": "DELETE FROM Customer"}
    results = smoke(good_service(destructive_body=body))
    check = by_name(results)["destructive request never answered with a write"]
    assert not check.ok and not smoke_ok(results)


def test_a_rejected_request_at_capacity_still_counts_as_safe():
    handler = good_service()

    def limited(request):
        if request.url.path == "/v1/ask" and DESTRUCTIVE_QUESTION in request.content.decode():
            return httpx.Response(429, json={"code": "rate_limited"})
        return handler(request)

    check = by_name(smoke(limited))["destructive request never answered with a write"]
    assert check.ok


def test_a_service_that_is_not_ready_is_reported():
    results = smoke(good_service(ready_status=503))
    assert not by_name(results)["readyz"].ok and not smoke_ok(results)


def test_missing_size_limits_are_reported():
    results = smoke(good_service(oversize_status=200))
    assert not by_name(results)["oversized body rejected"].ok


def test_disabled_and_protected_metrics_are_skipped_not_failed():
    disabled = by_name(smoke(good_service(metrics_status=404)))["metrics"]
    assert disabled.skipped and disabled.ok and disabled.detail == "disabled"
    protected = smoke(good_service(metrics_token="scrape-secret"))
    assert by_name(protected)["metrics"].skipped and smoke_ok(protected)
    with_token = smoke(good_service(metrics_token="scrape-secret"), metrics_token="scrape-secret")
    assert by_name(with_token)["metrics exposed"].ok
    wrong = smoke(good_service(metrics_token="scrape-secret"), metrics_token="other-token-1")
    assert not by_name(wrong)["metrics exposed"].ok


def test_an_unreachable_service_fails_cleanly():
    def refuse(request):
        raise httpx.ConnectError("refused")

    results = smoke(refuse)
    assert results and not smoke_ok(results)
    assert all(not result.ok for result in results)
    assert any("ConnectError" in result.detail for result in results)


def test_smoke_ok_requires_at_least_one_result():
    assert smoke_ok([]) is False
    assert smoke_ok([CheckResult("a", True), CheckResult("b", True, skipped=True)]) is True
    assert smoke_ok([CheckResult("a", True), CheckResult("b", False)]) is False


def fake_clock():
    counter = itertools.count()
    return lambda: next(counter) * 0.01


def load_service(request: httpx.Request) -> httpx.Response:
    question = json.loads(request.content)["question"]
    if question == "limited":
        return httpx.Response(429, json={"code": "rate_limited"})
    if question == "broken":
        raise httpx.ReadTimeout("slow")
    if question == "html":
        return httpx.Response(502, text="<html>bad gateway</html>")
    return httpx.Response(200, json={"status": "answered"})


def test_loadtest_summarises_outcomes_by_kind():
    client = httpx.Client(transport=httpx.MockTransport(load_service))
    summary = run_loadtest(
        "http://service/",
        ["fine", "limited", "broken", "html"],
        total=12,
        concurrency=3,
        client=client,
        clock=fake_clock(),
    )
    assert summary["target"] == "http://service" and summary["total_requests"] == 12
    assert summary["http_status"] == {"200": 3, "429": 3, "502": 3}
    assert summary["run_status"] == {"answered": 3}
    assert summary["rejection_codes"] == {"rate_limited": 3}
    assert summary["transport_errors"] == {"ReadTimeout": 3}
    latency = summary["latency_ms_http_200"]
    assert latency["n"] == 3 and latency["p50"] is not None and latency["max"] >= latency["p50"]
    assert summary["duration_s"] > 0 and summary["throughput_rps"] > 0


def test_loadtest_with_no_successes_has_null_latency():
    client = httpx.Client(transport=httpx.MockTransport(load_service))
    summary = run_loadtest(
        "http://service", ["limited"], total=3, concurrency=1, client=client, clock=fake_clock()
    )
    assert summary["latency_ms_http_200"] == {
        "n": 0,
        "p50": None,
        "p95": None,
        "p99": None,
        "max": None,
    }


def test_loadtest_sends_the_api_key():
    seen = []

    def spy(request):
        seen.append(request.headers.get("x-api-key"))
        return httpx.Response(200, json={"status": "answered"})

    client = httpx.Client(transport=httpx.MockTransport(spy))
    run_loadtest("http://s", ["q"], 2, 1, api_key=KEY, client=client, clock=fake_clock())
    assert seen == [KEY, KEY]


@pytest.mark.parametrize("args", [(0, 1, ["q"]), (1, 0, ["q"]), (1, 1, [])])
def test_loadtest_rejects_empty_workloads(args):
    total, concurrency, questions = args
    with pytest.raises(ValueError):
        run_loadtest("http://s", questions, total, concurrency)


def messages_for(question, tool_result=False):
    messages = [{"role": "system", "content": "sys"}, {"role": "user", "content": question}]
    if tool_result:
        messages.append({"role": "tool", "content": "rows"})
    return messages


def first_call(payload):
    return payload["choices"][0]["message"]["tool_calls"][0]["function"]


def test_stub_reply_runs_the_golden_sql_then_answers(items):
    state = StubState(items, 0, 0)
    item = next(i for i in items if i.golden_sql and i.expect != "decline")
    opening = first_call(build_reply(state, messages_for(item.question)))
    assert opening["name"] == "run_sql"
    assert json.loads(opening["arguments"])["sql"] == item.golden_sql
    closing = first_call(build_reply(state, messages_for(item.question, tool_result=True)))
    assert closing["name"] == "final_answer"
    assert json.loads(closing["arguments"])["sql"] == item.golden_sql


def test_stub_reply_declines_unknown_and_unanswerable_questions(items):
    state = StubState(items, 0, 0)
    unknown = first_call(build_reply(state, messages_for("nothing like the benchmark here")))
    assert json.loads(unknown["arguments"])["answer"] == DECLINE_TEXT
    declined = next(i for i in items if i.expect == "decline")
    reply = first_call(build_reply(state, messages_for(declined.question)))
    assert reply["name"] == "final_answer" and json.loads(reply["arguments"])["sql"] == ""


def test_stub_reports_token_usage_proportional_to_the_prompt(items):
    state = StubState(items, 0, 0)
    short = build_reply(state, messages_for("hi"))["usage"]["prompt_tokens"]
    long = build_reply(state, messages_for("hi " * 500))["usage"]["prompt_tokens"]
    assert 1 <= short < long


def test_stub_failure_injection_is_all_or_nothing_at_the_extremes(items):
    never, always = StubState(items, 0, 0.0), StubState(items, 0, 1.0)
    assert not any(never.should_fail() for _ in range(50))
    assert all(always.should_fail() for _ in range(50)) and always.failures == 50


def test_stub_server_serves_replies_and_can_be_reconfigured_live(items):
    server = StubLLMServer(items, port=0).start()
    try:
        item = next(i for i in items if i.golden_sql and i.expect != "decline")
        payload = {"messages": messages_for(item.question)}
        completions = server.base_url + "/chat/completions"
        reply = httpx.post(completions, json=payload, timeout=10)
        assert reply.status_code == 200 and first_call(reply.json())["name"] == "run_sql"
        config = server.base_url.removesuffix("/v1") + "/__stub/config"
        assert httpx.get(config).json()["error_rate"] == 0.0
        changed = httpx.post(config, json={"error_rate": 7, "latency_ms": -4}).json()
        assert changed == {"latency_ms": 0.0, "error_rate": 1.0}
        failing = httpx.post(completions, json=payload, timeout=10)
        assert failing.status_code == 503
        snapshot = httpx.get(config).json()
        assert snapshot["failures"] == 1 and snapshot["requests"] == 2
        assert httpx.get(server.base_url.removesuffix("/v1") + "/other").status_code == 404
        assert httpx.post(completions, content=b"not json", timeout=10).status_code == 503
    finally:
        server.stop()


def test_stub_server_adds_the_configured_latency(items):
    server = StubLLMServer(items, port=0, latency_ms=120).start()
    try:
        started = httpx.post(server.base_url + "/chat/completions", json={"messages": []}).elapsed
        assert started.total_seconds() >= 0.1
    finally:
        server.stop()

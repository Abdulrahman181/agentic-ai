from __future__ import annotations

import io
import logging
import re
from pathlib import Path

import pytest
from conftest import final, run_sql
from fastapi.testclient import TestClient

from analystagent import api as api_module
from analystagent.api import UI_CSP, create_app
from analystagent.config import ConfigError
from analystagent.llm.base import LLMError
from analystagent.llm.scripted import ScriptedClient
from analystagent.ops.context import OpsContext
from analystagent.ops.logs import JsonFormatter
from analystagent.ops.pricing import ModelPrice, PricingTable
from analystagent.ops.settings import OpsSettings
from analystagent.store import RunStore

COUNT = "SELECT COUNT(*) FROM Customer"
GOOD_SCRIPT = [run_sql(COUNT), final("There are 59 customers.", COUNT)]
PRICES = PricingTable({"m": ModelPrice(1.0, 2.0), "backup": ModelPrice(0.5, 1.0)})
QUESTION = {"question": "How many customers are there?"}
KEY = "test-key-12345"
DEMO = {"env": "demo", "daily_max_runs": 50, "rate_limit_per_min": 600, "rate_limit_burst": 100}


def build(chinook, settings=None, script=None, factory=None, fallback=None, pricing=PRICES, **kw):
    settings = settings or OpsSettings()
    store = RunStore()
    ops = OpsContext.build(settings, pricing=pricing, store=store)
    holder = {"script": GOOD_SCRIPT if script is None else script}

    def default_factory():
        return ScriptedClient(list(holder["script"]))

    app = create_app(
        chinook,
        factory or default_factory,
        store,
        ops=ops,
        run_meta={"model": kw.pop("model", "m")},
        fallback_factory=fallback,
        **kw,
    )
    return TestClient(app), ops, store


def ask(client, **kwargs):
    return client.post("/v1/ask", json=kwargs.pop("json", QUESTION), **kwargs)


def test_every_response_carries_a_request_id(chinook):
    client, _, _ = build(chinook)
    generated = client.get("/healthz").headers["x-request-id"]
    assert re.fullmatch(r"[0-9a-f]{16}", generated)


def test_a_valid_incoming_request_id_is_echoed_into_the_body(chinook):
    client, _, _ = build(chinook)
    response = ask(client, headers={"X-Request-ID": "client-req-0001"})
    assert response.headers["x-request-id"] == "client-req-0001"
    assert response.json()["request_id"] == "client-req-0001"


@pytest.mark.parametrize("bad", ["short", "has space in it", "x" * 65, "bad/chars/here!"])
def test_an_invalid_request_id_is_replaced(chinook, bad):
    client, _, _ = build(chinook)
    echoed = client.get("/healthz", headers={"X-Request-ID": bad}).headers["x-request-id"]
    assert echoed != bad and re.fullmatch(r"[0-9a-f]{16}", echoed)


def test_security_headers_are_present_on_every_response(chinook):
    client, _, _ = build(chinook)
    for path in ("/healthz", "/", "/nope"):
        headers = client.get(path).headers
        assert headers["x-content-type-options"] == "nosniff"
        assert headers["referrer-policy"] == "no-referrer"
        assert headers["cache-control"] in {"no-store", "no-cache"}


def test_error_bodies_have_a_stable_shape(chinook):
    client, _, _ = build(chinook)
    missing = client.get("/nope")
    assert missing.status_code == 404
    body = missing.json()
    assert body["code"] == "not_found" and body["request_id"] == missing.headers["x-request-id"]
    wrong_method = client.get("/v1/ask")
    assert wrong_method.status_code == 405 and wrong_method.json()["code"] == "method_not_allowed"


def test_readyz_is_ready_when_dependencies_work(chinook):
    client, _, _ = build(chinook)
    response = client.get("/readyz")
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ready" and body["llm_circuit"] == "closed"
    assert body["checks"] == {"database": True, "store": True, "llm_configured": True}


def test_readyz_fails_without_llm_configuration(chinook):
    def broken():
        raise ConfigError("no key")

    client, _, _ = build(chinook, factory=broken)
    response = client.get("/readyz")
    assert response.status_code == 503
    assert response.json()["checks"]["llm_configured"] is False


def test_readyz_fails_when_the_store_is_not_writable(chinook):
    client, _, store = build(chinook)
    store._conn.close()
    response = client.get("/readyz")
    assert response.status_code == 503 and response.json()["checks"]["store"] is False


def test_readyz_fails_when_the_database_is_unreachable(chinook):
    class BrokenDatabase:
        schema = chinook.schema

        def connect(self):
            raise OSError("disk gone")

    store = RunStore()
    app = create_app(BrokenDatabase(), lambda: ScriptedClient([]), store)
    response = TestClient(app).get("/readyz")
    assert response.status_code == 503 and response.json()["checks"]["database"] is False


def test_a_provider_outage_does_not_flip_readiness(chinook):
    client, ops, _ = build(chinook, OpsSettings(breaker_failures=2))
    for _ in range(2):
        ops.breaker.record_failure()
    response = client.get("/readyz")
    assert response.status_code == 200 and response.json()["llm_circuit"] == "open"


def test_metrics_expose_http_and_run_series(chinook):
    client, _, _ = build(chinook)
    assert ask(client).status_code == 200
    response = client.get("/metrics")
    assert response.status_code == 200 and response.headers["content-type"].startswith("text/plain")
    text = response.text
    assert 'analyst_http_requests_total{method="POST",route="/v1/ask",status="200"} 1.0' in text
    assert 'analyst_runs_total{mode="agent",status="answered",stop_reason="finished"} 1.0' in text
    assert 'analyst_llm_tokens_total{kind="prompt",model="m"} 200.0' in text
    assert "analyst_llm_cost_usd_total" in text and "analyst_daily_runs" in text


def test_metric_route_labels_stay_low_cardinality(chinook):
    client, _, _ = build(chinook, api_key=KEY)
    client.get("/random-1")
    client.get("/random-2")
    client.get("/v1/runs/1", headers={"X-API-Key": KEY})
    client.get("/v1/runs/2", headers={"X-API-Key": KEY})
    text = client.get("/metrics").text
    assert 'route="unmatched"' in text and 'route="/v1/runs/{run_id}"' in text
    assert "random-1" not in text and "/v1/runs/1" not in text


def test_metrics_token_is_enforced_when_configured(chinook):
    client, _, _ = build(chinook, OpsSettings(metrics_token="scrape-secret"))
    assert client.get("/metrics").status_code == 401
    wrong = client.get("/metrics", headers={"Authorization": "Bearer wrong-token"})
    assert wrong.status_code == 401
    ok = client.get("/metrics", headers={"Authorization": "Bearer scrape-secret"})
    assert ok.status_code == 200


def test_metrics_can_be_disabled(chinook):
    client, _, _ = build(chinook, OpsSettings(metrics_enabled=False))
    assert client.get("/metrics").status_code == 404


def test_rate_limit_returns_429_with_retry_after(chinook):
    client, _, _ = build(chinook, OpsSettings(rate_limit_per_min=6, rate_limit_burst=1))
    assert ask(client).status_code == 200
    blocked = ask(client)
    assert blocked.status_code == 429
    body = blocked.json()
    assert body["code"] == "rate_limited" and body["request_id"]
    assert int(blocked.headers["retry-after"]) >= 1


def test_open_circuit_returns_fast_503(chinook):
    client, ops, _ = build(chinook, OpsSettings(breaker_failures=2))
    for _ in range(2):
        ops.breaker.record_failure()
    response = ask(client)
    assert response.status_code == 503 and response.json()["code"] == "llm_unavailable"
    assert int(response.headers["retry-after"]) >= 1


def test_capacity_exhaustion_returns_503(chinook):
    client, ops, _ = build(chinook, OpsSettings(max_concurrency=1, queue_wait_s=0.0))
    assert ops.limiter.acquire()
    response = ask(client)
    assert response.status_code == 503 and response.json()["code"] == "at_capacity"
    ops.limiter.release()
    assert ask(client).status_code == 200


def test_daily_cap_returns_429_with_a_reason(chinook):
    client, _, _ = build(chinook, OpsSettings(daily_max_runs=1))
    assert ask(client).status_code == 200
    blocked = ask(client)
    body = blocked.json()
    assert blocked.status_code == 429
    assert body["code"] == "daily_limit_reached" and body["reason"] == "daily_runs"
    assert int(blocked.headers["retry-after"]) >= 1


def test_over_long_questions_are_rejected_before_any_work(chinook):
    client, ops, store = build(chinook, OpsSettings(max_question_chars=20))
    response = ask(client, json={"question": "x" * 21})
    assert response.status_code == 422 and response.json()["code"] == "question_too_long"
    assert ops.daily.snapshot()["runs"] == 0 and store.list_runs() == []
    assert ask(client, json={"question": "y" * 20}).status_code == 200


def test_invalid_payloads_are_422(chinook):
    client, _, _ = build(chinook)
    assert ask(client, json={"question": ""}).status_code == 422
    assert ask(client, json={}).status_code == 422
    assert ask(client, json={"question": "q", "mode": "other"}).status_code == 422
    assert ask(client, json={"question": "q" * 1001}).status_code == 422


def test_validation_errors_use_the_standard_error_shape(chinook):
    client, _, _ = build(chinook)
    response = ask(client, json={"question": "", "mode": "other"})
    body = response.json()
    assert response.status_code == 422 and body["code"] == "invalid_request"
    assert body["request_id"] == response.headers["x-request-id"]
    fields = {tuple(problem["loc"]) for problem in body["detail"]}
    assert ("body", "question") in fields and ("body", "mode") in fields
    assert all(set(problem) == {"loc", "msg", "type"} for problem in body["detail"])
    assert "input" not in response.text
    bad_path = client.get("/v1/runs/abc", headers={"X-API-Key": "x"})
    assert bad_path.status_code == 422 and bad_path.json()["code"] == "invalid_request"


def test_undecodable_bodies_do_not_break_the_error_shape(chinook):
    client, _, _ = build(chinook)
    response = client.post(
        "/v1/ask", content=b"\x00\xff\xfe", headers={"Content-Type": "application/json"}
    )
    assert response.status_code in (400, 422)
    assert response.json()["code"] in ("bad_request", "invalid_request")


def test_oversized_bodies_are_rejected_with_413(chinook):
    client, _, _ = build(chinook, OpsSettings(max_body_bytes=300))
    response = client.post("/v1/ask", content=b"{" + b" " * 400 + b"}")
    assert response.status_code == 413 and response.json()["code"] == "payload_too_large"
    assert "request_id" in response.json()


def test_chunked_uploads_without_length_are_refused(chinook):
    client, _, _ = build(chinook)

    def chunks():
        yield b'{"question": "x"}'

    response = client.post("/v1/ask", content=chunks())
    assert response.status_code == 411 and response.json()["code"] == "length_required"


@pytest.mark.parametrize("value", ["abc", "-5"])
def test_malformed_content_length_is_400(chinook, value):
    client, _, _ = build(chinook)
    headers = {"Content-Length": value, "Content-Type": "application/json"}
    response = client.post("/v1/ask", content=b"{}", headers=headers)
    assert response.status_code == 400


def test_a_missing_llm_configuration_gives_503_without_taking_a_slot(chinook):
    def broken():
        raise ConfigError("GROQ_API_KEY is not set")

    client, ops, _ = build(chinook, factory=broken)
    response = ask(client)
    assert response.status_code == 503 and "GROQ_API_KEY" in response.json()["detail"]
    assert ops.limiter.in_flight == 0 and ops.daily.snapshot()["runs"] == 0


def test_internal_errors_do_not_leak_and_free_the_slot(chinook):
    class Exploding:
        def chat(self, messages, tools):
            raise RuntimeError("secret internal detail")

    client, ops, _ = build(chinook, factory=lambda: Exploding())
    response = ask(client)
    assert response.status_code == 500
    assert response.json()["detail"] == "internal error while answering"
    assert "secret" not in response.text and ops.limiter.in_flight == 0


def test_unhandled_route_errors_become_a_clean_500(chinook):
    client, _, _ = build(chinook)
    app = client.app

    @app.get("/boom")
    def boom():
        raise RuntimeError("do not leak me")

    response = client.get("/boom")
    assert response.status_code == 500
    body = response.json()
    assert body["code"] == "internal_error" and "leak" not in response.text
    assert body["request_id"] == response.headers["x-request-id"]
    assert 'route="error"' in client.get("/metrics").text


def test_cost_is_computed_from_the_pricing_table_and_stored(chinook):
    client, _, store = build(chinook)
    body = ask(client).json()
    assert body["model"] == "m" and body["cost_known"] is True and body["fallback_used"] is False
    assert body["cost_usd"] == pytest.approx(0.00028)
    run = store.get_run(body["run_id"])
    assert run["cost_usd"] == pytest.approx(0.00028) and run["cost_known"] == 1
    assert run["request_id"] == body["request_id"] and len(run["client_hash"]) == 16
    assert "testclient" not in run["client_hash"]


def test_unpriced_models_report_unknown_cost_and_are_counted(chinook):
    client, _, store = build(chinook, pricing=PricingTable.empty())
    body = ask(client).json()
    assert body["cost_known"] is False and body["cost_usd"] == 0.0
    assert store.get_run(body["run_id"])["cost_known"] == 0
    assert "analyst_unpriced_runs_total 1.0" in client.get("/metrics").text


def test_fallback_serves_the_run_when_the_primary_fails(chinook):
    boom = LLMError("HTTP 503", status=503)
    settings = OpsSettings(fallback_provider="p", fallback_model="backup")
    primary = [boom, boom]
    client, _, store = build(
        chinook,
        settings,
        script=primary,
        fallback=lambda: ScriptedClient(list(GOOD_SCRIPT)),
    )
    body = ask(client).json()
    assert body["status"] == "answered" and body["fallback_used"] is True
    assert body["model"] == "mixed"
    assert body["cost_usd"] == pytest.approx(0.00014)
    run = store.get_run(body["run_id"])
    assert run["fallback_used"] == 1 and run["model"] == "mixed"
    usage = store.usage_report(days=1)
    assert usage["by_model"] == [
        {
            "model": "mixed",
            "runs": 1,
            "tokens": 240,
            "cost_usd": 0.00014,
            "unknown_cost_runs": 0,
        }
    ]
    assert "analyst_llm_fallback_total 2.0" in client.get("/metrics").text


def test_an_unconfigured_fallback_is_skipped_quietly(chinook):
    def broken():
        raise ConfigError("fallback key missing")

    client, _, _ = build(chinook, fallback=broken)
    body = ask(client).json()
    assert body["status"] == "answered" and body["fallback_used"] is False


def test_provider_failures_open_the_circuit_through_the_api(chinook):
    boom = LLMError("HTTP 503", status=503)
    client, ops, _ = build(chinook, OpsSettings(breaker_failures=2), script=[boom] * 20)
    first = ask(client)
    assert first.status_code == 200 and first.json()["status"] == "failed"
    ask(client)
    assert ops.breaker.state == "open"
    assert ask(client).status_code == 503


def test_per_run_token_cap_stops_the_agent(chinook):
    client, _, _ = build(chinook, OpsSettings(run_max_tokens=100))
    body = ask(client).json()
    assert body["stop_reason"] == "max_tokens" and body["status"] != "answered"


def test_trace_is_only_returned_on_request(chinook):
    client, _, _ = build(chinook)
    assert ask(client).json()["trace"] is None
    with_trace = ask(client, json={**QUESTION, "include_trace": True}).json()
    steps = with_trace["trace"]
    assert steps and steps[0]["idx"] == 0
    assert "run_sql" in {step["tool"] for step in steps}
    assert all({"kind", "ok", "security_block"} <= set(step) for step in steps)


def test_run_lookup_returns_record_and_steps(chinook):
    client, _, _ = build(chinook, api_key=KEY)
    run_id = ask(client, headers={"X-API-Key": KEY}).json()["run_id"]
    body = client.get(f"/v1/runs/{run_id}", headers={"X-API-Key": KEY}).json()
    assert body["run"]["id"] == run_id and body["steps"]
    assert client.get("/v1/runs/9999", headers={"X-API-Key": KEY}).status_code == 404


def test_dev_mode_with_a_key_protects_ask_and_admin_routes(chinook):
    client, _, _ = build(chinook, api_key=KEY)
    assert ask(client).status_code == 401
    assert ask(client, headers={"X-API-Key": "wrong-key"}).status_code == 401
    assert ask(client, headers={"X-API-Key": KEY}).status_code == 200
    assert client.get("/v1/usage").status_code == 401
    assert client.get("/healthz").json()["auth_required"] is True
    assert client.get("/healthz").status_code == 200


def test_demo_mode_leaves_ask_open_and_locks_admin_without_a_key(chinook):
    client, _, _ = build(chinook, OpsSettings(**DEMO))
    assert ask(client).status_code == 200
    assert client.get("/v1/usage").status_code == 403
    assert client.get("/v1/runs/1").status_code == 403
    assert client.get("/healthz").json()["auth_required"] is False


def test_demo_mode_with_a_key_protects_only_admin_routes(chinook):
    client, _, _ = build(chinook, OpsSettings(**DEMO, api_key=KEY))
    assert ask(client).status_code == 200
    assert client.get("/v1/usage").status_code == 401
    assert client.get("/v1/usage", headers={"X-API-Key": KEY}).status_code == 200
    assert client.get("/healthz").json()["auth_required"] is False


def test_production_requires_a_key_hides_docs_and_the_ui(chinook):
    settings = OpsSettings.from_env({"ANALYST_ENV": "production", "ANALYST_API_KEY": KEY})
    client, _, _ = build(chinook, settings)
    assert client.get("/docs").status_code == 404
    assert client.get("/openapi.json").status_code == 404
    root = client.get("/").json()
    assert root["service"] == "analystagent" and root["docs"] is None
    assert client.get("/ui/app.js").status_code == 404
    assert ask(client).status_code == 401
    assert ask(client, headers={"X-API-Key": KEY}).status_code == 200


def test_usage_endpoint_summarises_spend(chinook):
    client, _, _ = build(chinook, OpsSettings(daily_max_runs=10))
    ask(client)
    ask(client)
    body = client.get("/v1/usage?days=3").json()
    assert body["totals"]["runs"] == 2
    assert body["totals"]["cost_usd"] == pytest.approx(0.00056)
    assert body["totals"]["runs_with_unknown_cost"] == 0
    assert body["today"]["runs"] == 2 and body["today"]["max_runs"] == 10
    assert body["pricing_models"] == ["backup", "m"]
    assert client.get("/v1/usage?days=0").status_code == 422
    assert client.get("/v1/usage?days=91").status_code == 422


def test_demo_status_tracks_the_remaining_budget(chinook):
    client, _, _ = build(chinook, OpsSettings(daily_max_runs=2, rate_limit_per_min=30))
    status = client.get("/v1/demo/status").json()
    assert status["daily_runs_remaining"] == 2 and status["paused"] is False
    assert status["llm_available"] is True and status["rate_limit_per_min"] == 30
    ask(client)
    ask(client)
    status = client.get("/v1/demo/status").json()
    assert status["daily_runs_remaining"] == 0 and status["paused"] is True
    assert status["resets_in_s"] > 0 and status["model"] == "m"


def test_demo_status_pauses_on_token_and_cost_caps(chinook):
    client, _, _ = build(chinook, OpsSettings(daily_max_tokens=100))
    assert client.get("/v1/demo/status").json()["paused"] is False
    ask(client)
    assert client.get("/v1/demo/status").json()["paused"] is True
    other, _, _ = build(chinook, OpsSettings(daily_budget_usd=0.0001))
    ask(other)
    assert other.get("/v1/demo/status").json()["paused"] is True


def test_demo_status_reports_llm_availability(chinook):
    client, ops, _ = build(chinook, OpsSettings(breaker_failures=1))
    ops.breaker.record_failure()
    assert client.get("/v1/demo/status").json()["llm_available"] is False
    with_fallback, ops2, _ = build(
        chinook, OpsSettings(breaker_failures=1), fallback=lambda: ScriptedClient([])
    )
    ops2.breaker.record_failure()
    assert with_fallback.get("/v1/demo/status").json()["llm_available"] is True
    ops2.fallback_breaker.record_failure()
    assert with_fallback.get("/v1/demo/status").json()["llm_available"] is False


def test_demo_status_is_hidden_when_the_ui_is_off_outside_demo(chinook):
    client, _, _ = build(chinook, OpsSettings(ui_enabled=False))
    assert client.get("/v1/demo/status").status_code == 404
    demo, _, _ = build(chinook, OpsSettings(**DEMO, ui_enabled=False))
    assert demo.get("/v1/demo/status").status_code == 200


def test_the_ui_is_served_with_a_strict_csp(chinook):
    client, _, _ = build(chinook)
    page = client.get("/")
    assert page.status_code == 200 and page.headers["content-type"].startswith("text/html")
    assert page.headers["content-security-policy"] == UI_CSP
    assert page.headers["x-frame-options"] == "DENY"
    for path, kind in (("/ui/app.js", "javascript"), ("/ui/app.css", "css")):
        asset = client.get(path)
        assert asset.status_code == 200 and kind in asset.headers["content-type"]
        assert "content-security-policy" not in asset.headers


def test_the_ui_can_be_switched_off(chinook):
    client, _, _ = build(chinook, OpsSettings(ui_enabled=False))
    assert client.get("/").json()["service"] == "analystagent"
    assert client.get("/ui/app.js").status_code == 404


def test_the_csp_forbids_everything_the_ui_does_not_need():
    for directive in ("default-src 'none'", "frame-ancestors 'none'", "base-uri 'none'"):
        assert directive in UI_CSP
    assert "unsafe-inline" not in UI_CSP and "unsafe-eval" not in UI_CSP


WEB = Path(api_module.__file__).parent / "web"


def test_ui_markup_has_no_inline_script_style_or_handlers():
    html = (WEB / "index.html").read_text(encoding="utf-8")
    scripts = re.findall(r"<script\b[^>]*>(.*?)</script>", html, flags=re.S | re.I)
    assert scripts and all(body.strip() == "" for body in scripts)
    assert re.search(r"<script[^>]+src=", html)
    assert not re.search(r"<style\b", html, flags=re.I)
    assert not re.search(r"\sstyle\s*=", html, flags=re.I)
    assert not re.search(r"\son[a-z]+\s*=", html, flags=re.I)
    assert not re.search(r"https?://", html)


def test_ui_script_never_writes_html_or_evaluates_code():
    script = (WEB / "app.js").read_text(encoding="utf-8")
    for forbidden in (
        "innerHTML",
        "outerHTML",
        "insertAdjacentHTML",
        "document.write",
        "eval(",
        "new Function",
        'setTimeout("',
    ):
        assert forbidden not in script
    assert not re.search(r"https?://", script)
    assert "textContent" in script


def test_ui_styles_load_nothing_external():
    css = (WEB / "app.css").read_text(encoding="utf-8")
    assert "@import" not in css and not re.search(r"url\(\s*['\"]?https?:", css)


def test_cors_allows_only_configured_origins(chinook):
    client, _, _ = build(chinook, OpsSettings(cors_origins=("https://demo.example.com",)))
    allowed = client.options(
        "/v1/ask",
        headers={
            "Origin": "https://demo.example.com",
            "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "content-type,x-request-id",
        },
    )
    assert allowed.headers["access-control-allow-origin"] == "https://demo.example.com"
    denied = client.options(
        "/v1/ask",
        headers={"Origin": "https://evil.example.com", "Access-Control-Request-Method": "POST"},
    )
    assert "access-control-allow-origin" not in denied.headers
    simple = client.get("/healthz", headers={"Origin": "https://demo.example.com"})
    assert "x-request-id" in simple.headers["access-control-expose-headers"].lower()


def test_cors_is_off_by_default(chinook):
    client, _, _ = build(chinook)
    response = client.get("/healthz", headers={"Origin": "https://demo.example.com"})
    assert "access-control-allow-origin" not in response.headers


def test_forwarded_headers_are_ignored_unless_the_proxy_is_trusted(chinook):
    client, _, _ = build(chinook, OpsSettings(rate_limit_per_min=6, rate_limit_burst=1))
    first = ask(client, headers={"X-Forwarded-For": "203.0.113.1"})
    second = ask(client, headers={"X-Forwarded-For": "203.0.113.2"})
    assert first.status_code == 200 and second.status_code == 429


def test_trusted_proxy_gives_each_forwarded_client_its_own_bucket(chinook):
    settings = OpsSettings(rate_limit_per_min=6, rate_limit_burst=1, trust_proxy=True)
    client, _, _ = build(chinook, settings)
    assert ask(client, headers={"X-Forwarded-For": "203.0.113.1"}).status_code == 200
    assert ask(client, headers={"X-Forwarded-For": "203.0.113.2"}).status_code == 200
    assert ask(client, headers={"X-Forwarded-For": "203.0.113.2"}).status_code == 429
    spoofed = ask(client, headers={"X-Forwarded-For": "1.1.1.1, 203.0.113.1"})
    assert spoofed.status_code == 429


@pytest.fixture
def captured_logs():
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(JsonFormatter())
    logger = logging.getLogger("analystagent")
    previous_level, previous_propagate = logger.level, logger.propagate
    logger.addHandler(handler)
    logger.setLevel(logging.DEBUG)
    logger.propagate = False
    yield stream
    logger.removeHandler(handler)
    logger.setLevel(previous_level)
    logger.propagate = previous_propagate


def test_logs_record_the_run_but_never_the_question_or_the_key(chinook, captured_logs):
    client, _, _ = build(chinook, api_key=KEY)
    secret_question = "UNIQUE-QUESTION-TEXT-98765 How many customers are there?"
    response = ask(
        client,
        json={"question": secret_question},
        headers={"X-API-Key": KEY, "X-Request-ID": "trace-me-0001"},
    )
    assert response.status_code == 200
    output = captured_logs.getvalue()
    assert "run finished" in output and "trace-me-0001" in output
    assert "UNIQUE-QUESTION-TEXT-98765" not in output and KEY not in output
    assert '"question_chars"' in output and "testclient" not in output

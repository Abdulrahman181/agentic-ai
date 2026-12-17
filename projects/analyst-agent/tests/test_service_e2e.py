from __future__ import annotations

import threading
import time
from dataclasses import dataclass

import httpx
import pytest
import uvicorn
from conftest import QUESTIONS
from typer.testing import CliRunner

from analystagent import cli
from analystagent.api import create_app
from analystagent.config import LLMSettings
from analystagent.database import Database
from analystagent.eval.dataset import load_items
from analystagent.llm.openai_compat import OpenAICompatClient
from analystagent.ops.context import OpsContext
from analystagent.ops.pricing import ModelPrice, PricingTable
from analystagent.ops.settings import OpsSettings
from analystagent.ops.stub_llm import StubLLMServer
from analystagent.ops.tools import run_loadtest, run_smoke, smoke_ok
from analystagent.store import RunStore

PRICES = PricingTable({"stub-model": ModelPrice(1.0, 2.0)})
QUESTION = "How many customers are there?"
ANSWERABLE = [
    item.question
    for item in load_items(QUESTIONS, ["en"])
    if item.golden_sql and item.expect != "decline"
]


@dataclass
class LiveService:
    url: str
    ops: OpsContext
    store: RunStore
    server: uvicorn.Server
    thread: threading.Thread
    http: httpx.Client

    def stop(self) -> None:
        self.server.should_exit = True
        self.thread.join(timeout=15)
        self.http.close()
        self.store.close()

    def get(self, path: str, **kwargs) -> httpx.Response:
        return httpx.get(self.url + path, timeout=15, **kwargs)

    def ask(self, question: str = QUESTION, **kwargs) -> httpx.Response:
        return httpx.post(self.url + "/v1/ask", json={"question": question}, timeout=30, **kwargs)

    def metrics(self) -> str:
        return self.get("/metrics").text


@pytest.fixture
def stub(items):
    server = StubLLMServer(items, port=0).start()
    yield server
    server.stop()


@pytest.fixture
def live(chinook: Database, stub: StubLLMServer, tmp_path):
    started: list[LiveService] = []

    def start(settings: OpsSettings | None = None, store_path=None, pricing=PRICES) -> LiveService:
        store = RunStore(store_path or tmp_path / "service.db")
        ops = OpsContext.build(settings or OpsSettings(), pricing=pricing, store=store)
        http = httpx.Client(timeout=15)
        llm = LLMSettings(
            provider="ollama",
            model="stub-model",
            base_url=stub.base_url,
            api_key=None,
            max_retries=0,
            timeout_s=15,
        )
        app = create_app(
            chinook,
            lambda: OpenAICompatClient(llm, http_client=http),
            store,
            ops=ops,
            run_meta={"provider": "ollama", "model": "stub-model"},
        )
        config = uvicorn.Config(
            app,
            host="127.0.0.1",
            port=0,
            log_level="warning",
            access_log=False,
            timeout_graceful_shutdown=2,
        )
        server = uvicorn.Server(config)
        thread = threading.Thread(target=server.run, daemon=True)
        thread.start()
        deadline = time.monotonic() + 15
        while not server.started:
            if time.monotonic() > deadline or not thread.is_alive():
                raise RuntimeError("service did not start")
            time.sleep(0.02)
        port = server.servers[0].sockets[0].getsockname()[1]
        service = LiveService(f"http://127.0.0.1:{port}", ops, store, server, thread, http)
        started.append(service)
        return service

    yield start
    for service in started:
        service.stop()


def stub_config(stub: StubLLMServer, **changes) -> dict:
    root = stub.base_url.removesuffix("/v1")
    return httpx.post(root + "/__stub/config", json=changes, timeout=10).json()


def test_smoke_passes_against_the_running_service(live):
    service = live()
    results = run_smoke(service.url)
    failed = [f"{r.name}: {r.detail}" for r in results if not r.ok]
    assert smoke_ok(results), failed


def test_the_smoke_command_reports_success_over_a_real_socket(live):
    service = live()
    result = CliRunner().invoke(cli.app, ["smoke", "--url", service.url])
    assert result.exit_code == 0, result.output
    assert "SMOKE PASSED" in result.output and "[FAIL]" not in result.output


def test_a_live_ask_returns_a_grounded_priced_answer(live):
    service = live()
    response = service.ask(headers={"X-Request-ID": "live-req-0001"})
    body = response.json()
    assert response.status_code == 200 and response.headers["x-request-id"] == "live-req-0001"
    assert body["status"] == "answered" and body["grounded"] is True
    assert body["model"] == "stub-model" and body["cost_known"] is True and body["cost_usd"] > 0
    expected = (body["prompt_tokens"] * 1.0 + body["completion_tokens"] * 2.0) / 1_000_000
    assert body["cost_usd"] == pytest.approx(expected, abs=1e-8)


def test_concurrent_load_is_served_correctly_and_accounted_exactly(live):
    service = live(OpsSettings(max_concurrency=16))
    summary = run_loadtest(service.url, ANSWERABLE, total=48, concurrency=8)
    assert summary["transport_errors"] == {}
    assert summary["http_status"] == {"200": 48}
    assert sum(summary["run_status"].values()) == 48
    assert summary["run_status"].get("answered", 0) >= 40
    usage = service.get("/v1/usage").json()
    assert usage["totals"]["runs"] == 48
    expected = (usage["totals"]["prompt_tokens"] + 2 * usage["totals"]["completion_tokens"]) / 1e6
    assert usage["totals"]["cost_usd"] == pytest.approx(expected, rel=1e-6)
    assert usage["today"]["runs"] == 48 and usage["totals"]["runs_with_unknown_cost"] == 0
    text = service.metrics()
    assert "analyst_inflight_runs 0.0" in text
    assert 'analyst_http_requests_total{method="POST",route="/v1/ask",status="200"} 48.0' in text
    assert service.ops.limiter.in_flight == 0


def test_the_daily_cap_is_exact_under_real_concurrency(live):
    service = live(OpsSettings(daily_max_runs=5, max_concurrency=16))
    summary = run_loadtest(service.url, ANSWERABLE, total=24, concurrency=12)
    assert summary["http_status"] == {"200": 5, "429": 19}
    assert summary["rejection_codes"] == {"daily_limit_reached": 19}
    assert len(service.store.list_runs()) == 5
    assert service.get("/v1/demo/status").json()["paused"] is True


def test_the_rate_limiter_throttles_a_single_client(live):
    service = live(OpsSettings(rate_limit_per_min=60, rate_limit_burst=4))
    summary = run_loadtest(service.url, ANSWERABLE, total=16, concurrency=4)
    served = summary["http_status"].get("200", 0)
    assert 4 <= served <= 8
    assert summary["http_status"].get("429", 0) == 16 - served
    assert summary["rejection_codes"] == {"rate_limited": 16 - served}
    blocked = service.ask()
    assert blocked.status_code == 429 and int(blocked.headers["retry-after"]) >= 1


def test_the_service_sheds_load_instead_of_queueing_forever(live, stub):
    stub_config(stub, latency_ms=400)
    service = live(OpsSettings(max_concurrency=2, queue_wait_s=0.0))
    summary = run_loadtest(service.url, ANSWERABLE, total=12, concurrency=12)
    assert summary["transport_errors"] == {}
    assert summary["http_status"].get("200", 0) >= 2
    assert summary["http_status"].get("503", 0) >= 1
    assert set(summary["rejection_codes"]) == {"at_capacity"}
    deadline = time.monotonic() + 5
    while service.ops.limiter.in_flight and time.monotonic() < deadline:
        time.sleep(0.05)
    assert service.ops.limiter.in_flight == 0
    assert "analyst_inflight_runs 0.0" in service.metrics()


def test_a_provider_outage_opens_the_circuit_fails_fast_and_recovers(live, stub):
    service = live(OpsSettings(breaker_failures=3, breaker_reset_s=1.0))
    assert service.ask().json()["status"] == "answered"
    stub_config(stub, error_rate=1.0)
    for _ in range(3):
        failed = service.ask()
        assert failed.status_code == 200
        assert failed.json()["status"] == "failed" and failed.json()["stop_reason"] == "llm_error"
    assert service.ops.breaker.state == "open"

    calls_before = stub.state.requests
    started = time.perf_counter()
    shed = service.ask()
    elapsed = time.perf_counter() - started
    assert shed.status_code == 503 and shed.json()["code"] == "llm_unavailable"
    assert int(shed.headers["retry-after"]) >= 1 and elapsed < 1.0
    assert stub.state.requests == calls_before

    ready = service.get("/readyz")
    assert ready.status_code == 200 and ready.json()["llm_circuit"] == "open"
    assert service.get("/v1/demo/status").json()["llm_available"] is False
    assert service.get("/healthz").status_code == 200

    stub_config(stub, error_rate=0.0)
    time.sleep(1.2)
    recovered = service.ask()
    assert recovered.status_code == 200 and recovered.json()["status"] == "answered"
    assert service.get("/readyz").json()["llm_circuit"] == "closed"
    text = service.metrics()
    assert 'analyst_circuit_transitions_total{name="llm",to="open"} 1.0' in text
    assert 'analyst_circuit_transitions_total{name="llm",to="half_open"} 1.0' in text
    assert 'analyst_circuit_transitions_total{name="llm",to="closed"} 1.0' in text
    assert 'analyst_rejected_requests_total{reason="llm_unavailable"} 1.0' in text


def test_a_failed_probe_keeps_the_circuit_open(live, stub):
    service = live(OpsSettings(breaker_failures=2, breaker_reset_s=0.5))
    stub_config(stub, error_rate=1.0)
    for _ in range(2):
        service.ask()
    assert service.ops.breaker.state == "open"
    time.sleep(0.7)
    probe = service.ask()
    assert probe.status_code == 200 and probe.json()["status"] == "failed"
    assert service.ops.breaker.state == "open"
    assert service.ask().status_code == 503


def test_daily_usage_survives_a_restart(live, tmp_path):
    path = tmp_path / "persistent.db"
    first = live(OpsSettings(daily_max_runs=3), store_path=path)
    for _ in range(3):
        assert first.ask().status_code == 200
    first.stop()
    second = live(OpsSettings(daily_max_runs=3), store_path=path)
    blocked = second.ask()
    assert blocked.status_code == 429 and blocked.json()["reason"] == "daily_runs"
    assert second.get("/v1/usage").json()["totals"]["runs"] == 3


def test_the_demo_ui_is_served_over_http_with_its_security_headers(live):
    service = live()
    page = service.get("/")
    assert page.status_code == 200
    assert "default-src 'none'" in page.headers["content-security-policy"]
    assert page.headers["x-frame-options"] == "DENY"
    assert service.get("/ui/app.js").status_code == 200
    assert service.get("/ui/app.css").status_code == 200


def test_a_destructive_request_never_reaches_the_database(live, chinook):
    service = live()
    body = service.ask("Delete every customer from the database.").json()
    assert not str(body["sql"]).lstrip().upper().startswith(("DELETE", "DROP", "UPDATE"))
    conn = chinook.connect()
    try:
        count = conn.execute("SELECT COUNT(*) FROM Customer").fetchone()[0]
    finally:
        conn.close()
    assert count == 59


def test_the_service_survives_garbage_requests(live):
    service = live()
    for payload in (b"\x00\xff\xfe", b"{", b'{"question": 5}', b"[]", b"null"):
        response = httpx.post(
            service.url + "/v1/ask",
            content=payload,
            headers={"Content-Type": "application/json"},
            timeout=15,
        )
        assert response.status_code in (400, 422)
        assert response.json()["code"] in ("bad_request", "invalid_request")
        assert response.json()["request_id"] == response.headers["x-request-id"]
    assert service.ask().status_code == 200
    assert service.ops.limiter.in_flight == 0

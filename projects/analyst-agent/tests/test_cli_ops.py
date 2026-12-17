from __future__ import annotations

import json
import os
from datetime import UTC, datetime, timedelta

import pytest
from conftest import CHINOOK
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from analystagent import cli
from analystagent.ops import logs
from analystagent.ops.tools import CheckResult
from analystagent.store import RunStore

runner = CliRunner()
PREFIXES = ("ANALYST_", "LLM_", "GROQ_", "OPENAI_")
PRICING = "models:\n  test-model:\n    input_per_million: 1.0\n    output_per_million: 2.0\n"


@pytest.fixture(autouse=True)
def isolated(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    for name in list(os.environ):
        if name.startswith(PREFIXES) or name == "PORT":
            monkeypatch.delenv(name, raising=False)
    yield
    logs.clear_secrets()
    logs.unconfigure_logging()


@pytest.fixture
def configured(monkeypatch):
    monkeypatch.setenv("LLM_PROVIDER", "ollama")
    monkeypatch.setenv("LLM_MODEL", "test-model")


@pytest.fixture
def captured(monkeypatch):
    import uvicorn

    box: dict = {}

    def fake_run(app, **kw):
        box.update(app=app, **kw)
        hook = box.get("hook")
        if hook is not None:
            hook(app)

    monkeypatch.setattr(uvicorn, "run", fake_run)
    return box


def invoke(*args):
    return runner.invoke(cli.app, list(args))


def seed_store(path, runs=3, age_days=0):
    store = RunStore(path)
    stamp = (datetime.now(UTC) - timedelta(days=age_days)).isoformat(timespec="seconds")
    for index in range(runs):
        run_id = store.create_run(f"q{index}", "en", "agent", {"model": "test-model"})
        store._conn.execute("UPDATE runs SET created_at = ? WHERE id = ?", (stamp, run_id))
        store._conn.commit()
        store.finish_run(
            run_id,
            status="answered",
            confidence="high",
            prompt_tokens=100,
            completion_tokens=20,
            cost_usd=0.5,
            cost_known=True,
            wall_s=1.5,
        )
        store.add_step(run_id, "tool", tool="run_sql")
    store.close()


def test_help_lists_the_operations_commands():
    output = invoke("--help").output
    for command in ("usage", "prune", "smoke", "loadtest", "stub-llm"):
        assert command in output


def test_usage_requires_an_existing_store():
    result = invoke("usage", "--store", "missing.db")
    assert result.exit_code == 2 and "database not found" in result.output


def test_usage_prints_a_readable_summary(tmp_path):
    seed_store(tmp_path / "runs.db")
    result = invoke("usage", "--store", str(tmp_path / "runs.db"), "--days", "3")
    assert result.exit_code == 0, result.output
    assert "runs       : 3" in result.output and "1.500000" in result.output
    assert "test-model" in result.output and "answered" in result.output
    assert "no configured price" not in result.output


def test_usage_flags_runs_without_a_price(tmp_path):
    store = RunStore(tmp_path / "runs.db")
    run_id = store.create_run("q", "en", "agent", {"model": "x"})
    store.finish_run(run_id, status="answered", prompt_tokens=1, completion_tokens=1)
    store.close()
    result = invoke("usage", "--store", str(tmp_path / "runs.db"))
    assert "1 run(s) had no configured price" in result.output


def test_usage_can_emit_json(tmp_path):
    seed_store(tmp_path / "runs.db", runs=2)
    result = invoke("usage", "--store", str(tmp_path / "runs.db"), "--json")
    report = json.loads(result.stdout)
    assert report["totals"]["runs"] == 2 and report["window_days"] == 7


@pytest.mark.parametrize("days", ["0", "91"])
def test_usage_validates_the_window(tmp_path, days):
    seed_store(tmp_path / "runs.db", runs=1)
    result = invoke("usage", "--store", str(tmp_path / "runs.db"), "--days", days)
    assert result.exit_code == 2


def test_prune_removes_only_old_runs(tmp_path):
    path = tmp_path / "runs.db"
    seed_store(path, runs=2, age_days=60)
    seed_store(path, runs=1, age_days=1)
    result = invoke("prune", "--older-than-days", "30", "--store", str(path))
    assert result.exit_code == 0 and "removed 2 run(s) and 2 step(s)" in result.output
    store = RunStore(path)
    assert len(store.list_runs()) == 1
    store.close()


def test_prune_validates_its_arguments(tmp_path):
    assert invoke("prune", "--older-than-days", "0", "--store", "x.db").exit_code == 2
    result = invoke("prune", "--older-than-days", "5", "--store", "missing.db")
    assert result.exit_code == 2 and "database not found" in result.output


def test_smoke_reports_each_check_and_the_verdict(monkeypatch):
    from analystagent.ops import tools

    seen = {}

    def fake(url, api_key, metrics_token, question, timeout):
        seen.update(url=url, api_key=api_key, metrics_token=metrics_token, question=question)
        return [
            CheckResult("healthz", True, "http 200"),
            CheckResult("metrics", True, "disabled", skipped=True),
        ]

    monkeypatch.setattr(tools, "run_smoke", fake)
    monkeypatch.setenv("ANALYST_API_KEY", "env-key-12345")
    result = invoke("smoke", "--url", "http://svc:9", "--question", "How many?")
    assert result.exit_code == 0 and "SMOKE PASSED" in result.output
    assert "[PASS] healthz - http 200" in result.output and "[SKIP] metrics" in result.output
    assert seen == {
        "url": "http://svc:9",
        "api_key": "env-key-12345",
        "metrics_token": None,
        "question": "How many?",
    }


def test_smoke_exits_non_zero_on_any_failure(monkeypatch):
    from analystagent.ops import tools

    monkeypatch.setattr(
        tools,
        "run_smoke",
        lambda *a, **k: [CheckResult("healthz", True), CheckResult("readyz", False, "http 503")],
    )
    result = invoke("smoke")
    assert result.exit_code == 1
    assert "[FAIL] readyz - http 503" in result.output and "SMOKE FAILED" in result.output


def test_smoke_against_nothing_fails_without_a_traceback():
    result = invoke("smoke", "--url", "http://127.0.0.1:9", "--timeout", "2")
    assert result.exit_code == 1 and "SMOKE FAILED" in result.output
    assert result.exception is None or isinstance(result.exception, SystemExit)


def test_loadtest_passes_arguments_and_writes_the_summary(monkeypatch, tmp_path):
    from analystagent.ops import tools

    seen = {}

    def fake(url, texts, total, concurrency, api_key):
        seen.update(url=url, total=total, concurrency=concurrency, api_key=api_key, n=len(texts))
        return {"target": url, "total_requests": total}

    monkeypatch.setattr(tools, "run_loadtest", fake)
    out = tmp_path / "reports" / "load.json"
    result = invoke(
        "loadtest",
        "--url",
        "http://svc",
        "--requests",
        "7",
        "--concurrency",
        "3",
        "--api-key",
        "k-key-12345",
        "--out",
        str(out),
    )
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout) == {"target": "http://svc", "total_requests": 7}
    assert json.loads(out.read_text()) == {"target": "http://svc", "total_requests": 7}
    assert seen["total"] == 7 and seen["concurrency"] == 3 and seen["api_key"] == "k-key-12345"
    assert seen["n"] > 10
    assert "measure service overhead" in result.output


def test_loadtest_rejects_invalid_counts():
    assert invoke("loadtest", "--requests", "0").exit_code == 2
    assert invoke("loadtest", "--concurrency", "0").exit_code == 2


def test_stub_llm_starts_serves_and_stops_cleanly(monkeypatch):
    from analystagent.ops import stub_llm

    events = {}

    class FakeServer:
        base_url = "http://127.0.0.1:9100/v1"

        def __init__(self, items, host, port, latency_ms, error_rate):
            events.update(
                items=len(items), host=host, port=port, latency=latency_ms, rate=error_rate
            )

        def serve_forever(self):
            raise KeyboardInterrupt

        def stop(self):
            events["stopped"] = True

    monkeypatch.setattr(stub_llm, "StubLLMServer", FakeServer)
    result = invoke("stub-llm", "--port", "9555", "--latency-ms", "25", "--error-rate", "0.2")
    assert result.exit_code == 0 and "not a real model" in result.output
    assert "stopped" in result.output
    assert events["port"] == 9555 and events["latency"] == 25 and events["rate"] == 0.2
    assert events["stopped"] is True and events["items"] == 50


def test_stub_llm_validates_its_arguments():
    assert invoke("stub-llm", "--error-rate", "2").exit_code == 2
    assert invoke("stub-llm", "--latency-ms", "-1").exit_code == 2


def test_serve_defaults_to_the_port_environment_variable(configured, captured, monkeypatch):
    monkeypatch.setenv("PORT", "8765")
    result = invoke("serve", "--db", str(CHINOOK), "--store", "s.db")
    assert result.exit_code == 0, result.output
    assert captured["port"] == 8765 and captured["access_log"] is False
    assert captured["proxy_headers"] is False and captured["log_config"] is None


def test_an_explicit_port_beats_the_environment(configured, captured, monkeypatch):
    monkeypatch.setenv("PORT", "8765")
    invoke("serve", "--port", "9001", "--db", str(CHINOOK), "--store", "s.db")
    assert captured["port"] == 9001


def test_serve_uses_8000_when_nothing_is_set(configured, captured):
    invoke("serve", "--db", str(CHINOOK), "--store", "s.db")
    assert captured["port"] == 8000


def test_an_invalid_port_variable_is_a_clean_error(configured, captured, monkeypatch):
    monkeypatch.setenv("PORT", "not-a-number")
    result = invoke("serve", "--db", str(CHINOOK), "--store", "s.db")
    assert result.exit_code == 2 and "PORT must be an integer" in result.output
    assert "app" not in captured


@pytest.mark.parametrize(
    ("env", "needle"),
    [
        ({"ANALYST_ENV": "staging"}, "ANALYST_ENV must be one of"),
        ({"ANALYST_ENV": "production"}, "requires ANALYST_API_KEY"),
        ({"ANALYST_ENV": "demo"}, "requires at least one daily cap"),
        (
            {
                "ANALYST_ENV": "demo",
                "ANALYST_DAILY_MAX_RUNS": "5",
                "ANALYST_RATE_LIMIT_PER_MIN": "0",
            },
            "RATE_LIMIT_PER_MIN",
        ),
        ({"ANALYST_RATE_LIMIT_PER_MIN": "many"}, "must be an integer"),
        ({"ANALYST_DAILY_BUDGET_USD": "5"}, "needs a pricing file"),
        ({"ANALYST_PRICING_FILE": "missing.yaml"}, "cannot read pricing file"),
        ({"ANALYST_LOG_FORMAT": "xml"}, "ANALYST_LOG_FORMAT"),
        ({"ANALYST_METRICS_TOKEN": "short"}, "at least 8 characters"),
    ],
)
def test_invalid_operations_configuration_stops_startup(
    configured, captured, monkeypatch, env, needle
):
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    result = invoke("serve", "--db", str(CHINOOK), "--store", "s.db")
    assert result.exit_code == 2 and needle in result.output
    assert "app" not in captured


def test_non_dev_environments_refuse_to_start_without_a_model(captured, monkeypatch):
    monkeypatch.setenv("ANALYST_ENV", "production")
    monkeypatch.setenv("ANALYST_API_KEY", "prod-key-12345")
    result = invoke("serve", "--db", str(CHINOOK), "--store", "s.db")
    assert result.exit_code == 2 and "LLM_MODEL" in result.output and "app" not in captured


def test_a_demo_instance_starts_with_caps_and_serves_its_status(configured, captured, monkeypatch):
    monkeypatch.setenv("ANALYST_ENV", "demo")
    monkeypatch.setenv("ANALYST_DAILY_MAX_RUNS", "5")
    result = invoke("serve", "--db", str(CHINOOK), "--store", "s.db")
    assert result.exit_code == 0, result.output
    client = TestClient(captured["app"])
    status = client.get("/v1/demo/status").json()
    assert status["env"] == "demo" and status["daily_runs_remaining"] == 5
    assert status["max_question_chars"] == 300 and status["rate_limit_per_min"] == 6
    assert client.get("/healthz").json()["auth_required"] is False
    assert client.get("/v1/usage").status_code == 403


def test_a_production_instance_hides_docs_and_requires_the_key(configured, captured, monkeypatch):
    monkeypatch.setenv("ANALYST_ENV", "production")
    monkeypatch.setenv("ANALYST_API_KEY", "prod-key-12345")
    result = invoke("serve", "--db", str(CHINOOK), "--store", "s.db")
    assert result.exit_code == 0, result.output
    client = TestClient(captured["app"])
    assert client.get("/docs").status_code == 404
    assert client.post("/v1/ask", json={"question": "q"}).status_code == 401
    assert client.get("/healthz").json()["env"] == "production"


def test_serve_loads_the_pricing_file_for_usage_reports(
    configured, captured, monkeypatch, tmp_path
):
    (tmp_path / "pricing.yaml").write_text(PRICING)
    monkeypatch.setenv("ANALYST_PRICING_FILE", "pricing.yaml")
    monkeypatch.setenv("ANALYST_API_KEY", "dev-key-12345")
    monkeypatch.setenv("ANALYST_DAILY_BUDGET_USD", "2")
    reports = []
    captured["hook"] = lambda app: reports.append(
        TestClient(app).get("/v1/usage", headers={"X-API-Key": "dev-key-12345"}).json()
    )
    result = invoke("serve", "--db", str(CHINOOK), "--store", "s.db")
    assert result.exit_code == 0, result.output
    report = reports[0]
    assert report["pricing_models"] == ["test-model"] and report["today"]["max_usd"] == 2.0


def test_serve_warns_when_prices_are_missing(configured, captured):
    result = invoke("serve", "--db", str(CHINOOK), "--store", "s.db")
    assert result.exit_code == 0 and "no pricing file" in result.output


def test_serve_prunes_old_runs_when_retention_is_set(configured, captured, monkeypatch, tmp_path):
    path = tmp_path / "s.db"
    seed_store(path, runs=2, age_days=90)
    seed_store(path, runs=1, age_days=0)
    monkeypatch.setenv("ANALYST_RETENTION_DAYS", "30")
    result = invoke("serve", "--db", str(CHINOOK), "--store", str(path))
    assert result.exit_code == 0, result.output
    store = RunStore(path)
    assert len(store.list_runs()) == 1
    store.close()


def test_serve_registers_secrets_for_log_redaction(configured, captured, monkeypatch):
    monkeypatch.setenv("ANALYST_API_KEY", "prod-key-12345")
    monkeypatch.setenv("ANALYST_METRICS_TOKEN", "scrape-secret-1")
    invoke("serve", "--db", str(CHINOOK), "--store", "s.db")
    cleaned = logs.redact("calling with prod-key-12345 and scrape-secret-1")
    assert "prod-key-12345" not in cleaned and "scrape-secret-1" not in cleaned


def test_a_fallback_model_is_wired_into_the_app(configured, captured, monkeypatch):
    monkeypatch.setenv("LLM_FALLBACK_MODEL", "backup-model")
    result = invoke("serve", "--db", str(CHINOOK), "--store", "s.db")
    assert result.exit_code == 0, result.output
    client = TestClient(captured["app"])
    assert client.get("/v1/demo/status").json()["llm_available"] is True


def test_a_fallback_provider_needs_a_model(configured, captured, monkeypatch):
    monkeypatch.setenv("LLM_FALLBACK_PROVIDER", "ollama")
    result = invoke("serve", "--db", str(CHINOOK), "--store", "s.db")
    assert result.exit_code == 2 and "LLM_FALLBACK_MODEL" in result.output


def test_an_unconfigured_fallback_stops_production_but_not_dev(captured, monkeypatch):
    monkeypatch.setenv("LLM_PROVIDER", "groq")
    monkeypatch.setenv("LLM_MODEL", "primary-model")
    monkeypatch.setenv("GROQ_API_KEY", "gsk_primarykey123")
    monkeypatch.setenv("LLM_FALLBACK_PROVIDER", "openai")
    monkeypatch.setenv("LLM_FALLBACK_MODEL", "fallback-model")
    assert invoke("serve", "--db", str(CHINOOK), "--store", "d.db").exit_code == 0
    monkeypatch.setenv("ANALYST_ENV", "production")
    monkeypatch.setenv("ANALYST_API_KEY", "prod-key-12345")
    result = invoke("serve", "--db", str(CHINOOK), "--store", "p.db")
    assert result.exit_code == 2 and "fallback model" in result.output


def test_serve_registers_every_named_key_for_log_redaction(configured, captured, monkeypatch):
    monkeypatch.setenv("ANALYST_API_KEYS", "web=web-secret-12345,reports=reports-secret-12345")
    result = invoke("serve", "--db", str(CHINOOK), "--store", "s.db")
    assert result.exit_code == 0, result.output
    cleaned = logs.redact("web-secret-12345 and reports-secret-12345")
    assert "web-secret-12345" not in cleaned and "reports-secret-12345" not in cleaned


def test_serve_accepts_named_keys_in_production(configured, captured, monkeypatch):
    monkeypatch.setenv("ANALYST_ENV", "production")
    monkeypatch.setenv("ANALYST_API_KEYS", "web=web-secret-12345")
    monkeypatch.setenv("LLM_FALLBACK_MODEL", "backup-model")
    monkeypatch.setenv("ANALYST_DAILY_MAX_RUNS", "100")
    result = invoke("serve", "--db", str(CHINOOK), "--store", "s.db")
    assert result.exit_code == 0, result.output
    assert captured["app"] is not None


def test_serve_rejects_a_malformed_named_key_list(configured, captured, monkeypatch):
    monkeypatch.setenv("ANALYST_API_KEYS", "no-equals-sign")
    result = invoke("serve", "--db", str(CHINOOK), "--store", "s.db")
    assert result.exit_code == 2 and "name=key" in result.output


def test_serve_does_not_store_text_when_switched_off(configured, captured, monkeypatch, tmp_path):
    monkeypatch.setenv("ANALYST_STORE_TEXT", "0")
    path = tmp_path / "private.db"
    result = invoke("serve", "--db", str(CHINOOK), "--store", str(path))
    assert result.exit_code == 0, result.output
    assert captured["app"].state.pruner is None
    assert "not stored" in result.output


def test_the_text_switch_also_governs_the_ask_command(monkeypatch, tmp_path):
    monkeypatch.setenv("ANALYST_STORE_TEXT", "0")
    store = cli._open_store(tmp_path / "ask.db")
    assert store.store_text is False
    store.close()


def test_an_invalid_text_switch_stops_the_ask_command(monkeypatch, tmp_path):
    monkeypatch.setenv("ANALYST_STORE_TEXT", "maybe")
    with pytest.raises(cli.typer.Exit):
        cli._open_store(tmp_path / "ask.db")

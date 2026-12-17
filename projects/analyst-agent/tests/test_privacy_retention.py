from __future__ import annotations

import sqlite3
import threading
import time
from datetime import UTC, datetime, timedelta

import pytest
from conftest import final, run_sql
from fastapi.testclient import TestClient

from analystagent.api import create_app
from analystagent.config import ConfigError
from analystagent.llm.scripted import ScriptedClient
from analystagent.ops.context import OpsContext
from analystagent.ops.retention import RetentionPruner
from analystagent.ops.settings import OpsSettings, store_text_enabled
from analystagent.store import NOT_STORED, SCHEMA_VERSION, RunStore

COUNT = "SELECT COUNT(*) FROM Customer WHERE Country = 'Brazil'"
MARKER = "ZEBRA-MARKER-731"
QUESTION = f"How many customers are in Brazil? {MARKER}"
ANSWER = "There are 5 customers in Brazil."
KEY = "admin-key-0123456"


def scripted():
    return [run_sql(COUNT), final(ANSWER, COUNT)]


def build(chinook, **settings):
    base = {"api_key": KEY, "store_text": False}
    base.update(settings)
    config = OpsSettings(**base)
    store = RunStore(store_text=config.store_text)
    ops = OpsContext.build(config, store=store)
    app = create_app(
        chinook, lambda: ScriptedClient(scripted()), store, ops=ops, run_meta={"model": "m"}
    )
    return app, store


def dump(store: RunStore) -> str:
    return "\n".join(store._conn.iterdump())


def seed(store: RunStore, count: int, age_days: int) -> None:
    stamp = (datetime.now(UTC) - timedelta(days=age_days)).isoformat(timespec="seconds")
    for index in range(count):
        run_id = store.create_run(f"q{index}", "en", "agent")
        store.add_step(run_id, "tool", tool="run_sql", args={"sql": "SELECT 1"}, result="1")
        with store._lock:
            store._conn.execute("UPDATE runs SET created_at = ? WHERE id = ?", (stamp, run_id))
            store._conn.commit()


def test_text_is_stored_by_default():
    store = RunStore()
    run_id = store.create_run("hello there", "en", "agent")
    store.add_step(run_id, "tool", tool="run_sql", args={"sql": "SELECT 1"}, result="row")
    store.finish_run(run_id, status="answered", answer="an answer", cited_sql="SELECT 1")
    record = store.get_run(run_id)
    step = store.steps_for(run_id)[0]
    assert record["question"] == "hello there" and record["answer"] == "an answer"
    assert record["cited_sql"] == "SELECT 1"
    assert "SELECT 1" in step["args_json"] and step["result_preview"] == "row"


def test_disabling_text_storage_keeps_no_question_answer_sql_or_results():
    store = RunStore(store_text=False)
    run_id = store.create_run("a secret question", "en", "agent")
    store.add_step(run_id, "tool", tool="run_sql", args={"sql": "SELECT 'x'"}, result="row 42")
    store.finish_run(
        run_id,
        status="answered",
        answer="secret answer",
        cited_sql="SELECT 'x'",
        prompt_tokens=11,
        completion_tokens=7,
        steps=2,
    )
    record = store.get_run(run_id)
    step = store.steps_for(run_id)[0]
    assert record["question"] == f"{NOT_STORED} chars=17"
    assert record["answer"] == NOT_STORED and record["cited_sql"] == NOT_STORED
    assert step["args_json"] is None and step["result_preview"] is None
    for secret in ("secret", "SELECT", "row 42"):
        assert secret not in dump(store)


def test_disabling_text_storage_keeps_the_numbers_operators_need():
    store = RunStore(store_text=False)
    run_id = store.create_run("q", "ar", "agent", {"provider": "gemini", "model": "m"})
    store.add_step(
        run_id,
        "tool",
        tool="run_sql",
        ok=True,
        latency_s=0.25,
        prompt_tokens=5,
        completion_tokens=2,
    )
    store.finish_run(
        run_id, status="answered", grounded=True, confidence="high", cost_usd=0.5, cost_known=True
    )
    record = store.get_run(run_id)
    step = store.steps_for(run_id)[0]
    assert (record["status"], record["grounded"], record["confidence"]) == ("answered", 1, "high")
    assert record["cost_usd"] == 0.5 and record["model"] == "m" and record["language"] == "ar"
    assert (step["tool"], step["ok"], step["latency_s"], step["prompt_tokens"]) == (
        "run_sql",
        1,
        0.25,
        5,
    )


def test_a_missing_answer_stays_null_when_text_is_not_stored():
    store = RunStore(store_text=False)
    run_id = store.create_run("q", "en", "agent")
    store.finish_run(run_id, status="error", answer=None)
    assert store.get_run(run_id)["answer"] is None


def test_the_service_stores_no_text_but_still_answers_the_caller(chinook):
    app, store = build(chinook)
    response = TestClient(app).post(
        "/v1/ask", json={"question": QUESTION}, headers={"X-API-Key": KEY}
    )
    body = response.json()
    assert response.status_code == 200 and body["answer"] == ANSWER and body["sql"] == COUNT
    assert MARKER not in dump(store) and COUNT not in dump(store) and ANSWER not in dump(store)
    record = store.list_runs()[0]
    assert record["status"] == "answered" and record["prompt_tokens"] is not None


def test_the_admin_run_view_exposes_no_text_when_it_is_not_stored(chinook):
    app, store = build(chinook)
    client = TestClient(app)
    client.post("/v1/ask", json={"question": QUESTION}, headers={"X-API-Key": KEY})
    run_id = store.list_runs()[0]["id"]
    view = client.get(f"/v1/runs/{run_id}", headers={"X-API-Key": KEY}).text
    assert MARKER not in view and COUNT not in view


def test_the_trace_in_the_response_is_redacted_when_text_is_not_stored(chinook):
    app, _ = build(chinook)
    response = TestClient(app).post(
        "/v1/ask", json={"question": QUESTION, "include_trace": True}, headers={"X-API-Key": KEY}
    )
    assert response.status_code == 200 and MARKER not in response.text.replace(
        response.json()["answer"], ""
    )
    assert COUNT not in str(response.json()["trace"])


def test_logs_never_contain_the_question_text(chinook, caplog):
    app, _ = build(chinook, store_text=True)
    with caplog.at_level("DEBUG"):
        TestClient(app).post("/v1/ask", json={"question": QUESTION}, headers={"X-API-Key": KEY})
    joined = "\n".join(f"{r.getMessage()} {r.__dict__}" for r in caplog.records)
    assert MARKER not in joined


@pytest.mark.parametrize("raw, expected", [(None, True), ("1", True), ("0", False), ("off", False)])
def test_the_text_switch_is_read_from_the_environment(raw, expected):
    environ = {} if raw is None else {"ANALYST_STORE_TEXT": raw}
    assert store_text_enabled(environ) is expected
    assert OpsSettings.from_env(environ).store_text is expected


def test_an_invalid_text_switch_is_a_configuration_error():
    with pytest.raises(ConfigError, match="ANALYST_STORE_TEXT"):
        OpsSettings.from_env({"ANALYST_STORE_TEXT": "maybe"})


def test_turning_text_off_is_announced_at_startup():
    assert any("not stored" in note for note in OpsSettings(store_text=False).warnings())
    assert not any("not stored" in note for note in OpsSettings().warnings())


def test_a_version_two_database_is_upgraded_in_place(tmp_path):
    path = tmp_path / "old.db"
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE runs (id INTEGER PRIMARY KEY AUTOINCREMENT, created_at TEXT NOT NULL,
            finished_at TEXT, question TEXT NOT NULL, language TEXT, mode TEXT, provider TEXT,
            model TEXT, status TEXT, stop_reason TEXT, answer TEXT, cited_sql TEXT,
            grounded INTEGER, confidence TEXT, steps INTEGER, prompt_tokens INTEGER,
            completion_tokens INTEGER, security_blocks INTEGER, query_errors INTEGER,
            grounding_rejections INTEGER, wall_s REAL, meta_json TEXT, cost_usd REAL,
            cost_known INTEGER, request_id TEXT, client_hash TEXT, fallback_used INTEGER);
        CREATE TABLE steps (id INTEGER PRIMARY KEY AUTOINCREMENT, run_id INTEGER NOT NULL,
            idx INTEGER NOT NULL, kind TEXT NOT NULL, tool TEXT, args_json TEXT,
            result_preview TEXT, ok INTEGER, security_block INTEGER, latency_s REAL,
            prompt_tokens INTEGER, completion_tokens INTEGER);
        INSERT INTO runs (created_at, question) VALUES ('2026-01-01T00:00:00+00:00', 'old run');
        PRAGMA user_version = 2;
        """
    )
    conn.commit()
    conn.close()
    with RunStore(path) as store:
        assert store.schema_version == SCHEMA_VERSION == 3
        assert store.get_run(1)["question"] == "old run" and store.get_run(1)["key_name"] is None
        store.annotate_run(1, key_name="web")
        assert store.get_run(1)["key_name"] == "web"
        assert store.usage_report(days=3650)["by_key"] == [
            {"key": "web", "runs": 1, "tokens": 0, "cost_usd": 0.0, "unknown_cost_runs": 1}
        ]


def test_runs_without_a_key_are_reported_as_unattributed():
    store = RunStore()
    store.create_run("q", "en", "agent")
    assert [row["key"] for row in store.usage_report()["by_key"]] == ["unattributed"]


def test_the_pruner_removes_only_runs_older_than_the_window():
    store = RunStore()
    seed(store, 3, age_days=40)
    seed(store, 2, age_days=1)
    result = RetentionPruner(store, 30).run_once()
    assert result == {"runs": 3, "steps": 3}
    assert len(store.list_runs()) == 2


def test_the_pruner_survives_a_failing_store_and_counts_the_failure():
    store = RunStore()
    pruner = RetentionPruner(store, 30)
    store.close()
    assert pruner.run_once() is None and pruner.failures == 1


def test_the_pruner_rejects_nonsense_settings():
    with pytest.raises(ValueError):
        RetentionPruner(RunStore(), 0)
    with pytest.raises(ValueError):
        RetentionPruner(RunStore(), 30, interval_s=0)


def test_the_pruner_runs_at_start_and_then_on_every_interval():
    store = RunStore()
    seen: list[dict[str, int]] = []
    enough = threading.Event()

    def record(result: dict[str, int]) -> None:
        seen.append(result)
        if len(seen) >= 3:
            enough.set()

    pruner = RetentionPruner(store, 30, interval_s=0.02, on_result=record)
    pruner.start()
    assert enough.wait(5) and pruner.running
    pruner.stop()
    assert not pruner.running


def test_starting_twice_does_not_create_a_second_thread():
    pruner = RetentionPruner(RunStore(), 30, interval_s=60)
    pruner.start()
    first = pruner._thread
    pruner.start()
    assert pruner._thread is first
    pruner.stop()


def test_stop_is_prompt_even_with_a_long_interval():
    pruner = RetentionPruner(RunStore(), 30, interval_s=3600)
    pruner.start()
    began = time.perf_counter()
    pruner.stop()
    assert time.perf_counter() - began < 3 and not pruner.running


def test_the_service_prunes_old_runs_on_startup_and_stops_the_pruner_on_shutdown(chinook):
    app, store = build(chinook, retention_days=30)
    seed(store, 2, age_days=90)
    seed(store, 1, age_days=0)
    with TestClient(app):
        deadline = time.time() + 5
        while len(store.list_runs()) != 1 and time.time() < deadline:
            time.sleep(0.02)
        assert len(store.list_runs()) == 1 and app.state.pruner.running
    assert not app.state.pruner.running


def test_no_pruner_exists_when_retention_is_off(chinook):
    app, _ = build(chinook, retention_days=0)
    assert app.state.pruner is None
    with TestClient(app) as client:
        assert client.get("/healthz").status_code == 200

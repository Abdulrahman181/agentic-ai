from __future__ import annotations

import sqlite3
from datetime import UTC, datetime, timedelta

import pytest

from analystagent.store import (
    NEW_RUN_COLUMNS,
    SCHEMA_VERSION,
    RunStore,
    StoreError,
    day_start_iso,
    percentile,
    seconds_until_next_day,
)

V1_SCHEMA = """
CREATE TABLE runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT, created_at TEXT NOT NULL, finished_at TEXT,
    question TEXT NOT NULL, language TEXT, mode TEXT, provider TEXT, model TEXT, status TEXT,
    stop_reason TEXT, answer TEXT, cited_sql TEXT, grounded INTEGER, confidence TEXT,
    steps INTEGER, prompt_tokens INTEGER, completion_tokens INTEGER, security_blocks INTEGER,
    query_errors INTEGER, grounding_rejections INTEGER, wall_s REAL, meta_json TEXT
);
CREATE TABLE steps (
    id INTEGER PRIMARY KEY AUTOINCREMENT, run_id INTEGER NOT NULL REFERENCES runs(id),
    idx INTEGER NOT NULL, kind TEXT NOT NULL, tool TEXT, args_json TEXT, result_preview TEXT,
    ok INTEGER, security_block INTEGER, latency_s REAL, prompt_tokens INTEGER,
    completion_tokens INTEGER
);
CREATE INDEX idx_steps_run ON steps(run_id, idx);
"""


def make_v1_db(path):
    conn = sqlite3.connect(path)
    conn.executescript(V1_SCHEMA)
    conn.execute(
        "INSERT INTO runs (created_at, question, language, mode, model, status, answer, "
        "prompt_tokens, completion_tokens, wall_s) VALUES "
        "('2026-01-05T10:00:00+00:00', 'old question', 'en', 'agent', 'm', 'answered', "
        "'old answer', 100, 20, 1.5)"
    )
    conn.execute(
        "INSERT INTO steps (run_id, idx, kind, tool) VALUES (1, 0, 'tool', 'run_sql'), "
        "(1, 1, 'tool', 'final_answer')"
    )
    conn.commit()
    conn.close()


def columns(path, table="runs"):
    conn = sqlite3.connect(path)
    try:
        return {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
    finally:
        conn.close()


def test_v1_database_is_migrated_in_place_without_losing_data(tmp_path):
    path = tmp_path / "old.db"
    make_v1_db(path)
    assert not set(NEW_RUN_COLUMNS) & columns(path)
    with RunStore(path) as store:
        assert store.schema_version == SCHEMA_VERSION
        run = store.get_run(1)
        assert run["question"] == "old question" and run["answer"] == "old answer"
        assert run["prompt_tokens"] == 100 and run["cost_usd"] is None
        assert [s["tool"] for s in store.steps_for(1)] == ["run_sql", "final_answer"]
    assert set(NEW_RUN_COLUMNS) <= columns(path)


def test_migration_is_idempotent(tmp_path):
    path = tmp_path / "old.db"
    make_v1_db(path)
    for _ in range(3):
        with RunStore(path) as store:
            assert store.schema_version == SCHEMA_VERSION
            assert len(store.list_runs()) == 1


def test_new_steps_continue_the_index_after_a_restart(tmp_path):
    path = tmp_path / "old.db"
    make_v1_db(path)
    with RunStore(path) as store:
        store.add_step(1, "tool", tool="late")
        assert [s["idx"] for s in store.steps_for(1)] == [0, 1, 2]


def test_fresh_databases_get_the_current_schema_version(tmp_path):
    with RunStore(tmp_path / "new.db") as store:
        assert store.schema_version == SCHEMA_VERSION
    assert set(NEW_RUN_COLUMNS) <= columns(tmp_path / "new.db")


def test_databases_from_a_newer_build_are_refused(tmp_path):
    path = tmp_path / "future.db"
    conn = sqlite3.connect(path)
    conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION + 5}")
    conn.commit()
    conn.close()
    with pytest.raises(StoreError, match="newer"):
        RunStore(path)


def test_file_stores_use_wal_and_a_busy_timeout(tmp_path):
    with RunStore(tmp_path / "wal.db") as store:
        mode = store._conn.execute("PRAGMA journal_mode").fetchone()[0]
        timeout = store._conn.execute("PRAGMA busy_timeout").fetchone()[0]
    assert mode == "wal" and timeout >= 1000


def test_memory_store_works_without_wal():
    with RunStore() as store:
        assert store.schema_version == SCHEMA_VERSION


def test_step_counters_do_not_leak_after_a_run_finishes():
    store = RunStore()
    run_id = store.create_run("q", "en", "agent", {})
    store.add_step(run_id, "llm")
    assert run_id in store._counters
    store.finish_run(run_id, status="answered")
    assert run_id not in store._counters
    store.add_step(run_id, "late")
    assert [s["idx"] for s in store.steps_for(run_id)] == [0, 1]


def test_finish_run_accepts_the_new_cost_fields():
    store = RunStore()
    run_id = store.create_run("q", "en", "agent", {})
    store.finish_run(run_id, status="answered", cost_usd=0.25, cost_known=True, fallback_used=False)
    run = store.get_run(run_id)
    assert run["cost_usd"] == 0.25 and run["cost_known"] == 1 and run["fallback_used"] == 0


def test_annotate_run_updates_only_allowed_fields():
    store = RunStore()
    run_id = store.create_run("q", "en", "agent", {})
    store.annotate_run(run_id, request_id="req-1", client_hash="abc", fallback_used=True)
    run = store.get_run(run_id)
    assert run["request_id"] == "req-1" and run["client_hash"] == "abc"
    assert run["fallback_used"] == 1 and run["status"] is None
    with pytest.raises(ValueError, match="unknown annotation"):
        store.annotate_run(run_id, answer="x")
    store.annotate_run(run_id)


def test_check_writable_reports_health():
    store = RunStore()
    assert store.check_writable() is True
    store._conn.close()
    assert store.check_writable() is False


def seed(store, created_at, **fields):
    run_id = store.create_run("q", "en", "agent", {"model": fields.pop("model", "m1")})
    store._conn.execute("UPDATE runs SET created_at = ? WHERE id = ?", (created_at, run_id))
    store._conn.commit()
    store.finish_run(run_id, **fields)
    return run_id


NOW = datetime(2026, 6, 10, 15, 0, tzinfo=UTC)


def test_usage_since_sums_runs_tokens_and_cost():
    store = RunStore()
    seed(store, "2026-06-10T01:00:00+00:00", prompt_tokens=100, completion_tokens=10, cost_usd=0.5)
    seed(store, "2026-06-10T02:00:00+00:00", prompt_tokens=50, completion_tokens=5, cost_usd=0.25)
    seed(store, "2026-06-09T23:59:00+00:00", prompt_tokens=999, completion_tokens=1, cost_usd=9)
    usage = store.usage_since(day_start_iso(NOW))
    assert usage == {
        "runs": 2,
        "tokens": 165,
        "prompt_tokens": 150,
        "completion_tokens": 15,
        "cost_usd": 0.75,
    }


def test_usage_since_on_an_empty_store_is_zero():
    assert RunStore().usage_since("2000-01-01T00:00:00+00:00")["runs"] == 0


def test_usage_report_aggregates_by_day_model_status_and_confidence():
    store = RunStore()
    seed(
        store,
        "2026-06-10T01:00:00+00:00",
        model="m1",
        status="answered",
        confidence="high",
        prompt_tokens=100,
        completion_tokens=10,
        cost_usd=0.5,
        cost_known=True,
        wall_s=1.0,
        security_blocks=2,
        grounding_rejections=1,
    )
    seed(
        store,
        "2026-06-10T02:00:00+00:00",
        model="m2",
        status="failed",
        confidence="low",
        prompt_tokens=10,
        completion_tokens=1,
        cost_known=False,
        wall_s=3.0,
    )
    seed(
        store,
        "2026-06-09T02:00:00+00:00",
        model="m1",
        status="answered",
        confidence="high",
        prompt_tokens=20,
        completion_tokens=2,
        cost_usd=0.1,
        cost_known=True,
        wall_s=2.0,
    )
    seed(store, "2026-05-01T02:00:00+00:00", model="old", status="answered")
    report = store.usage_report(2, now=NOW)
    totals = report["totals"]
    assert totals["runs"] == 3 and totals["prompt_tokens"] == 130
    assert totals["cost_usd"] == pytest.approx(0.6)
    assert totals["runs_with_unknown_cost"] == 1
    assert totals["security_blocks"] == 2 and totals["grounding_rejections"] == 1
    assert [d["day"] for d in report["by_day"]] == ["2026-06-09", "2026-06-10"]
    assert {m["model"]: m["runs"] for m in report["by_model"]} == {"m1": 2, "m2": 1}
    assert report["by_status"] == {"answered": 2, "failed": 1}
    assert report["by_confidence"] == {"high": 2, "low": 1}
    assert report["latency_s"] == {"n": 3, "p50": 2.0, "p95": 3.0, "max": 3.0}
    assert report["since"] == "2026-06-09T00:00:00+00:00"


def test_usage_report_counts_runs_without_cost_as_unknown():
    store = RunStore()
    seed(store, "2026-06-10T01:00:00+00:00", status="answered")
    report = store.usage_report(1, now=NOW)
    assert report["totals"]["runs_with_unknown_cost"] == 1
    assert report["by_model"][0]["unknown_cost_runs"] == 1


def test_usage_report_with_no_data_has_null_latency():
    report = RunStore().usage_report(7, now=NOW)
    assert report["totals"]["runs"] == 0
    assert report["latency_s"] == {"n": 0, "p50": None, "p95": None, "max": None}


def test_usage_report_validates_the_window():
    with pytest.raises(ValueError):
        RunStore().usage_report(0)


def test_prune_removes_old_runs_and_their_steps_only():
    store = RunStore()
    old = seed(store, (NOW - timedelta(days=40)).isoformat(timespec="seconds"), status="answered")
    keep = seed(store, (NOW - timedelta(days=2)).isoformat(timespec="seconds"), status="answered")
    store.add_step(old, "tool")
    store.add_step(keep, "tool")
    removed = store.prune(30, now=NOW)
    assert removed == {"runs": 1, "steps": 1}
    assert store.get_run(old) is None and store.get_run(keep) is not None
    assert len(store.steps_for(keep)) == 1
    assert store.prune(30, now=NOW) == {"runs": 0, "steps": 0}
    with pytest.raises(ValueError):
        store.prune(0)


def test_percentile_uses_nearest_rank():
    values = [1.0, 2.0, 3.0, 4.0, 5.0, 6.0, 7.0, 8.0, 9.0, 10.0]
    assert percentile(values, 0.5) == 5.0
    assert percentile(values, 0.95) == 10.0
    assert percentile(values, 0.0) == 1.0
    assert percentile([], 0.5) is None
    assert percentile([4.0], 0.99) == 4.0


def test_day_helpers_are_utc_based():
    moment = datetime(2026, 6, 10, 23, 30, 15, tzinfo=UTC)
    assert day_start_iso(moment) == "2026-06-10T00:00:00+00:00"
    assert seconds_until_next_day(moment) == 30 * 60 - 15
    midnight = datetime(2026, 6, 10, 0, 0, 0, tzinfo=UTC)
    assert seconds_until_next_day(midnight) == 86400

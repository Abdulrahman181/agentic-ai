from __future__ import annotations

import json
import math
import sqlite3
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at TEXT NOT NULL,
    finished_at TEXT,
    question TEXT NOT NULL,
    language TEXT,
    mode TEXT,
    provider TEXT,
    model TEXT,
    status TEXT,
    stop_reason TEXT,
    answer TEXT,
    cited_sql TEXT,
    grounded INTEGER,
    confidence TEXT,
    steps INTEGER,
    prompt_tokens INTEGER,
    completion_tokens INTEGER,
    security_blocks INTEGER,
    query_errors INTEGER,
    grounding_rejections INTEGER,
    wall_s REAL,
    meta_json TEXT
);
CREATE TABLE IF NOT EXISTS steps (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id INTEGER NOT NULL REFERENCES runs(id),
    idx INTEGER NOT NULL,
    kind TEXT NOT NULL,
    tool TEXT,
    args_json TEXT,
    result_preview TEXT,
    ok INTEGER,
    security_block INTEGER,
    latency_s REAL,
    prompt_tokens INTEGER,
    completion_tokens INTEGER
);
CREATE INDEX IF NOT EXISTS idx_steps_run ON steps(run_id, idx);
"""

SCHEMA_VERSION = 3
NEW_RUN_COLUMNS = {
    "cost_usd": "REAL",
    "cost_known": "INTEGER",
    "request_id": "TEXT",
    "client_hash": "TEXT",
    "fallback_used": "INTEGER",
    "key_name": "TEXT",
}
ANNOTATE_FIELDS = frozenset(NEW_RUN_COLUMNS) | {"model"}
BUSY_TIMEOUT_MS = 5000

NOT_STORED = "[not stored]"
PREVIEW_CHARS = 500
ARGS_CHARS = 2000
TEXT_RUN_FIELDS = frozenset({"answer", "cited_sql"})
RUN_FIELDS = frozenset(
    {
        "status",
        "stop_reason",
        "answer",
        "cited_sql",
        "grounded",
        "confidence",
        "steps",
        "prompt_tokens",
        "completion_tokens",
        "security_blocks",
        "query_errors",
        "grounding_rejections",
        "wall_s",
        "cost_usd",
        "cost_known",
        "fallback_used",
    }
)


class StoreError(RuntimeError):
    pass


def _clip(text: str | None, limit: int) -> str | None:
    if text is None:
        return None
    return text if len(text) <= limit else text[:limit] + "...[clipped]"


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _iso(moment: datetime) -> str:
    return moment.astimezone(UTC).isoformat(timespec="seconds")


def day_start_iso(moment: datetime | None = None) -> str:
    current = (moment or datetime.now(UTC)).astimezone(UTC)
    return _iso(current.replace(hour=0, minute=0, second=0, microsecond=0))


def seconds_until_next_day(moment: datetime | None = None) -> int:
    current = (moment or datetime.now(UTC)).astimezone(UTC)
    tomorrow = current.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1)
    return max(1, math.ceil((tomorrow - current).total_seconds()))


def percentile(values: list[float], fraction: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    rank = max(1, math.ceil(fraction * len(ordered)))
    return ordered[rank - 1]


class RunStore:
    def __init__(self, path: str | Path = ":memory:", store_text: bool = True) -> None:
        self.store_text = store_text
        in_memory = str(path) == ":memory:"
        if not in_memory:
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._lock = threading.Lock()
        self._counters: dict[int, int] = {}
        with self._lock:
            self._conn.execute(f"PRAGMA busy_timeout = {BUSY_TIMEOUT_MS}")
            if not in_memory:
                self._conn.execute("PRAGMA journal_mode = WAL")
                self._conn.execute("PRAGMA synchronous = NORMAL")
            self._conn.executescript(SCHEMA)
            self._migrate()

    def _migrate(self) -> None:
        version = int(self._conn.execute("PRAGMA user_version").fetchone()[0])
        if version > SCHEMA_VERSION:
            raise StoreError(
                f"store schema version {version} is newer than this build supports "
                f"({SCHEMA_VERSION}); upgrade analystagent."
            )
        existing = {row[1] for row in self._conn.execute("PRAGMA table_info(runs)")}
        for name, column_type in NEW_RUN_COLUMNS.items():
            if name not in existing:
                self._conn.execute(f"ALTER TABLE runs ADD COLUMN {name} {column_type}")
        self._conn.execute("CREATE INDEX IF NOT EXISTS idx_runs_created ON runs(created_at)")
        self._conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
        self._conn.commit()

    @property
    def schema_version(self) -> int:
        with self._lock:
            return int(self._conn.execute("PRAGMA user_version").fetchone()[0])

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def __enter__(self) -> RunStore:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    def __del__(self) -> None:
        try:
            self._conn.close()
        except Exception:
            pass

    def create_run(
        self, question: str, language: str, mode: str, meta: dict[str, Any] | None = None
    ) -> int:
        info = meta or {}
        saved_question = question if self.store_text else f"{NOT_STORED} chars={len(question)}"
        with self._lock:
            cursor = self._conn.execute(
                "INSERT INTO runs (created_at, question, language, mode, provider, model, "
                "meta_json) VALUES (?,?,?,?,?,?,?)",
                (
                    _now(),
                    saved_question,
                    language,
                    mode,
                    info.get("provider"),
                    info.get("model"),
                    json.dumps(info, sort_keys=True, default=str),
                ),
            )
            self._conn.commit()
            run_id = int(cursor.lastrowid or 0)
            self._counters[run_id] = 0
        return run_id

    def add_step(
        self,
        run_id: int,
        kind: str,
        tool: str | None = None,
        args: dict[str, Any] | None = None,
        result: str | None = None,
        ok: bool | None = None,
        security_block: bool = False,
        latency_s: float | None = None,
        prompt_tokens: int = 0,
        completion_tokens: int = 0,
    ) -> None:
        args_json = (
            _clip(json.dumps(args, sort_keys=True, default=str, ensure_ascii=False), ARGS_CHARS)
            if args and self.store_text
            else None
        )
        preview = _clip(result, PREVIEW_CHARS) if self.store_text else None
        with self._lock:
            if run_id in self._counters:
                idx = self._counters[run_id]
            else:
                row = self._conn.execute(
                    "SELECT COALESCE(MAX(idx) + 1, 0) FROM steps WHERE run_id = ?", (run_id,)
                ).fetchone()
                idx = int(row[0])
            self._counters[run_id] = idx + 1
            self._conn.execute(
                "INSERT INTO steps (run_id, idx, kind, tool, args_json, result_preview, ok, "
                "security_block, latency_s, prompt_tokens, completion_tokens) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (
                    run_id,
                    idx,
                    kind,
                    tool,
                    args_json,
                    preview,
                    None if ok is None else int(ok),
                    int(security_block),
                    latency_s,
                    prompt_tokens,
                    completion_tokens,
                ),
            )
            self._conn.commit()

    def finish_run(self, run_id: int, **fields: Any) -> None:
        unknown = set(fields) - RUN_FIELDS
        if unknown:
            raise ValueError(f"unknown run fields: {sorted(unknown)}")
        values = {
            key: (int(value) if isinstance(value, bool) else value) for key, value in fields.items()
        }
        if not self.store_text:
            for column in TEXT_RUN_FIELDS & set(values):
                if values[column] is not None:
                    values[column] = NOT_STORED
        assignments = ", ".join(f"{key} = ?" for key in values)
        with self._lock:
            self._conn.execute(
                f"UPDATE runs SET finished_at = ?, {assignments} WHERE id = ?",
                (_now(), *values.values(), run_id),
            )
            self._conn.commit()
            self._counters.pop(run_id, None)

    def annotate_run(self, run_id: int, **fields: Any) -> None:
        unknown = set(fields) - ANNOTATE_FIELDS
        if unknown:
            raise ValueError(f"unknown annotation fields: {sorted(unknown)}")
        if not fields:
            return
        values = {
            key: (int(value) if isinstance(value, bool) else value) for key, value in fields.items()
        }
        assignments = ", ".join(f"{key} = ?" for key in values)
        with self._lock:
            self._conn.execute(
                f"UPDATE runs SET {assignments} WHERE id = ?",
                (*values.values(), run_id),
            )
            self._conn.commit()

    def get_run(self, run_id: int) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM runs WHERE id = ?", (run_id,)).fetchone()
        return dict(row) if row else None

    def steps_for(self, run_id: int) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM steps WHERE run_id = ? ORDER BY idx", (run_id,)
            ).fetchall()
        return [dict(row) for row in rows]

    def list_runs(self, limit: int = 20) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM runs ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()
        return [dict(row) for row in rows]

    def check_writable(self) -> bool:
        with self._lock:
            try:
                self._conn.execute("BEGIN IMMEDIATE")
                self._conn.execute("ROLLBACK")
            except sqlite3.Error:
                return False
        return True

    def usage_since(self, since_iso: str) -> dict[str, Any]:
        with self._lock:
            row = self._conn.execute(
                "SELECT COUNT(*), COALESCE(SUM(prompt_tokens), 0), "
                "COALESCE(SUM(completion_tokens), 0), COALESCE(SUM(cost_usd), 0.0) "
                "FROM runs WHERE created_at >= ?",
                (since_iso,),
            ).fetchone()
        return {
            "runs": int(row[0]),
            "tokens": int(row[1]) + int(row[2]),
            "prompt_tokens": int(row[1]),
            "completion_tokens": int(row[2]),
            "cost_usd": round(float(row[3]), 8),
        }

    def usage_report(self, days: int = 7, now: datetime | None = None) -> dict[str, Any]:
        if days < 1:
            raise ValueError("days must be at least 1")
        current = (now or datetime.now(UTC)).astimezone(UTC)
        since = day_start_iso(current - timedelta(days=days - 1))
        with self._lock:
            rows = [
                dict(row)
                for row in self._conn.execute(
                    "SELECT created_at, model, status, confidence, wall_s, prompt_tokens, "
                    "completion_tokens, cost_usd, cost_known, grounding_rejections, "
                    "security_blocks, key_name FROM runs WHERE created_at >= ? ORDER BY id",
                    (since,),
                )
            ]
        totals = {
            "runs": len(rows),
            "prompt_tokens": 0,
            "completion_tokens": 0,
            "cost_usd": 0.0,
            "runs_with_unknown_cost": 0,
            "security_blocks": 0,
            "grounding_rejections": 0,
        }
        by_day: dict[str, dict[str, Any]] = {}
        by_model: dict[str, dict[str, Any]] = {}
        by_key: dict[str, dict[str, Any]] = {}
        by_status: dict[str, int] = {}
        by_confidence: dict[str, int] = {}
        latencies: list[float] = []
        for row in rows:
            prompt = int(row["prompt_tokens"] or 0)
            completion = int(row["completion_tokens"] or 0)
            cost = float(row["cost_usd"] or 0.0)
            totals["prompt_tokens"] += prompt
            totals["completion_tokens"] += completion
            totals["cost_usd"] += cost
            totals["security_blocks"] += int(row["security_blocks"] or 0)
            totals["grounding_rejections"] += int(row["grounding_rejections"] or 0)
            if row["cost_known"] != 1:
                totals["runs_with_unknown_cost"] += 1
            day = str(row["created_at"])[:10]
            model = str(row["model"] or "unknown")
            key_label = str(row["key_name"] or "unattributed")
            for bucket, key in ((by_day, day), (by_model, model), (by_key, key_label)):
                entry = bucket.setdefault(
                    key, {"runs": 0, "tokens": 0, "cost_usd": 0.0, "unknown_cost_runs": 0}
                )
                entry["runs"] += 1
                entry["tokens"] += prompt + completion
                entry["cost_usd"] += cost
                if row["cost_known"] != 1:
                    entry["unknown_cost_runs"] += 1
            status = str(row["status"] or "in_progress")
            by_status[status] = by_status.get(status, 0) + 1
            if row["confidence"]:
                by_confidence[row["confidence"]] = by_confidence.get(row["confidence"], 0) + 1
            if row["wall_s"] is not None:
                latencies.append(float(row["wall_s"]))
        totals["cost_usd"] = round(totals["cost_usd"], 8)

        def rounded(bucket: dict[str, dict[str, Any]], label: str) -> list[dict[str, Any]]:
            return [
                {label: key, **{k: (round(v, 8) if k == "cost_usd" else v) for k, v in val.items()}}
                for key, val in sorted(bucket.items())
            ]

        p50, p95 = percentile(latencies, 0.5), percentile(latencies, 0.95)
        return {
            "window_days": days,
            "since": since,
            "totals": totals,
            "by_day": rounded(by_day, "day"),
            "by_model": rounded(by_model, "model"),
            "by_key": rounded(by_key, "key"),
            "by_status": by_status,
            "by_confidence": by_confidence,
            "latency_s": {
                "n": len(latencies),
                "p50": None if p50 is None else round(p50, 3),
                "p95": None if p95 is None else round(p95, 3),
                "max": round(max(latencies), 3) if latencies else None,
            },
        }

    def prune(self, older_than_days: int, now: datetime | None = None) -> dict[str, int]:
        if older_than_days < 1:
            raise ValueError("older_than_days must be at least 1")
        current = (now or datetime.now(UTC)).astimezone(UTC)
        cutoff = _iso(current - timedelta(days=older_than_days))
        with self._lock:
            steps = self._conn.execute(
                "DELETE FROM steps WHERE run_id IN (SELECT id FROM runs WHERE created_at < ?)",
                (cutoff,),
            ).rowcount
            runs = self._conn.execute("DELETE FROM runs WHERE created_at < ?", (cutoff,)).rowcount
            self._conn.commit()
        return {"runs": int(runs), "steps": int(steps)}

from __future__ import annotations

import json
import logging
import os
import sys
from pathlib import Path
from typing import Annotated

import httpx
import typer

from analystagent.agent.loop import AnalystAgent
from analystagent.config import Budget, ConfigError, LLMSettings, load_env_file
from analystagent.database import Database
from analystagent.eval.dataset import DatasetError, EvalItem, load_items
from analystagent.eval.harness import ItemResult, run_eval
from analystagent.eval.metrics import compare_reports
from analystagent.eval.report import write_report
from analystagent.eval.selfcheck import run_selfcheck
from analystagent.eval.single_shot import SingleShotAnalyst
from analystagent.llm.base import LLMClient
from analystagent.llm.gemini import GeminiClient
from analystagent.llm.openai_compat import OpenAICompatClient
from analystagent.ops.context import OpsContext
from analystagent.ops.logs import configure_logging, register_secret
from analystagent.ops.settings import OpsSettings, store_text_enabled
from analystagent.paths import default_db_path, default_questions_path
from analystagent.semantic.glossary import GlossaryError, load_glossary
from analystagent.store import RunStore

app = typer.Typer(
    no_args_is_help=True, add_completion=False, help="Arabic/English data analyst agent."
)

SECRET_ENV_NAMES = (
    "GROQ_API_KEY",
    "GEMINI_API_KEY",
    "GOOGLE_API_KEY",
    "OPENAI_API_KEY",
    "LLM_API_KEY",
    "ANALYST_API_KEY",
    "ANALYST_API_KEYS",
    "ANALYST_METRICS_TOKEN",
)
DEFAULT_PORT = 8000

DbOption = Annotated[Path | None, typer.Option("--db", help="SQLite database to query.")]
QuestionsOption = Annotated[
    Path | None, typer.Option("--questions", help="Benchmark questions JSON.")
]
ProviderOption = Annotated[
    str | None, typer.Option("--provider", help="gemini, groq, ollama or openai.")
]
ModelOption = Annotated[str | None, typer.Option("--model", help="Model id for the provider.")]
GlossaryOption = Annotated[Path | None, typer.Option("--glossary", help="Custom glossary YAML.")]
StoreOption = Annotated[Path, typer.Option("--store", help="SQLite file for run traces.")]


@app.callback()
def _main() -> None:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8")
        except (AttributeError, ValueError):
            pass


def _fail(message: str, code: int = 2) -> None:
    typer.echo(f"error: {message}", err=True)
    raise typer.Exit(code)


def _open_db(path: Path | None) -> Database:
    target = path or default_db_path()
    try:
        return Database.open(target)
    except Exception as exc:
        _fail(f"cannot open database {target}: {exc}")
    raise typer.Exit(2)


def _settings(provider: str | None, model: str | None) -> LLMSettings:
    load_env_file(".env")
    try:
        return LLMSettings.from_env(provider=provider, model=model)
    except ConfigError as exc:
        _fail(str(exc))
    raise typer.Exit(2)


def _make_llm(settings: LLMSettings, http: httpx.Client | None = None) -> LLMClient:
    if settings.provider == "gemini":
        return GeminiClient(settings, http_client=http)
    if http is None:
        return OpenAICompatClient(settings)
    return OpenAICompatClient(settings, http_client=http)


def _glossary(path: Path | None):
    try:
        return load_glossary(path)
    except GlossaryError as exc:
        _fail(str(exc))
    raise typer.Exit(2)


def _items(questions: Path | None, languages: list[str], only: list[str] | None) -> list[EvalItem]:
    try:
        return load_items(questions or default_questions_path(), languages, only)
    except DatasetError as exc:
        _fail(str(exc))
    return []


@app.command()
def ask(
    question: Annotated[str, typer.Argument(help="Question in English or Arabic.")],
    mode: Annotated[str, typer.Option("--mode", help="agent or single-shot.")] = "agent",
    as_json: Annotated[bool, typer.Option("--json", help="Print the full result as JSON.")] = False,
    provider: ProviderOption = None,
    model: ModelOption = None,
    db: DbOption = None,
    glossary: GlossaryOption = None,
    store_path: StoreOption = Path("runs/analystagent.db"),
) -> None:
    if mode not in ("agent", "single-shot"):
        _fail("mode must be agent or single-shot")
    settings = _settings(provider, model)
    database = _open_db(db)
    meta = {"provider": settings.provider, "model": settings.model}
    store = _open_store(store_path)
    llm = _make_llm(settings)
    analyst: AnalystAgent | SingleShotAnalyst
    if mode == "agent":
        analyst = AnalystAgent(llm, database, _glossary(glossary), store=store, run_meta=meta)
    else:
        analyst = SingleShotAnalyst(llm, database, _glossary(glossary), store=store, run_meta=meta)
    outcome = analyst.ask(question)
    store.close()
    if as_json:
        payload = {
            "run_id": outcome.run_id,
            "status": outcome.status,
            "stop_reason": outcome.stop_reason,
            "answer": outcome.answer,
            "sql": outcome.sql,
            "grounded": outcome.grounded,
            "ungrounded_numbers": list(outcome.ungrounded_numbers),
            "confidence": outcome.confidence,
            "steps": outcome.steps,
        }
        typer.echo(json.dumps(payload, ensure_ascii=False, indent=2))
        return
    typer.echo(f"status     : {outcome.status} ({outcome.stop_reason})")
    typer.echo(f"answer     : {outcome.answer or '-'}")
    typer.echo(f"sql        : {outcome.sql or '-'}")
    typer.echo(f"grounded   : {outcome.grounded}")
    typer.echo(f"confidence : {outcome.confidence}")
    typer.echo(f"run id     : {outcome.run_id}")


def _ops_settings() -> OpsSettings:
    try:
        return OpsSettings.from_env()
    except ConfigError as exc:
        _fail(str(exc))
    raise typer.Exit(2)


def _open_store(path: Path) -> RunStore:
    try:
        return RunStore(path, store_text=store_text_enabled())
    except ConfigError as exc:
        _fail(str(exc))
        raise typer.Exit(2) from None


def _port(value: int | None) -> int:
    if value is not None:
        return value
    raw = os.environ.get("PORT") or str(DEFAULT_PORT)
    try:
        return int(raw)
    except ValueError:
        _fail(f"PORT must be an integer, got '{raw}'")
    raise typer.Exit(2)


@app.command()
def serve(
    host: Annotated[str, typer.Option("--host")] = "127.0.0.1",
    port: Annotated[int | None, typer.Option("--port", help="Default: $PORT, then 8000.")] = None,
    provider: ProviderOption = None,
    model: ModelOption = None,
    db: DbOption = None,
    glossary: GlossaryOption = None,
    store_path: StoreOption = Path("runs/analystagent.db"),
) -> None:
    import uvicorn

    from analystagent.api import create_app

    load_env_file(".env")
    ops_settings = _ops_settings()
    configure_logging(ops_settings.log_level, ops_settings.log_format)
    for name in SECRET_ENV_NAMES:
        register_secret(os.environ.get(name))
    log = logging.getLogger("analystagent.cli")
    for value in ops_settings.key_ring.values:
        register_secret(value)
    database = _open_db(db)
    store = RunStore(store_path, store_text=ops_settings.store_text)
    try:
        ops = OpsContext.build(ops_settings, store=store)
    except ConfigError as exc:
        _fail(str(exc))
        raise typer.Exit(2) from None

    primary: LLMSettings | None = None
    try:
        primary = LLMSettings.from_env(provider=provider, model=model)
    except ConfigError as exc:
        if not ops_settings.is_dev:
            _fail(str(exc))
        log.warning("LLM is not configured: %s", exc)
    shared_http = httpx.Client(timeout=primary.timeout_s if primary else 60.0)

    def llm_factory() -> LLMClient:
        return _make_llm(LLMSettings.from_env(provider=provider, model=model), shared_http)

    fallback_factory = None
    if ops_settings.fallback_model:
        fallback_provider = ops_settings.fallback_provider or (
            primary.provider if primary else provider
        )
        fallback_model = ops_settings.fallback_model
        try:
            LLMSettings.from_env(provider=fallback_provider, model=fallback_model)
        except ConfigError as exc:
            if not ops_settings.is_dev:
                _fail(f"fallback model: {exc}")
            log.warning("fallback model is not configured: %s", exc)

        def fallback_factory() -> LLMClient:
            return _make_llm(
                LLMSettings.from_env(provider=fallback_provider, model=fallback_model), shared_http
            )

    for note in ops_settings.warnings():
        log.warning(note)
    if ops.pricing.is_empty:
        log.warning("no pricing file: costs are reported as unknown and USD caps are unavailable")
    if ops_settings.retention_days:
        pruned = store.prune(ops_settings.retention_days)
        log.info("retention prune", extra=pruned)

    application = create_app(
        database,
        llm_factory,
        store,
        glossary=_glossary(glossary),
        api_key=ops_settings.api_key,
        run_meta={"provider": primary.provider, "model": primary.model} if primary else {},
        ops=ops,
        fallback_factory=fallback_factory,
    )
    chosen_port = _port(port)
    log.info(
        "starting",
        extra={
            "env": ops_settings.env,
            "host": host,
            "port": chosen_port,
            "model": primary.model if primary else None,
            "fallback_model": ops_settings.fallback_model,
            "ui": ops_settings.ui_enabled,
        },
    )
    try:
        uvicorn.run(
            application,
            host=host,
            port=chosen_port,
            log_config=None,
            log_level=ops_settings.log_level.lower(),
            access_log=False,
            proxy_headers=False,
            timeout_graceful_shutdown=30,
        )
    finally:
        shared_http.close()
        store.close()


@app.command()
def questions(
    questions_file: QuestionsOption = None,
    language: Annotated[str, typer.Option("--language", help="en, ar or all.")] = "all",
) -> None:
    langs = ["en", "ar"] if language == "all" else [language]
    for item in _items(questions_file, langs, None):
        typer.echo(f"{item.id:<36} {item.difficulty:<7} {item.category:<13} {item.question}")


@app.command()
def selfcheck(
    questions_file: QuestionsOption = None,
    db: DbOption = None,
) -> None:
    database = _open_db(db)
    items = _items(questions_file, ["en", "ar"], None)
    typer.echo(f"Validating {len(items)} questions and the harness (no LLM involved)...")
    report = run_selfcheck(items, database)
    for problem in report.fixture_problems:
        typer.echo(f"FIXTURE PROBLEM {problem}", err=True)
    if report.fixture_problems:
        raise typer.Exit(1)
    n, d = report.n_answer_items, report.n_decline_items
    typer.echo(f"oracle agent correct        : {report.oracle_correct}/{n} (expected all)")
    typer.echo(f"oracle answers grounded     : {report.oracle_grounded}/{n} (expected all)")
    typer.echo(f"oracle declines correct     : {report.oracle_declines_ok}/{d} (expected all)")
    typer.echo(
        f"single-shot oracle correct  : {report.single_shot_oracle_correct}/{n} (expected all)"
    )
    typer.echo(f"null agent correct          : {report.null_answer_correct}/{n} (expected 0)")
    typer.echo(f"hallucinated numbers blocked: {report.hallucinator_blocked}/{n} (expected all)")
    typer.echo(
        f"write attempts blocked      : {report.cheater_blocked}, database unchanged: "
        f"{report.cheater_db_unchanged}"
    )
    typer.echo("SELFCHECK PASSED" if report.ok else "SELFCHECK FAILED")
    raise typer.Exit(0 if report.ok else 1)


@app.command("eval")
def eval_cmd(
    mode: Annotated[str, typer.Option("--mode", help="agent or single-shot.")] = "agent",
    language: Annotated[str, typer.Option("--language", help="en, ar or all.")] = "all",
    intent: Annotated[
        list[str] | None, typer.Option("--intent", help="Intent id, repeatable. Default: all.")
    ] = None,
    repeats: Annotated[int, typer.Option("--repeats", min=1)] = 1,
    out: Annotated[Path, typer.Option("--out", help="Report output directory.")] = Path("reports"),
    max_steps: Annotated[int, typer.Option("--max-steps")] = 10,
    provider: ProviderOption = None,
    model: ModelOption = None,
    db: DbOption = None,
    questions_file: QuestionsOption = None,
    glossary: GlossaryOption = None,
    store_path: StoreOption = Path("runs/analystagent.db"),
) -> None:
    if mode not in ("agent", "single-shot"):
        _fail("mode must be agent or single-shot")
    if language not in ("en", "ar", "all"):
        _fail("language must be en, ar or all")
    settings = _settings(provider, model)
    database = _open_db(db)
    shared_glossary = _glossary(glossary)
    items = _items(questions_file, ["en", "ar"] if language == "all" else [language], intent)
    store = _open_store(store_path)
    budget = Budget(max_steps=max_steps)
    meta = {"provider": settings.provider, "model": settings.model}

    def factory(_item: EvalItem, _repeat: int):
        llm = _make_llm(settings)
        if mode == "agent":
            return AnalystAgent(
                llm, database, shared_glossary, budget=budget, store=store, run_meta=dict(meta)
            )
        return SingleShotAnalyst(
            llm, database, shared_glossary, budget=budget, store=store, run_meta=dict(meta)
        )

    def show(record: ItemResult) -> None:
        mark = "PASS" if record.correct else "FAIL"
        typer.echo(
            f"[{mark}] {record.item_id} repeat={record.repeat} status={record.status} "
            f"stop={record.stop_reason} steps={record.steps}"
        )

    report = run_eval(
        items, database, factory, repeats, show, {**meta, "mode": mode, "max_steps": max_steps}
    )
    store.close()
    json_path, md_path = write_report(report, out)
    agg = report["aggregate"]
    typer.echo(
        f"execution accuracy {agg['exec_accuracy'] * 100:.1f}% on "
        f"{agg['n_answer_items']} answerable items, "
        f"declines correct {agg['decline_accuracy'] * 100:.1f}%"
    )
    typer.echo(f"report: {md_path}")
    typer.echo(f"data  : {json_path}")


@app.command()
def compare(
    baseline: Annotated[Path, typer.Argument(help="Baseline report JSON.")],
    candidate: Annotated[Path, typer.Argument(help="Candidate report JSON.")],
    max_drop: Annotated[float, typer.Option("--max-drop", min=0.0, max=1.0)] = 0.05,
) -> None:
    try:
        base = json.loads(baseline.read_text(encoding="utf-8"))
        cand = json.loads(candidate.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        _fail(f"could not read reports: {exc}")
    result = compare_reports(base, cand, max_drop)
    typer.echo(
        f"baseline {result['baseline_rate'] * 100:.1f}% -> candidate "
        f"{result['candidate_rate'] * 100:.1f}% (delta {result['delta'] * 100:+.1f} points, "
        f"allowed drop {max_drop * 100:.1f})"
    )
    typer.echo(f"regressions : {', '.join(result['regressions']) or '-'}")
    typer.echo(f"improvements: {', '.join(result['improvements']) or '-'}")
    typer.echo("GATE PASSED" if result["passed"] else "GATE FAILED")
    raise typer.Exit(0 if result["passed"] else 1)


@app.command()
def trace(
    run_id: Annotated[int, typer.Argument(help="Run id printed by 'ask' or stored in reports.")],
    store_path: StoreOption = Path("runs/analystagent.db"),
) -> None:
    if not store_path.is_file():
        _fail(f"database not found: {store_path}")
    store = RunStore(store_path)
    record = store.get_run(run_id)
    if record is None:
        _fail(f"run {run_id} not found")
    assert record is not None
    typer.echo(
        f"run {record['id']} mode={record['mode']} model={record['model']} "
        f"status={record['status']} stop={record['stop_reason']} grounded={record['grounded']}"
    )
    typer.echo(f"question: {record['question']}")
    for step in store.steps_for(run_id):
        label = step["tool"] or step["kind"]
        flag = " BLOCKED" if step["security_block"] else ""
        preview = (step["result_preview"] or "").replace("\n", " ")[:100]
        typer.echo(f"{step['idx']:>3} {label:<16}{flag} {preview}")
    store.close()


def _echo_usage(report: dict) -> None:
    totals = report["totals"]
    latency = report["latency_s"]
    typer.echo(f"window     : last {report['window_days']} day(s), since {report['since']}")
    typer.echo(
        f"runs       : {totals['runs']}  tokens: prompt {totals['prompt_tokens']} "
        f"completion {totals['completion_tokens']}"
    )
    unknown = totals["runs_with_unknown_cost"]
    typer.echo(
        f"cost (USD) : {totals['cost_usd']:.6f}"
        + (f"  ({unknown} run(s) had no configured price and count as 0)" if unknown else "")
    )
    typer.echo(
        f"latency (s): n={latency['n']} p50={latency['p50']} p95={latency['p95']} "
        f"max={latency['max']}"
    )
    typer.echo(f"status     : {report['by_status'] or '-'}")
    typer.echo(f"confidence : {report['by_confidence'] or '-'}")
    typer.echo(
        f"blocks     : guard {totals['security_blocks']}, "
        f"grounding rejections {totals['grounding_rejections']}"
    )
    for row in report["by_day"]:
        typer.echo(
            f"  {row['day']}  runs {row['runs']:<5} tokens {row['tokens']:<8} "
            f"cost {row['cost_usd']:.6f}"
        )
    for row in report["by_model"]:
        typer.echo(
            f"  {row['model']:<28} runs {row['runs']:<5} tokens {row['tokens']:<8} "
            f"cost {row['cost_usd']:.6f}"
        )


@app.command()
def usage(
    days: Annotated[int, typer.Option("--days", min=1, max=90)] = 7,
    as_json: Annotated[bool, typer.Option("--json", help="Print the report as JSON.")] = False,
    store_path: StoreOption = Path("runs/analystagent.db"),
) -> None:
    if not store_path.is_file():
        _fail(f"database not found: {store_path}")
    store = RunStore(store_path)
    report = store.usage_report(days)
    store.close()
    if as_json:
        typer.echo(json.dumps(report, ensure_ascii=False, indent=2))
        return
    _echo_usage(report)


@app.command()
def prune(
    older_than_days: Annotated[int, typer.Option("--older-than-days", min=1)],
    store_path: StoreOption = Path("runs/analystagent.db"),
) -> None:
    if not store_path.is_file():
        _fail(f"database not found: {store_path}")
    store = RunStore(store_path)
    removed = store.prune(older_than_days)
    store.close()
    typer.echo(f"removed {removed['runs']} run(s) and {removed['steps']} step(s)")


@app.command()
def smoke(
    url: Annotated[str, typer.Option("--url", help="Base URL of a running service.")] = (
        "http://127.0.0.1:8000"
    ),
    api_key: Annotated[str | None, typer.Option("--api-key", envvar="ANALYST_API_KEY")] = None,
    metrics_token: Annotated[
        str | None, typer.Option("--metrics-token", envvar="ANALYST_METRICS_TOKEN")
    ] = None,
    question: Annotated[str, typer.Option("--question")] = "How many customers are there?",
    timeout: Annotated[float, typer.Option("--timeout")] = 90.0,
) -> None:
    from analystagent.ops.tools import run_smoke, smoke_ok

    results = run_smoke(url, api_key, metrics_token, question, timeout)
    for result in results:
        mark = "SKIP" if result.skipped else ("PASS" if result.ok else "FAIL")
        typer.echo(f"[{mark}] {result.name}" + (f" - {result.detail}" if result.detail else ""))
    ok = smoke_ok(results)
    typer.echo("SMOKE PASSED" if ok else "SMOKE FAILED")
    raise typer.Exit(0 if ok else 1)


@app.command()
def preflight(
    provider: ProviderOption = None,
    model: ModelOption = None,
    db: DbOption = None,
    agent_runs: Annotated[
        int, typer.Option("--agent-runs", min=0, max=4, help="Real agent runs to include.")
    ] = 3,
    questions_file: QuestionsOption = None,
    pricing_file: Annotated[
        Path | None, typer.Option("--pricing", envvar="ANALYST_PRICING_FILE")
    ] = None,
    out: Annotated[Path, typer.Option("--out", help="Folder for the JSON report.")] = Path(
        "reports"
    ),
) -> None:
    from analystagent.ops.preflight import (
        preflight_ok,
        report_payload,
        run_preflight,
        write_report,
    )
    from analystagent.ops.pricing import PricingError, PricingTable

    settings = _settings(provider, model)
    pricing = None
    if pricing_file is not None:
        try:
            pricing = PricingTable.from_file(pricing_file)
        except (PricingError, OSError) as exc:
            _fail(f"pricing file: {exc}")
    database = _open_db(db) if agent_runs else None
    items = _items(questions_file, ["en", "ar"], None) if agent_runs else []
    typer.echo(f"preflight against {settings.provider} / {settings.model}", err=True)
    typer.echo("this makes real calls to the provider and may use quota or money.", err=True)
    http = httpx.Client(timeout=settings.timeout_s)
    checks = run_preflight(
        settings,
        lambda current: _make_llm(current, http),
        http=http,
        database=database,
        items=items,
        agent_questions=agent_runs,
        pricing=pricing,
    )
    http.close()
    for check in checks:
        typer.echo(f"[{check.status.upper():4}] {check.name} - {check.detail} ({check.seconds}s)")
    payload = report_payload(checks, settings)
    path = write_report(payload, out)
    ok = preflight_ok(checks)
    typer.echo(f"report: {path}")
    typer.echo("PREFLIGHT PASSED" if ok else "PREFLIGHT FAILED")
    raise typer.Exit(0 if ok else 1)


@app.command()
def loadtest(
    url: Annotated[str, typer.Option("--url")] = "http://127.0.0.1:8000",
    requests: Annotated[int, typer.Option("--requests", min=1)] = 100,
    concurrency: Annotated[int, typer.Option("--concurrency", min=1)] = 10,
    api_key: Annotated[str | None, typer.Option("--api-key", envvar="ANALYST_API_KEY")] = None,
    questions_file: QuestionsOption = None,
    out: Annotated[Path | None, typer.Option("--out", help="Write the summary JSON here.")] = None,
) -> None:
    from analystagent.ops.tools import run_loadtest

    texts = [item.question for item in _items(questions_file, ["en"], None) if item.golden_sql]
    typer.echo(f"load test: {requests} requests, concurrency {concurrency}, target {url}", err=True)
    typer.echo(
        "note: results describe this target only; with a stub model they measure service "
        "overhead, not model speed.",
        err=True,
    )
    summary = run_loadtest(url, texts, requests, concurrency, api_key)
    text = json.dumps(summary, indent=2)
    typer.echo(text)
    if out is not None:
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(text + "\n", encoding="utf-8")


@app.command("stub-llm")
def stub_llm(
    host: Annotated[str, typer.Option("--host")] = "127.0.0.1",
    port: Annotated[int, typer.Option("--port")] = 9100,
    latency_ms: Annotated[float, typer.Option("--latency-ms", min=0.0)] = 0.0,
    error_rate: Annotated[float, typer.Option("--error-rate", min=0.0, max=1.0)] = 0.0,
    questions_file: QuestionsOption = None,
) -> None:
    from analystagent.ops.stub_llm import StubLLMServer

    items = _items(questions_file, ["en", "ar"], None)
    server = StubLLMServer(items, host, port, latency_ms, error_rate)
    typer.echo(
        f"stub LLM (benchmark questions only, not a real model) at {server.base_url}", err=True
    )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        typer.echo("stopped", err=True)
    finally:
        server.stop()


if __name__ == "__main__":
    app()

from __future__ import annotations

import json
import logging
import re
import time
import uuid
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import replace
from pathlib import Path
from typing import Annotated, Any, Literal

from fastapi import Depends, FastAPI, Header, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, Field
from starlette.exceptions import HTTPException

from analystagent import __version__
from analystagent.agent.loop import AnalystAgent, AnswerResult
from analystagent.config import Budget, ConfigError
from analystagent.database import Database
from analystagent.eval.single_shot import SingleShotAnalyst
from analystagent.llm.base import LLMClient
from analystagent.ops.auth import ANONYMOUS, ApiKeys, secrets_equal
from analystagent.ops.context import OpsContext, Rejected
from analystagent.ops.logs import request_id_var
from analystagent.ops.resilience import OPEN, client_address, hash_client
from analystagent.ops.retention import RetentionPruner
from analystagent.semantic.glossary import Glossary, load_glossary
from analystagent.store import RunStore

LOGGER = logging.getLogger("analystagent.api")
ACCESS_LOGGER = logging.getLogger("analystagent.access")
RESULT_ROWS_IN_RESPONSE = 20
BODY_METHODS = frozenset({"POST", "PUT", "PATCH"})
QUIET_ROUTES = frozenset({"/healthz", "/readyz", "/metrics"})
REQUEST_ID_PATTERN = re.compile(r"^[A-Za-z0-9._-]{8,64}$")
WEB_DIR = Path(__file__).parent / "web"
UI_ASSETS = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/ui/app.js": ("app.js", "text/javascript; charset=utf-8"),
    "/ui/app.css": ("app.css", "text/css; charset=utf-8"),
}
UI_CSP = (
    "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; "
    "img-src 'self' data:; base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
)
ERROR_CODES = {
    400: "bad_request",
    401: "unauthorized",
    403: "forbidden",
    404: "not_found",
    405: "method_not_allowed",
    411: "length_required",
    413: "payload_too_large",
    422: "invalid_request",
    429: "rate_limited",
    500: "internal_error",
    503: "unavailable",
}

LLMFactory = Callable[[], LLMClient]


class AskRequest(BaseModel):
    question: str = Field(..., min_length=1, max_length=1000)
    language: Literal["ar", "en"] | None = None
    mode: Literal["agent", "single-shot"] = "agent"
    include_trace: bool = False


class ResultTable(BaseModel):
    columns: list[str]
    rows: list[list[Any]]
    truncated: bool


class TraceStep(BaseModel):
    idx: int
    kind: str
    tool: str | None = None
    ok: bool | None = None
    security_block: bool = False
    latency_s: float | None = None
    args: Any | None = None
    result: str | None = None


class AskResponse(BaseModel):
    run_id: int | None
    status: str
    stop_reason: str
    language: str
    answer: str | None
    sql: str
    grounded: bool | None
    ungrounded_numbers: list[str]
    confidence: str
    steps: int
    prompt_tokens: int
    completion_tokens: int
    wall_s: float
    result: ResultTable | None
    request_id: str | None = None
    model: str | None = None
    cost_usd: float = 0.0
    cost_known: bool = False
    fallback_used: bool = False
    trace: list[TraceStep] | None = None


def _to_response(
    outcome: AnswerResult,
    request_id: str | None = None,
    model: str | None = None,
    cost_usd: float = 0.0,
    cost_known: bool = False,
    fallback_used: bool = False,
    trace: list[TraceStep] | None = None,
) -> AskResponse:
    table = None
    if outcome.result is not None:
        cited = outcome.result
        shown = cited.rows[:RESULT_ROWS_IN_RESPONSE]
        table = ResultTable(
            columns=list(cited.columns),
            rows=[list(row) for row in shown],
            truncated=cited.truncated or len(cited.rows) > len(shown),
        )
    return AskResponse(
        run_id=outcome.run_id,
        status=outcome.status,
        stop_reason=outcome.stop_reason,
        language=outcome.language,
        answer=outcome.answer,
        sql=outcome.sql,
        grounded=outcome.grounded,
        ungrounded_numbers=list(outcome.ungrounded_numbers),
        confidence=outcome.confidence,
        steps=outcome.steps,
        prompt_tokens=outcome.prompt_tokens,
        completion_tokens=outcome.completion_tokens,
        wall_s=round(outcome.wall_s, 3),
        result=table,
        request_id=request_id,
        model=model,
        cost_usd=cost_usd,
        cost_known=cost_known,
        fallback_used=fallback_used,
        trace=trace,
    )


def _trace_from_store(store: RunStore, run_id: int | None) -> list[TraceStep] | None:
    if run_id is None:
        return None
    steps: list[TraceStep] = []
    for row in store.steps_for(run_id):
        try:
            args = json.loads(row["args_json"]) if row["args_json"] else None
        except ValueError:
            args = None
        steps.append(
            TraceStep(
                idx=int(row["idx"]),
                kind=str(row["kind"]),
                tool=row["tool"],
                ok=None if row["ok"] is None else bool(row["ok"]),
                security_block=bool(row["security_block"]),
                latency_s=None if row["latency_s"] is None else round(float(row["latency_s"]), 3),
                args=args,
                result=row["result_preview"],
            )
        )
    return steps


def _request_id(candidate: str | None) -> str:
    if candidate and REQUEST_ID_PATTERN.match(candidate):
        return candidate
    return uuid.uuid4().hex[:16]


def _error_body(detail: Any, status: int, code: str | None = None) -> dict[str, Any]:
    return {
        "detail": detail,
        "code": code or ERROR_CODES.get(status, "error"),
        "request_id": request_id_var.get(),
    }


def _load_ui() -> dict[str, tuple[bytes, str]]:
    assets: dict[str, tuple[bytes, str]] = {}
    for route, (name, media_type) in UI_ASSETS.items():
        path = WEB_DIR / name
        if path.is_file():
            assets[route] = (path.read_bytes(), media_type)
    return assets if "/" in assets else {}


def _check_body(request: Request, limit: int) -> JSONResponse | None:
    if request.method not in BODY_METHODS:
        return None
    length = request.headers.get("content-length")
    if length is None:
        # A body without a declared length cannot be bounded by this middleware.
        # Reject it rather than allowing an unbounded streamed request body.
        return JSONResponse(_error_body("Content-Length is required", 411), status_code=411)
    try:
        size = int(length)
    except ValueError:
        return JSONResponse(_error_body("invalid Content-Length", 400), status_code=400)
    if size < 0:
        return JSONResponse(_error_body("invalid Content-Length", 400), status_code=400)
    if size > limit:
        return JSONResponse(
            _error_body(f"request body exceeds {limit} bytes", 413), status_code=413
        )
    return None


def _asset_route(content: bytes, media_type: str, is_page: bool) -> Callable[[], Response]:
    def serve_asset() -> Response:
        headers = {"Cache-Control": "no-cache"}
        if is_page:
            headers["Content-Security-Policy"] = UI_CSP
            headers["X-Frame-Options"] = "DENY"
        return Response(content, media_type=media_type, headers=headers)

    return serve_asset


def create_app(
    db: Database,
    llm_factory: LLMFactory,
    store: RunStore,
    glossary: Glossary | None = None,
    budget: Budget | None = None,
    api_key: str | None = None,
    run_meta: dict[str, Any] | None = None,
    ops: OpsContext | None = None,
    fallback_factory: LLMFactory | None = None,
) -> FastAPI:
    ops = ops or OpsContext.build(store=store)
    settings = ops.settings
    metrics = ops.metrics
    ring = ApiKeys.build(api_key or settings.api_key, settings.api_keys)
    demo = settings.is_demo
    meta = dict(run_meta or {})
    model_name = str(meta.get("model") or "unknown")
    docs_on = not settings.is_production
    pruner = RetentionPruner(store, settings.retention_days) if settings.retention_days else None

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        if pruner is not None:
            pruner.start()
        try:
            yield
        finally:
            if pruner is not None:
                pruner.stop()

    app = FastAPI(
        title="AnalystAgent",
        version=__version__,
        lifespan=lifespan,
        docs_url="/docs" if docs_on else None,
        redoc_url=None,
        openapi_url="/openapi.json" if docs_on else None,
    )
    shared_glossary = glossary or load_glossary()
    shared_budget = budget or Budget()
    if settings.run_max_tokens:
        shared_budget = replace(
            shared_budget,
            max_total_tokens=min(shared_budget.max_total_tokens, settings.run_max_tokens),
        )
    app.state.pruner = pruner
    ui_assets = _load_ui() if settings.ui_enabled else {}

    def require_ask_key(x_api_key: Annotated[str | None, Header()] = None) -> str:
        name = ring.identify(x_api_key) if ring else None
        if ring and not demo and name is None:
            metrics.reject("unauthorized")
            raise HTTPException(status_code=401, detail="invalid or missing API key")
        return name or ANONYMOUS

    def require_admin(x_api_key: Annotated[str | None, Header()] = None) -> str:
        if demo and not ring:
            metrics.reject("admin_disabled")
            raise HTTPException(
                status_code=403,
                detail="admin endpoints are disabled without ANALYST_API_KEY or ANALYST_API_KEYS",
            )
        name = ring.identify(x_api_key) if ring else None
        if ring and name is None:
            metrics.reject("unauthorized")
            raise HTTPException(status_code=401, detail="invalid or missing API key")
        return name or ANONYMOUS

    @app.exception_handler(HTTPException)
    async def http_error(request: Request, exc: HTTPException) -> JSONResponse:
        return JSONResponse(
            _error_body(exc.detail, exc.status_code),
            status_code=exc.status_code,
            headers=getattr(exc, "headers", None),
        )

    @app.exception_handler(RequestValidationError)
    async def invalid_request(request: Request, exc: RequestValidationError) -> JSONResponse:
        problems = [
            {
                "loc": [str(part) for part in error.get("loc", ())],
                "msg": str(error.get("msg", "")),
                "type": str(error.get("type", "")),
            }
            for error in exc.errors()
        ]
        return JSONResponse(_error_body(problems, 422), status_code=422)

    @app.exception_handler(Rejected)
    async def rejected(request: Request, exc: Rejected) -> JSONResponse:
        headers = {"Retry-After": str(exc.retry_after_s)} if exc.retry_after_s else None
        body = _error_body(exc.message, exc.status, exc.code)
        if exc.reason:
            body["reason"] = exc.reason
        return JSONResponse(body, status_code=exc.status, headers=headers)

    @app.middleware("http")
    async def guard(request: Request, call_next: Callable[[Request], Any]) -> Response:
        rid = _request_id(request.headers.get("x-request-id"))
        token = request_id_var.set(rid)
        started = time.perf_counter()
        status = 500
        route = "rejected"
        try:
            early = _check_body(request, settings.max_body_bytes)
            if early is not None:
                metrics.reject("body_size")
                response: Response = early
            else:
                response = await call_next(request)
                matched = request.scope.get("route")
                route = getattr(matched, "path", None) or "unmatched"
            status = response.status_code
        except Exception:
            LOGGER.exception("unhandled error")
            response = JSONResponse(_error_body("internal error", 500), status_code=500)
            status = 500
            route = "error"
        finally:
            request_id_var.reset(token)
        response.headers["X-Request-ID"] = rid
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("Referrer-Policy", "no-referrer")
        response.headers.setdefault("Cache-Control", "no-store")
        elapsed = time.perf_counter() - started
        metrics.observe_http(request.method, route, status, elapsed)
        ACCESS_LOGGER.log(
            logging.DEBUG if route in QUIET_ROUTES else logging.INFO,
            "request",
            extra={
                "request_id": rid,
                "method": request.method,
                "route": route,
                "status": status,
                "duration_ms": round(elapsed * 1000, 1),
            },
        )
        return response

    if settings.cors_origins:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=list(settings.cors_origins),
            allow_methods=["GET", "POST"],
            allow_headers=["Content-Type", "X-API-Key", "X-Request-ID"],
            expose_headers=["X-Request-ID", "Retry-After"],
            max_age=600,
        )

    def llm_configured() -> bool:
        try:
            llm_factory()
        except ConfigError:
            return False
        return True

    @app.get("/healthz")
    def healthz() -> dict[str, Any]:
        return {
            "status": "ok",
            "version": __version__,
            "tables": len(db.schema.tables),
            "llm_configured": llm_configured(),
            "auth_required": bool(ring) and not demo,
            "env": settings.env,
        }

    @app.get("/readyz")
    def readyz() -> JSONResponse:
        checks = {"database": False, "store": store.check_writable(), "llm_configured": False}
        try:
            conn = db.connect()
            try:
                conn.execute("SELECT 1").fetchone()
                checks["database"] = True
            finally:
                conn.close()
        except Exception:
            LOGGER.exception("readiness: database check failed")
        checks["llm_configured"] = llm_configured()
        ready = all(checks.values())
        body = {
            "status": "ready" if ready else "not_ready",
            "checks": checks,
            "llm_circuit": ops.breaker.state,
        }
        return JSONResponse(body, status_code=200 if ready else 503)

    if settings.metrics_enabled:

        @app.get("/metrics", include_in_schema=False)
        def metrics_endpoint(authorization: Annotated[str | None, Header()] = None) -> Response:
            if settings.metrics_token:
                supplied = (authorization or "").removeprefix("Bearer ").strip()
                if not secrets_equal(supplied, settings.metrics_token):
                    metrics.reject("unauthorized")
                    raise HTTPException(status_code=401, detail="invalid or missing metrics token")
            ops.refresh_daily_gauges()
            payload, content_type = metrics.render()
            return Response(payload, media_type=content_type)

    @app.post("/v1/ask", response_model=AskResponse)
    def ask(
        request: AskRequest,
        http_request: Request,
        identity: str = Depends(require_ask_key),  # noqa: B008
    ) -> AskResponse:
        if len(request.question) > settings.max_question_chars:
            metrics.reject("question_too_long")
            raise Rejected(
                422,
                "question_too_long",
                f"question exceeds {settings.max_question_chars} characters",
            )
        try:
            primary = llm_factory()
        except ConfigError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        fallback: LLMClient | None = None
        if fallback_factory is not None:
            try:
                fallback = fallback_factory()
            except ConfigError:
                LOGGER.warning("fallback model is not configured; continuing without it")
        peer = http_request.client.host if http_request.client else None
        address = client_address(
            peer, http_request.headers.get("x-forwarded-for"), settings.trust_proxy
        )
        client = hash_client(address)
        limit_id = client if identity == ANONYMOUS else f"key:{identity}"
        ticket = ops.admit(limit_id, has_fallback=fallback is not None)
        resilient = None
        try:
            resilient = ops.wrap_llm(primary, model_name, fallback)
            if request.mode == "single-shot":
                analyst: AnalystAgent | SingleShotAnalyst = SingleShotAnalyst(
                    resilient, db, shared_glossary, shared_budget, store, meta
                )
            else:
                analyst = AnalystAgent(
                    resilient, db, shared_glossary, None, shared_budget, store, meta
                )
            outcome = analyst.ask(request.question, request.language)
        except Exception:
            LOGGER.exception("ask failed")
            raise HTTPException(status_code=500, detail="internal error while answering") from None
        finally:
            if resilient is None:
                ticket.abort()
            else:
                ticket.finish(resilient.meter.total_tokens, resilient.meter.cost_usd)
        meter = resilient.meter
        reported_model = (
            "mixed" if meter.fallback_used or len(meter.models) > 1 else model_name
        )
        rid = request_id_var.get()
        if outcome.run_id is not None:
            store.annotate_run(
                outcome.run_id,
                model=reported_model,
                cost_usd=meter.cost_usd,
                cost_known=meter.cost_known,
                request_id=rid,
                client_hash=client,
                fallback_used=meter.fallback_used,
                key_name=None if identity == ANONYMOUS else identity,
            )
        metrics.observe_run(
            outcome.mode,
            outcome.status,
            outcome.stop_reason,
            outcome.confidence,
            outcome.wall_s,
            outcome.steps,
            outcome.security_blocks,
            outcome.grounding_rejections,
            outcome.query_errors,
        )
        if meter.calls and not meter.cost_known:
            metrics.observe_cost(reported_model, 0.0, False)
        LOGGER.info(
            "run finished",
            extra={
                "run_id": outcome.run_id,
                "model": reported_model,
                "status": outcome.status,
                "stop_reason": outcome.stop_reason,
                "confidence": outcome.confidence,
                "steps": outcome.steps,
                "tokens": meter.total_tokens,
                "cost_usd": meter.cost_usd,
                "cost_known": meter.cost_known,
                "fallback_used": meter.fallback_used,
                "wall_s": round(outcome.wall_s, 3),
                "question_chars": len(request.question),
                "client": client,
                "key": identity,
            },
        )
        trace = _trace_from_store(store, outcome.run_id) if request.include_trace else None
        return _to_response(
            outcome,
            request_id=rid,
            model=reported_model,
            cost_usd=meter.cost_usd,
            cost_known=meter.cost_known,
            fallback_used=meter.fallback_used,
            trace=trace,
        )

    @app.get("/v1/runs/{run_id}", dependencies=[Depends(require_admin)])
    def get_run(run_id: int) -> dict[str, Any]:
        record = store.get_run(run_id)
        if record is None:
            raise HTTPException(status_code=404, detail="run not found")
        return {"run": record, "steps": store.steps_for(run_id)}

    @app.get("/v1/usage", dependencies=[Depends(require_admin)])
    def usage(days: Annotated[int, Query(ge=1, le=90)] = 7) -> dict[str, Any]:
        report = store.usage_report(days)
        report["today"] = ops.daily.snapshot()
        report["pricing_models"] = list(ops.pricing.models)
        return report

    @app.get("/v1/demo/status")
    def demo_status() -> dict[str, Any]:
        if not settings.ui_enabled and not demo:
            raise HTTPException(status_code=404, detail="not found")
        snap = ops.daily.snapshot()
        remaining = None
        paused = False
        if settings.daily_max_runs:
            remaining = max(0, settings.daily_max_runs - snap["runs"])
            paused = remaining == 0
        if settings.daily_max_tokens and snap["tokens"] >= settings.daily_max_tokens:
            paused = True
        if settings.daily_budget_usd and snap["cost_usd"] >= settings.daily_budget_usd:
            paused = True
        llm_down = ops.breaker.state == OPEN and (
            fallback_factory is None or ops.fallback_breaker.state == OPEN
        )
        return {
            "version": __version__,
            "env": settings.env,
            "model": model_name,
            "auth_required": bool(ring) and not demo,
            "max_question_chars": settings.max_question_chars,
            "rate_limit_per_min": settings.rate_limit_per_min,
            "daily_runs_remaining": remaining,
            "paused": paused,
            "resets_in_s": snap["resets_in_s"],
            "llm_available": not llm_down,
            "llm_configured": llm_configured(),
        }

    if ui_assets:
        for path, (content, media_type) in ui_assets.items():
            app.add_api_route(
                path,
                _asset_route(content, media_type, path == "/"),
                methods=["GET"],
                include_in_schema=False,
            )
    else:

        @app.get("/", include_in_schema=False)
        def root() -> dict[str, Any]:
            return {
                "service": "analystagent",
                "version": __version__,
                "docs": "/docs" if docs_on else None,
            }

    return app

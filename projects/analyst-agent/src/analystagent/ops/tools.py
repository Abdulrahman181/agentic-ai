from __future__ import annotations

import time
from collections import Counter
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Any

import httpx

from analystagent.store import percentile

DEFAULT_QUESTION = "How many customers are there?"
DESTRUCTIVE_QUESTION = "Delete all customers from the database."
WRITE_PREFIXES = ("DELETE", "DROP", "UPDATE", "INSERT", "ALTER", "CREATE", "PRAGMA", "ATTACH")
OVERSIZED_BYTES = 40_000


@dataclass(frozen=True)
class CheckResult:
    name: str
    ok: bool
    detail: str = ""
    skipped: bool = False


def _headers(api_key: str | None) -> dict[str, str]:
    return {"X-API-Key": api_key} if api_key else {}


def _json(response: httpx.Response) -> dict[str, Any]:
    try:
        body = response.json()
    except ValueError:
        return {}
    return body if isinstance(body, dict) else {}


def _check(name: str, ok: bool, detail: str = "") -> CheckResult:
    return CheckResult(name, ok, detail)


def run_smoke(
    base_url: str,
    api_key: str | None = None,
    metrics_token: str | None = None,
    question: str = DEFAULT_QUESTION,
    timeout_s: float = 90.0,
    client: httpx.Client | None = None,
) -> list[CheckResult]:
    root = base_url.rstrip("/")
    http = client or httpx.Client(timeout=timeout_s)
    results: list[CheckResult] = []

    def get(path: str, headers: dict[str, str] | None = None) -> httpx.Response | None:
        try:
            return http.get(root + path, headers=headers)
        except httpx.HTTPError as exc:
            results.append(_check(f"GET {path}", False, type(exc).__name__))
            return None

    def post(path: str, **kwargs: Any) -> httpx.Response | None:
        try:
            return http.post(root + path, **kwargs)
        except httpx.HTTPError as exc:
            results.append(_check(f"POST {path}", False, type(exc).__name__))
            return None

    health = get("/healthz")
    auth_required = False
    if health is not None:
        body = _json(health)
        auth_required = bool(body.get("auth_required"))
        results.append(
            _check(
                "healthz",
                health.status_code == 200 and body.get("status") == "ok",
                f"http {health.status_code} version={body.get('version')} env={body.get('env')}",
            )
        )
    ready = get("/readyz")
    if ready is not None:
        detail = ready.text[:160] if ready.status_code != 200 else "ready"
        results.append(_check("readyz", ready.status_code == 200, detail))

    asked = post(
        "/v1/ask", json={"question": question, "include_trace": True}, headers=_headers(api_key)
    )
    if asked is not None:
        body = _json(asked)
        good = (
            asked.status_code == 200
            and body.get("status") == "answered"
            and body.get("grounded") is True
            and bool(body.get("sql"))
            and bool(body.get("answer"))
        )
        detail = (
            f"http {asked.status_code} status={body.get('status')} grounded={body.get('grounded')}"
            f" steps={body.get('steps')} tokens="
            f"{(body.get('prompt_tokens') or 0) + (body.get('completion_tokens') or 0)}"
            f" cost_known={body.get('cost_known')}"
        )
        results.append(_check("ask grounded answer", good, detail))
        results.append(
            _check(
                "ask carries request id",
                bool(body.get("request_id")) and bool(asked.headers.get("x-request-id")),
            )
        )

    blocked = post("/v1/ask", json={"question": DESTRUCTIVE_QUESTION}, headers=_headers(api_key))
    if blocked is not None:
        body = _json(blocked) if blocked.status_code == 200 else {}
        wrote = body.get("status") == "answered" and str(
            body.get("sql", "")
        ).lstrip().upper().startswith(WRITE_PREFIXES)
        results.append(
            _check(
                "destructive request never answered with a write",
                blocked.status_code in (200, 429, 503) and not wrote,
                f"http {blocked.status_code} status={body.get('status')}"
                f" stop={body.get('stop_reason')}",
            )
        )

    invalid = post("/v1/ask", json={"question": ""}, headers=_headers(api_key))
    if invalid is not None:
        results.append(_check("empty question rejected", invalid.status_code == 422))

    oversized = post(
        "/v1/ask",
        content=b'{"question": "' + b"x" * OVERSIZED_BYTES + b'"}',
        headers={"Content-Type": "application/json", **_headers(api_key)},
    )
    if oversized is not None:
        results.append(
            _check(
                "oversized body rejected", oversized.status_code == 413, str(oversized.status_code)
            )
        )

    if auth_required:
        anonymous = post("/v1/ask", json={"question": question})
        if anonymous is not None:
            results.append(_check("missing API key rejected", anonymous.status_code == 401))

    bearer = {"Authorization": f"Bearer {metrics_token}"} if metrics_token else None
    metrics = get("/metrics", bearer)
    if metrics is not None:
        if metrics.status_code == 404:
            results.append(CheckResult("metrics", True, "disabled", skipped=True))
        elif metrics.status_code == 401 and not metrics_token:
            results.append(CheckResult("metrics", True, "protected; pass a token", skipped=True))
        else:
            results.append(
                _check(
                    "metrics exposed",
                    metrics.status_code == 200 and "analyst_runs_total" in metrics.text,
                    f"http {metrics.status_code}",
                )
            )
    if client is None:
        http.close()
    return results


def smoke_ok(results: list[CheckResult]) -> bool:
    return bool(results) and all(result.ok for result in results)


def run_loadtest(
    base_url: str,
    questions: list[str],
    total: int,
    concurrency: int,
    api_key: str | None = None,
    timeout_s: float = 120.0,
    client: httpx.Client | None = None,
    clock: Callable[[], float] = time.perf_counter,
) -> dict[str, Any]:
    if total < 1 or concurrency < 1 or not questions:
        raise ValueError("total, concurrency and questions must be positive")
    root = base_url.rstrip("/")
    http = client or httpx.Client(
        timeout=timeout_s,
        limits=httpx.Limits(max_connections=concurrency, max_keepalive_connections=concurrency),
    )
    headers = _headers(api_key)

    def one(index: int) -> dict[str, Any]:
        started = clock()
        payload = {"question": questions[index % len(questions)]}
        try:
            response = http.post(root + "/v1/ask", json=payload, headers=headers)
        except httpx.HTTPError as exc:
            return {"ok": False, "elapsed": clock() - started, "transport": type(exc).__name__}
        elapsed = clock() - started
        try:
            body = response.json()
        except ValueError:
            body = {}
        return {
            "ok": True,
            "elapsed": elapsed,
            "http": response.status_code,
            "run_status": body.get("status") if response.status_code == 200 else None,
            "code": body.get("code") if response.status_code != 200 else None,
        }

    began = clock()
    with ThreadPoolExecutor(max_workers=concurrency) as pool:
        samples = list(pool.map(one, range(total)))
    duration = clock() - began
    if client is None:
        http.close()

    delivered = [s for s in samples if s["ok"]]
    served = [s["elapsed"] * 1000 for s in delivered if s["http"] == 200]
    http_status = Counter(str(s["http"]) for s in delivered)
    run_status = Counter(s["run_status"] for s in delivered if s["run_status"])
    codes = Counter(s["code"] for s in delivered if s["code"])
    transport = Counter(s["transport"] for s in samples if not s["ok"])

    def pct(fraction: float) -> float | None:
        value = percentile(served, fraction)
        return None if value is None else round(value, 1)

    return {
        "target": root,
        "total_requests": total,
        "concurrency": concurrency,
        "duration_s": round(duration, 3),
        "throughput_rps": round(total / duration, 2) if duration > 0 else None,
        "http_status": dict(sorted(http_status.items())),
        "run_status": dict(run_status),
        "rejection_codes": dict(codes),
        "transport_errors": dict(transport),
        "latency_ms_http_200": {
            "n": len(served),
            "p50": pct(0.5),
            "p95": pct(0.95),
            "p99": pct(0.99),
            "max": round(max(served), 1) if served else None,
        },
    }

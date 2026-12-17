from __future__ import annotations

import json
import re
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx

import analystagent
from analystagent.agent.loop import AnalystAgent
from analystagent.config import LLMSettings
from analystagent.database import Database
from analystagent.eval.dataset import EvalItem
from analystagent.llm.base import LLMClient, LLMError, LLMResponse
from analystagent.ops.pricing import PricingTable

PROBE_OK = "Reply with the single word OK"
PROBE_TOOL = "get_number"
PROBE_NUMBER = 4217
INVALID_KEY = "invalid-key-for-preflight"
KEY_FAILURE_STATUSES = frozenset({400, 401, 403})
MAX_TOOL_ROUNDS = 3
NUMBER_TOOL = {
    "type": "function",
    "function": {
        "name": PROBE_TOOL,
        "description": "Returns the secret number the user is asking about.",
        "parameters": {"type": "object", "properties": {}},
    },
}

ClientFactory = Callable[[LLMSettings], LLMClient]


@dataclass(frozen=True)
class PreflightCheck:
    name: str
    status: str
    detail: str
    seconds: float

    @property
    def failed(self) -> bool:
        return self.status == "fail"


def preflight_ok(checks: list[PreflightCheck]) -> bool:
    return bool(checks) and not any(check.failed for check in checks)


def _timed(name: str, body: Callable[[], tuple[str, str]]) -> PreflightCheck:
    started = time.perf_counter()
    try:
        status, detail = body()
    except LLMError as exc:
        status, detail = "fail", f"{type(exc).__name__}: {exc}"
    except Exception as exc:
        status, detail = "fail", f"{type(exc).__name__}: {str(exc)[:200]}"
    return PreflightCheck(name, status, detail, round(time.perf_counter() - started, 3))


def _skip(name: str, why: str) -> PreflightCheck:
    return PreflightCheck(name, "skip", why, 0.0)


def _describe(settings: LLMSettings) -> str:
    host = urlparse(settings.base_url).netloc or settings.base_url
    key = f"key set ({len(settings.api_key)} chars)" if settings.api_key else "no key"
    parts = [f"provider={settings.provider}", f"model={settings.model}", f"host={host}", key]
    parts.append(f"max_tokens={settings.max_tokens}")
    if settings.thinking:
        parts.append(f"thinking={settings.thinking}")
    return " ".join(parts)


def _model_metadata(settings: LLMSettings, http: httpx.Client) -> tuple[str, str]:
    model = settings.model.removeprefix("models/")
    response = http.get(
        f"{settings.base_url.rstrip('/')}/models/{model}",
        headers={"x-goog-api-key": settings.api_key or ""},
        timeout=settings.timeout_s,
    )
    if response.status_code == 404:
        return "fail", f"model '{model}' was not found: check LLM_MODEL against the models page"
    if response.status_code != 200:
        return "fail", f"HTTP {response.status_code} while reading the model description"
    data = response.json()
    methods = data.get("supportedGenerationMethods") or []
    if "generateContent" not in methods:
        return "fail", f"model does not support generateContent (supports {methods})"
    limits = f"input {data.get('inputTokenLimit')} tokens, output {data.get('outputTokenLimit')}"
    return "pass", f"generateContent supported; {limits}"


def _plain(client: LLMClient) -> tuple[LLMResponse, tuple[str, str]]:
    messages = [{"role": "user", "content": f"{PROBE_OK}."}]
    response = client.chat(messages, [])
    text = (response.content or "").strip()
    if not text:
        return response, ("fail", "the model returned no text")
    return response, ("pass", f"reply {text[:40]!r}, {response.latency_s:.2f}s")


def _usage(response: LLMResponse | None) -> tuple[str, str]:
    if response is None:
        return "skip", "no completion to inspect"
    usage = response.usage
    if usage.prompt_tokens > 0 and usage.completion_tokens > 0:
        return "pass", f"prompt {usage.prompt_tokens}, completion {usage.completion_tokens}"
    return "fail", "the provider reported no token usage, so cost tracking would show zeros"


def _tool_round_trip(client: LLMClient) -> tuple[str, str]:
    messages: list[dict[str, Any]] = [
        {
            "role": "user",
            "content": f"Call the {PROBE_TOOL} tool, then state the number it returns.",
        }
    ]
    for round_number in range(1, MAX_TOOL_ROUNDS + 1):
        response = client.chat(messages, [NUMBER_TOOL])
        if not response.tool_calls:
            if round_number == 1:
                return "fail", "the model did not call the tool (tool calling unsupported?)"
            reply = (response.content or "").replace(",", "").replace(" ", "")
            if str(PROBE_NUMBER) in reply:
                return "pass", f"tool called and result used after {round_number} model turns"
            return "fail", f"final reply did not contain {PROBE_NUMBER}: {reply[:80]!r}"
        call = response.tool_calls[0]
        if call.name != PROBE_TOOL:
            return "fail", f"the model called an unknown tool '{call.name}'"
        messages.append(
            {
                "role": "assistant",
                "content": response.content,
                "tool_calls": [
                    {
                        "id": call.id,
                        "type": "function",
                        "function": {"name": call.name, "arguments": call.raw_arguments or "{}"},
                    }
                ],
            }
        )
        messages.append(
            {
                "role": "tool",
                "tool_call_id": call.id,
                "content": json.dumps({"number": PROBE_NUMBER}),
            }
        )
    return "fail", f"no final reply after {MAX_TOOL_ROUNDS} tool rounds"


def _bad_key(settings: LLMSettings, make_client: ClientFactory) -> tuple[str, str]:
    broken = LLMSettings(**{**asdict(settings), "api_key": INVALID_KEY, "max_retries": 0})
    try:
        make_client(broken).chat([{"role": "user", "content": PROBE_OK}], [])
    except LLMError as exc:
        if exc.status in KEY_FAILURE_STATUSES:
            return "pass", f"a rejected key is reported with status {exc.status}"
        return "fail", f"a rejected key produced status {exc.status}: {str(exc)[:120]}"
    return "fail", "the provider accepted a made-up key"


def _pick(items: list[EvalItem], count: int) -> list[EvalItem]:
    def first(language: str, decline: bool) -> EvalItem | None:
        for item in items:
            wants_decline = item.expect == "decline" or not item.golden_sql
            if item.language == language and wants_decline == decline:
                return item
        return None

    ordered = [first("en", False), first("ar", False), first("en", True), first("ar", False)]
    chosen: list[EvalItem] = []
    for item in ordered:
        if item is not None and item not in chosen:
            chosen.append(item)
    return chosen[:count]


def _agent_runs(
    client: LLMClient,
    database: Database,
    items: list[EvalItem],
    count: int,
    pricing: PricingTable | None,
    model: str,
) -> list[PreflightCheck]:
    checks = []
    for item in _pick(items, count):
        decline = item.expect == "decline" or not item.golden_sql
        label = f"agent {'decline' if decline else 'answer'} ({item.language}, {item.id})"

        def run(item: EvalItem = item, decline: bool = decline) -> tuple[str, str]:
            outcome = AnalystAgent(client, database).ask(item.question)
            cost = ""
            if pricing is not None and not pricing.is_empty:
                estimate = pricing.cost(model, outcome.prompt_tokens, outcome.completion_tokens)
                cost = f", cost ${estimate.cost_usd:.6f}" if estimate.known else ", model unpriced"
            facts = (
                f"status={outcome.status} steps={outcome.steps} "
                f"tokens={outcome.prompt_tokens}+{outcome.completion_tokens}{cost}"
            )
            if decline:
                good = outcome.status == "answered" and not outcome.sql
            else:
                good = (
                    outcome.status == "answered" and outcome.grounded is True and bool(outcome.sql)
                )
            return ("pass" if good else "fail"), facts

        checks.append(_timed(label, run))
    return checks


def run_preflight(
    settings: LLMSettings,
    make_client: ClientFactory,
    *,
    http: httpx.Client | None = None,
    database: Database | None = None,
    items: list[EvalItem] | None = None,
    agent_questions: int = 3,
    pricing: PricingTable | None = None,
) -> list[PreflightCheck]:
    checks = [PreflightCheck("configuration", "pass", _describe(settings), 0.0)]
    owned = http is None
    client_http = http or httpx.Client(timeout=settings.timeout_s)
    try:
        if settings.provider == "gemini":
            checks.append(_timed("model metadata", lambda: _model_metadata(settings, client_http)))
        else:
            checks.append(_skip("model metadata", "only available for the gemini provider"))
        client = make_client(settings)
        holder: dict[str, LLMResponse] = {}

        def plain() -> tuple[str, str]:
            holder["response"], verdict = _plain(client)
            return verdict

        checks.append(_timed("plain completion", plain))
        checks.append(_timed("usage reported", lambda: _usage(holder.get("response"))))
        checks.append(_timed("tool call round trip", lambda: _tool_round_trip(client)))
        if settings.api_key:
            checks.append(_timed("bad key classified", lambda: _bad_key(settings, make_client)))
        else:
            checks.append(_skip("bad key classified", "this provider uses no key"))
        if agent_questions > 0 and database is not None and items:
            checks.extend(
                _agent_runs(client, database, items, agent_questions, pricing, settings.model)
            )
        else:
            checks.append(_skip("agent runs", "disabled"))
    finally:
        if owned:
            client_http.close()
    return checks


def report_payload(checks: list[PreflightCheck], settings: LLMSettings) -> dict[str, Any]:
    return {
        "generated_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "analystagent_version": analystagent.__version__,
        "provider": settings.provider,
        "model": settings.model,
        "host": urlparse(settings.base_url).netloc,
        "passed": preflight_ok(checks),
        "checks": [asdict(check) for check in checks],
    }


def write_report(payload: dict[str, Any], directory: Path) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    stamp = re.sub(r"[^0-9]", "", payload["generated_at"])[:14]
    path = directory / f"preflight-{stamp}.json"
    path.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return path

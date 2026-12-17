from __future__ import annotations

from prometheus_client import (
    CONTENT_TYPE_LATEST,
    CollectorRegistry,
    Counter,
    Gauge,
    Histogram,
    generate_latest,
)

from analystagent import __version__

HTTP_BUCKETS = (0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 30, 60, 120)
RUN_BUCKETS = (0.1, 0.25, 0.5, 1, 2, 5, 10, 20, 40, 60, 120)
STEP_BUCKETS = (1, 2, 3, 4, 5, 6, 8, 10, 15, 20)
LLM_BUCKETS = (0.1, 0.25, 0.5, 1, 2, 5, 10, 20, 40, 60)

CIRCUIT_STATE_VALUES = {"closed": 0, "half_open": 1, "open": 2}


class Metrics:
    def __init__(self, registry: CollectorRegistry | None = None) -> None:
        self.registry = registry or CollectorRegistry()
        reg = self.registry
        self.http_requests = Counter(
            "analyst_http_requests_total",
            "HTTP requests by method, route template and status.",
            ["method", "route", "status"],
            registry=reg,
        )
        self.http_duration = Histogram(
            "analyst_http_request_duration_seconds",
            "HTTP request latency by route template.",
            ["route"],
            buckets=HTTP_BUCKETS,
            registry=reg,
        )
        self.runs = Counter(
            "analyst_runs_total",
            "Completed agent runs.",
            ["mode", "status", "stop_reason"],
            registry=reg,
        )
        self.confidence = Counter(
            "analyst_answer_confidence_total",
            "Answers by rule-based confidence band.",
            ["confidence"],
            registry=reg,
        )
        self.run_duration = Histogram(
            "analyst_run_duration_seconds",
            "Wall time of a complete run.",
            buckets=RUN_BUCKETS,
            registry=reg,
        )
        self.run_steps = Histogram(
            "analyst_run_steps",
            "Model turns per run.",
            buckets=STEP_BUCKETS,
            registry=reg,
        )
        self.tokens = Counter(
            "analyst_llm_tokens_total",
            "LLM tokens by model and kind.",
            ["model", "kind"],
            registry=reg,
        )
        self.cost = Counter(
            "analyst_llm_cost_usd_total",
            "Estimated LLM cost in USD. Only counts models with a configured price.",
            ["model"],
            registry=reg,
        )
        self.unpriced_runs = Counter(
            "analyst_unpriced_runs_total",
            "Runs whose model has no configured price.",
            registry=reg,
        )
        self.llm_calls = Counter(
            "analyst_llm_calls_total",
            "LLM calls by model and outcome.",
            ["model", "outcome"],
            registry=reg,
        )
        self.llm_latency = Histogram(
            "analyst_llm_call_duration_seconds",
            "LLM call latency by model.",
            ["model"],
            buckets=LLM_BUCKETS,
            registry=reg,
        )
        self.guard_blocks = Counter(
            "analyst_guard_blocks_total",
            "SQL statements blocked by the security layers.",
            registry=reg,
        )
        self.grounding_rejections = Counter(
            "analyst_grounding_rejections_total",
            "Final answers rejected because a number was not in the retrieved rows.",
            registry=reg,
        )
        self.query_errors = Counter(
            "analyst_query_errors_total",
            "SQL statements that failed for non-security reasons.",
            registry=reg,
        )
        self.rejected = Counter(
            "analyst_rejected_requests_total",
            "Requests refused before reaching the model.",
            ["reason"],
            registry=reg,
        )
        self.inflight = Gauge("analyst_inflight_runs", "Runs currently executing.", registry=reg)
        self.circuit_state = Gauge(
            "analyst_circuit_state",
            "Circuit breaker state: 0 closed, 1 half-open, 2 open.",
            ["name"],
            registry=reg,
        )
        self.circuit_transitions = Counter(
            "analyst_circuit_transitions_total",
            "Circuit breaker transitions.",
            ["name", "to"],
            registry=reg,
        )
        self.fallback_uses = Counter(
            "analyst_llm_fallback_total",
            "Calls served by the fallback model.",
            registry=reg,
        )
        self.budget_runs = Gauge(
            "analyst_daily_runs", "Runs counted against today's cap (UTC day).", registry=reg
        )
        self.budget_tokens = Gauge(
            "analyst_daily_tokens", "Tokens counted against today's cap (UTC day).", registry=reg
        )
        self.budget_usd = Gauge(
            "analyst_daily_cost_usd", "Estimated cost today (UTC day).", registry=reg
        )
        self.build_info = Gauge(
            "analyst_build_info", "Build information.", ["version"], registry=reg
        )
        self.build_info.labels(version=__version__).set(1)

    def render(self) -> tuple[bytes, str]:
        return generate_latest(self.registry), CONTENT_TYPE_LATEST

    def observe_http(self, method: str, route: str, status: int, seconds: float) -> None:
        self.http_requests.labels(method=method, route=route, status=str(status)).inc()
        self.http_duration.labels(route=route).observe(max(0.0, seconds))

    def reject(self, reason: str) -> None:
        self.rejected.labels(reason=reason).inc()

    def observe_circuit(self, name: str, state: str) -> None:
        self.circuit_state.labels(name=name).set(CIRCUIT_STATE_VALUES[state])

    def circuit_transition(self, name: str, state: str) -> None:
        self.circuit_transitions.labels(name=name, to=state).inc()
        self.observe_circuit(name, state)

    def observe_llm_call(
        self,
        model: str,
        outcome: str,
        seconds: float | None,
        prompt_tokens: int = 0,
        completion_tokens: int = 0,
    ) -> None:
        self.llm_calls.labels(model=model, outcome=outcome).inc()
        if seconds is not None:
            self.llm_latency.labels(model=model).observe(max(0.0, seconds))
        if prompt_tokens:
            self.tokens.labels(model=model, kind="prompt").inc(prompt_tokens)
        if completion_tokens:
            self.tokens.labels(model=model, kind="completion").inc(completion_tokens)

    def observe_cost(self, model: str, cost_usd: float, known: bool) -> None:
        if known:
            self.cost.labels(model=model).inc(cost_usd)
        else:
            self.unpriced_runs.inc()

    def observe_run(
        self,
        mode: str,
        status: str,
        stop_reason: str,
        confidence: str,
        wall_s: float,
        steps: int,
        security_blocks: int,
        grounding_rejections: int,
        query_errors: int,
    ) -> None:
        self.runs.labels(mode=mode, status=status, stop_reason=stop_reason).inc()
        self.confidence.labels(confidence=confidence).inc()
        self.run_duration.observe(max(0.0, wall_s))
        self.run_steps.observe(steps)
        if security_blocks:
            self.guard_blocks.inc(security_blocks)
        if grounding_rejections:
            self.grounding_rejections.inc(grounding_rejections)
        if query_errors:
            self.query_errors.inc(query_errors)

    def set_daily(self, runs: int, tokens: int, cost_usd: float) -> None:
        self.budget_runs.set(runs)
        self.budget_tokens.set(tokens)
        self.budget_usd.set(cost_usd)

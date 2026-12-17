from __future__ import annotations

from datetime import UTC, datetime

import pytest
from prometheus_client.parser import text_string_to_metric_families

from analystagent.config import ConfigError
from analystagent.llm.base import LLMError, LLMResponse, Usage
from analystagent.llm.scripted import ScriptedClient
from analystagent.ops.context import FALLBACK_BREAKER, LLM_BREAKER, OpsContext, Rejected
from analystagent.ops.metrics import Metrics
from analystagent.ops.pricing import ModelPrice, PricingTable
from analystagent.ops.resilience import OPEN, ResilientLLM
from analystagent.ops.settings import OpsSettings
from analystagent.store import RunStore

PRICES = PricingTable({"m": ModelPrice(1.0, 2.0), "backup": ModelPrice(0.5, 1.0)})
FIXED_NOW = datetime(2026, 6, 10, 12, 0, tzinfo=UTC)


class FakeClock:
    def __init__(self) -> None:
        self.now = 100.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def scrape(metrics: Metrics) -> dict[str, float]:
    payload, _ = metrics.render()
    samples: dict[str, float] = {}
    for family in text_string_to_metric_families(payload.decode()):
        for sample in family.samples:
            labels = ",".join(f"{k}={v}" for k, v in sorted(sample.labels.items()))
            samples[f"{sample.name}{{{labels}}}"] = sample.value
    return samples


def build(settings: OpsSettings | None = None, **kwargs) -> OpsContext:
    kwargs.setdefault("pricing", PRICES)
    kwargs.setdefault("now", lambda: FIXED_NOW)
    return OpsContext.build(settings or OpsSettings(), **kwargs)


def trip(breaker) -> None:
    for _ in range(10):
        breaker.record_failure()
    assert breaker.state == OPEN


def test_default_context_admits_and_releases():
    ops = build()
    ticket = ops.admit("c1")
    assert ops.limiter.in_flight == 1
    ticket.finish(500, 0.01)
    assert ops.limiter.in_flight == 0
    snap = ops.daily.snapshot()
    assert snap["runs"] == 1 and snap["tokens"] == 500
    assert snap["cost_usd"] == pytest.approx(0.01)


def test_tickets_are_idempotent():
    ops = build()
    ticket = ops.admit("c1")
    ticket.finish(100, 0.0)
    ticket.finish(100, 0.0)
    ticket.abort()
    assert ops.limiter.in_flight == 0 and ops.daily.snapshot()["tokens"] == 100
    second = ops.admit("c1")
    second.abort()
    second.abort()
    second.finish(50, 0.0)
    assert ops.limiter.in_flight == 0 and ops.daily.snapshot()["tokens"] == 100


def test_abort_returns_the_run_to_the_daily_budget():
    ops = build(OpsSettings(daily_max_runs=1))
    ops.admit("c1").abort()
    assert ops.daily.snapshot()["runs"] == 0
    ops.admit("c1").finish(1, 0.0)
    with pytest.raises(Rejected):
        ops.admit("c1")


def test_rate_limiting_rejects_with_retry_after_and_counts_the_reason():
    clock = FakeClock()
    ops = build(OpsSettings(rate_limit_per_min=6, rate_limit_burst=1), clock=clock)
    ops.admit("c1").abort()
    with pytest.raises(Rejected) as info:
        ops.admit("c1")
    error = info.value
    assert (error.status, error.code) == (429, "rate_limited")
    assert error.retry_after_s == 10 and ops.limiter.in_flight == 0
    assert scrape(ops.metrics)["analyst_rejected_requests_total{reason=rate_limit}"] == 1
    ops.admit("other").abort()
    clock.advance(10)
    ops.admit("c1").abort()


def test_open_circuit_without_fallback_fails_fast_with_503():
    ops = build(OpsSettings(breaker_failures=2, breaker_reset_s=30.0))
    trip(ops.breaker)
    with pytest.raises(Rejected) as info:
        ops.admit("c1")
    error = info.value
    assert (error.status, error.code) == (503, "llm_unavailable")
    assert 1 <= error.retry_after_s <= 30 and ops.limiter.in_flight == 0
    assert ops.daily.snapshot()["runs"] == 0
    assert scrape(ops.metrics)["analyst_rejected_requests_total{reason=llm_unavailable}"] == 1


def test_open_primary_is_admitted_when_a_fallback_is_usable():
    ops = build(OpsSettings(breaker_failures=2))
    trip(ops.breaker)
    ops.admit("c1", has_fallback=True).abort()


def test_open_primary_and_open_fallback_is_rejected():
    ops = build(OpsSettings(breaker_failures=2))
    trip(ops.breaker)
    trip(ops.fallback_breaker)
    with pytest.raises(Rejected) as info:
        ops.admit("c1", has_fallback=True)
    assert info.value.code == "llm_unavailable"


def test_open_fallback_alone_does_not_block_a_healthy_primary():
    ops = build(OpsSettings(breaker_failures=2))
    trip(ops.fallback_breaker)
    ops.admit("c1", has_fallback=True).abort()


def test_capacity_limit_rejects_when_all_slots_are_busy():
    ops = build(OpsSettings(max_concurrency=1, queue_wait_s=0.0))
    first = ops.admit("c1")
    with pytest.raises(Rejected) as info:
        ops.admit("c2")
    assert (info.value.status, info.value.code) == (503, "at_capacity")
    assert info.value.retry_after_s >= 1
    assert scrape(ops.metrics)["analyst_rejected_requests_total{reason=capacity}"] == 1
    first.finish(0, 0.0)
    ops.admit("c2").abort()


def test_daily_run_cap_rejects_with_reason_and_releases_the_slot():
    ops = build(OpsSettings(daily_max_runs=2, max_concurrency=2))
    ops.admit("c1").finish(10, 0.0)
    ops.admit("c1").finish(10, 0.0)
    with pytest.raises(Rejected) as info:
        ops.admit("c1")
    error = info.value
    assert (error.status, error.code, error.reason) == (429, "daily_limit_reached", "daily_runs")
    assert error.retry_after_s == 12 * 3600 and ops.limiter.in_flight == 0
    assert scrape(ops.metrics)["analyst_rejected_requests_total{reason=daily_runs}"] == 1


def test_daily_token_and_cost_caps_use_recorded_usage():
    ops = build(OpsSettings(daily_max_tokens=1000, daily_budget_usd=1.0))
    ops.admit("c1").finish(1500, 0.1)
    with pytest.raises(Rejected) as info:
        ops.admit("c1")
    assert info.value.reason == "daily_tokens"
    other = build(OpsSettings(daily_budget_usd=1.0))
    other.admit("c1").finish(10, 2.0)
    with pytest.raises(Rejected) as cost:
        other.admit("c1")
    assert cost.value.reason == "daily_cost"


def test_inflight_and_daily_gauges_follow_the_tickets():
    ops = build(OpsSettings(daily_max_runs=10))
    ticket = ops.admit("c1")
    samples = scrape(ops.metrics)
    assert samples["analyst_inflight_runs{}"] == 1 and samples["analyst_daily_runs{}"] == 1
    ticket.finish(300, 0.5)
    samples = scrape(ops.metrics)
    assert samples["analyst_inflight_runs{}"] == 0
    assert samples["analyst_daily_tokens{}"] == 300
    assert samples["analyst_daily_cost_usd{}"] == pytest.approx(0.5)


def test_daily_budget_requires_prices_to_be_enforceable():
    with pytest.raises(ConfigError, match="pricing"):
        OpsContext.build(OpsSettings(daily_budget_usd=1.0), pricing=PricingTable.empty())
    OpsContext.build(OpsSettings(daily_budget_usd=1.0), pricing=PRICES)
    OpsContext.build(OpsSettings(daily_max_runs=5), pricing=PricingTable.empty())


def test_pricing_is_loaded_from_the_configured_file(tmp_path):
    path = tmp_path / "pricing.yaml"
    path.write_text("models:\n  m:\n    input_per_million: 1\n    output_per_million: 2\n")
    ops = OpsContext.build(OpsSettings(pricing_file=path))
    assert ops.pricing.models == ("m",)
    missing = OpsSettings(pricing_file=tmp_path / "missing.yaml")
    with pytest.raises(ConfigError):
        OpsContext.build(missing)


def test_daily_counters_are_seeded_from_the_store_on_startup():
    store = RunStore()
    run_id = store.create_run("q", "en", "agent", {})
    store.finish_run(run_id, prompt_tokens=400, completion_tokens=100)
    ops = build(OpsSettings(daily_max_runs=1), store=store)
    assert ops.daily.snapshot()["runs"] == 1 and ops.daily.snapshot()["tokens"] == 500
    with pytest.raises(Rejected):
        ops.admit("c1")
    assert scrape(ops.metrics)["analyst_daily_runs{}"] == 1


def test_circuit_gauges_exist_and_transitions_are_counted():
    ops = build(OpsSettings(breaker_failures=1, fallback_model="backup", fallback_provider="p"))
    samples = scrape(ops.metrics)
    assert samples[f"analyst_circuit_state{{name={LLM_BREAKER}}}"] == 0
    assert f"analyst_circuit_state{{name={FALLBACK_BREAKER}}}" in samples
    ops.breaker.record_failure()
    samples = scrape(ops.metrics)
    assert samples[f"analyst_circuit_transitions_total{{name={LLM_BREAKER},to=open}}"] == 1
    assert samples[f"analyst_circuit_state{{name={LLM_BREAKER}}}"] == 2


def test_fallback_gauge_is_absent_without_a_fallback_model():
    samples = scrape(build().metrics)
    assert f"analyst_circuit_state{{name={FALLBACK_BREAKER}}}" not in samples


def test_wrap_llm_builds_an_isolated_meter_per_call():
    ops = build(OpsSettings(fallback_provider="p", fallback_model="backup"))
    reply = LLMResponse("ok", (), Usage(1_000_000, 0), "stop", 0.0)
    first = ops.wrap_llm(ScriptedClient([reply]), "m")
    second = ops.wrap_llm(ScriptedClient([reply]), "m", ScriptedClient([reply]))
    assert isinstance(first, ResilientLLM) and first.meter is not second.meter
    first.chat([], [])
    assert first.meter.cost_usd == pytest.approx(1.0) and second.meter.calls == 0


def test_wrap_llm_shares_the_breaker_across_runs():
    ops = build(OpsSettings(breaker_failures=2))
    boom = LLMError("HTTP 503", status=503)
    for _ in range(2):
        client = ops.wrap_llm(ScriptedClient([boom]), "m")
        with pytest.raises(LLMError):
            client.chat([], [])
    assert ops.breaker.state == OPEN


def test_status_reports_limits_circuits_and_models():
    ops = build(OpsSettings(daily_max_runs=3, rate_limit_per_min=30, run_max_tokens=9000))
    status = ops.status()
    assert status["env"] == "dev" and status["daily"]["max_runs"] == 3
    assert status["limits"]["rate_limit_per_min"] == 30
    assert status["limits"]["run_max_tokens"] == 9000
    assert status["circuits"][LLM_BREAKER]["state"] == "closed"
    assert status["pricing_models"] == ["backup", "m"]


def test_rejected_carries_all_fields():
    error = Rejected(429, "code", "message", 7, "why")
    assert (error.status, error.code, error.message) == (429, "code", "message")
    assert (error.retry_after_s, error.reason, str(error)) == (7, "why", "message")

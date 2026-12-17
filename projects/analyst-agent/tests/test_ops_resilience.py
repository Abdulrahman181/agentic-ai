from __future__ import annotations

import threading
import time
from datetime import UTC, datetime, timedelta

import pytest

from analystagent.llm.base import LLMError, LLMResponse, LLMToolFormatError, Usage
from analystagent.llm.scripted import ScriptedClient, text_response
from analystagent.ops.metrics import Metrics
from analystagent.ops.pricing import ModelPrice, PricingTable
from analystagent.ops.resilience import (
    CLOSED,
    HALF_OPEN,
    OPEN,
    CapacityError,
    CircuitBreaker,
    CircuitOpenError,
    ConcurrencyLimiter,
    DailyBudget,
    RateLimiter,
    ResilientLLM,
    UsageMeter,
    client_address,
    counts_against_breaker,
    hash_client,
)
from analystagent.store import RunStore


class FakeClock:
    def __init__(self, start: float = 1000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


PRICES = PricingTable({"primary": ModelPrice(1.0, 2.0), "backup": ModelPrice(0.5, 1.0)})


def reply(prompt=100, completion=20) -> LLMResponse:
    return LLMResponse("ok", (), Usage(prompt, completion), "stop", 0.0)


def make_breaker(threshold=3, reset=10.0, clock=None, events=None):
    return CircuitBreaker(
        "llm",
        threshold,
        reset,
        clock or FakeClock(),
        (lambda name, state: events.append((name, state))) if events is not None else None,
    )


def test_breaker_starts_closed_and_allows_calls():
    breaker = make_breaker()
    assert breaker.state == CLOSED and breaker.allow() is True
    assert breaker.retry_after_s() == 0.0


def test_breaker_opens_after_consecutive_failures():
    events: list = []
    breaker = make_breaker(threshold=3, events=events)
    breaker.record_failure()
    breaker.record_failure()
    assert breaker.state == CLOSED
    breaker.record_failure()
    assert breaker.state == OPEN and breaker.allow() is False
    assert events == [("llm", OPEN)]


def test_success_resets_the_failure_streak():
    breaker = make_breaker(threshold=3)
    for _ in range(2):
        breaker.record_failure()
    breaker.record_success()
    for _ in range(2):
        breaker.record_failure()
    assert breaker.state == CLOSED


def test_open_circuit_reports_remaining_cooldown():
    clock = FakeClock()
    breaker = make_breaker(threshold=1, reset=10, clock=clock)
    breaker.record_failure()
    assert breaker.retry_after_s() == pytest.approx(10.0)
    clock.advance(4)
    assert breaker.retry_after_s() == pytest.approx(6.0)


def test_half_open_admits_exactly_one_probe():
    clock = FakeClock()
    breaker = make_breaker(threshold=1, reset=10, clock=clock)
    breaker.record_failure()
    clock.advance(10)
    assert breaker.state == HALF_OPEN
    assert breaker.allow() is True
    assert breaker.allow() is False


def test_successful_probe_closes_the_circuit():
    clock = FakeClock()
    events: list = []
    breaker = make_breaker(threshold=1, reset=5, clock=clock, events=events)
    breaker.record_failure()
    clock.advance(5)
    assert breaker.allow() is True
    breaker.record_success()
    assert breaker.state == CLOSED and breaker.allow() is True
    assert [state for _, state in events] == [OPEN, HALF_OPEN, CLOSED]


def test_failed_probe_reopens_with_a_fresh_cooldown():
    clock = FakeClock()
    breaker = make_breaker(threshold=1, reset=5, clock=clock)
    breaker.record_failure()
    clock.advance(5)
    assert breaker.allow() is True
    breaker.record_failure()
    assert breaker.state == OPEN
    assert breaker.retry_after_s() == pytest.approx(5.0)
    clock.advance(5)
    assert breaker.state == HALF_OPEN


def test_late_results_while_open_are_ignored():
    breaker = make_breaker(threshold=1)
    breaker.record_failure()
    breaker.record_success()
    breaker.record_failure()
    assert breaker.state == OPEN


def test_reset_and_snapshot():
    breaker = make_breaker(threshold=1)
    breaker.record_failure()
    assert breaker.snapshot() == {"name": "llm", "state": OPEN, "consecutive_failures": 1}
    breaker.reset()
    assert breaker.state == CLOSED and breaker.snapshot()["consecutive_failures"] == 0


def test_breaker_rejects_invalid_configuration():
    with pytest.raises(ValueError):
        CircuitBreaker("x", failure_threshold=0)
    with pytest.raises(ValueError):
        CircuitBreaker("x", reset_s=0)


def test_only_provider_side_errors_count_against_the_breaker():
    assert counts_against_breaker(LLMError("down")) is True
    assert counts_against_breaker(LLMError("boom", status=503)) is True
    assert counts_against_breaker(LLMError("auth", status=401)) is True
    assert counts_against_breaker(LLMError("rate", status=429)) is True
    assert counts_against_breaker(LLMError("bad", status=400)) is False
    assert counts_against_breaker(LLMError("big", status=413)) is False
    assert counts_against_breaker(LLMToolFormatError("tool")) is False
    assert counts_against_breaker(RuntimeError("bug")) is True


def test_circuit_open_error_carries_the_retry_hint():
    error = CircuitOpenError("llm", 4.2)
    assert isinstance(error, LLMError) and error.retry_after_s == 4.2
    assert "retry in 5s" in str(error)


def make_llm(primary_script, fallback_script=None, threshold=3, metrics=None, clock=None):
    clock = clock or FakeClock()
    breaker = CircuitBreaker("llm", threshold, 10.0, clock)
    fallback_breaker = CircuitBreaker("llm_fallback", threshold, 10.0, clock)
    meter = UsageMeter(PRICES)
    fallback = ScriptedClient(fallback_script) if fallback_script is not None else None
    llm = ResilientLLM(
        ScriptedClient(primary_script),
        "primary",
        breaker,
        meter,
        metrics,
        fallback=fallback,
        fallback_model="backup" if fallback is not None else None,
        fallback_breaker=fallback_breaker,
    )
    return llm, breaker, fallback_breaker, meter


def test_successful_calls_are_metered_and_priced():
    llm, _, _, meter = make_llm([reply(1_000_000, 500_000)])
    llm.chat([], [])
    assert (meter.prompt_tokens, meter.completion_tokens, meter.total_tokens) == (
        1_000_000,
        500_000,
        1_500_000,
    )
    assert meter.cost_usd == pytest.approx(2.0) and meter.cost_known is True
    assert meter.calls == 1 and meter.fallback_used is False
    assert meter.models == {"primary": 1}


def test_unpriced_models_make_the_run_cost_unknown():
    meter = UsageMeter(PricingTable.empty())
    llm = ResilientLLM(ScriptedClient([reply()]), "mystery", CircuitBreaker("x"), meter)
    llm.chat([], [])
    assert meter.cost_known is False and meter.cost_usd == 0.0 and meter.total_tokens == 120


def test_provider_failures_open_the_circuit_then_fail_fast():
    boom = LLMError("HTTP 503", status=503)
    llm, breaker, _, _ = make_llm([boom, boom, boom], threshold=3)
    for _ in range(3):
        with pytest.raises(LLMError):
            llm.chat([], [])
    assert breaker.state == OPEN
    with pytest.raises(CircuitOpenError) as info:
        llm.chat([], [])
    assert info.value.retry_after_s > 0


def test_fast_failure_does_not_call_the_provider():
    primary = ScriptedClient([reply()])
    breaker = CircuitBreaker("llm", 1, 30.0, FakeClock())
    breaker.record_failure()
    llm = ResilientLLM(primary, "primary", breaker, UsageMeter(PRICES))
    with pytest.raises(CircuitOpenError):
        llm.chat([], [])
    assert primary.calls == []


def test_tool_format_errors_do_not_trip_the_breaker():
    llm, breaker, _, _ = make_llm([LLMToolFormatError("bad tool")] * 5, threshold=2)
    for _ in range(5):
        with pytest.raises(LLMToolFormatError):
            llm.chat([], [])
    assert breaker.state == CLOSED


def test_request_scoped_http_errors_do_not_trip_the_breaker():
    llm, breaker, _, _ = make_llm([LLMError("HTTP 400", status=400)] * 4, threshold=2)
    for _ in range(4):
        with pytest.raises(LLMError):
            llm.chat([], [])
    assert breaker.state == CLOSED


def test_unexpected_exceptions_propagate_and_count():
    llm, breaker, _, _ = make_llm([RuntimeError("bug")] * 2, threshold=2)
    for _ in range(2):
        with pytest.raises(RuntimeError):
            llm.chat([], [])
    assert breaker.state == OPEN


def test_fallback_serves_the_call_when_the_primary_fails():
    metrics = Metrics()
    llm, breaker, _, meter = make_llm(
        [LLMError("HTTP 503", status=503)], [reply(1_000_000, 0)], metrics=metrics
    )
    response = llm.chat([], [])
    assert response.content == "ok"
    assert meter.fallback_used is True and meter.models == {"backup": 1}
    assert meter.cost_usd == pytest.approx(0.5)
    payload = metrics.render()[0].decode()
    assert "analyst_llm_fallback_total 1.0" in payload
    assert 'analyst_llm_calls_total{model="primary",outcome="error"} 1.0' in payload


def test_fallback_is_used_while_the_primary_circuit_is_open():
    breaker_clock = FakeClock()
    llm, breaker, _, meter = make_llm([reply()], [reply(), reply()], clock=breaker_clock)
    breaker.record_failure()
    breaker.record_failure()
    breaker.record_failure()
    assert breaker.state == OPEN
    llm.chat([], [])
    llm.chat([], [])
    assert meter.models == {"backup": 2}


def test_fallback_is_skipped_for_request_scoped_errors():
    llm, _, _, meter = make_llm([LLMError("HTTP 400", status=400)], [reply()])
    with pytest.raises(LLMError):
        llm.chat([], [])
    assert meter.calls == 0


def test_fallback_is_skipped_for_tool_format_errors():
    llm, _, _, meter = make_llm([LLMToolFormatError("bad")], [reply()])
    with pytest.raises(LLMToolFormatError):
        llm.chat([], [])
    assert meter.calls == 0


def test_both_providers_failing_raises_the_fallback_error_chained_to_the_first():
    first = LLMError("primary down", status=503)
    llm, _, _, _ = make_llm([first], [LLMError("backup down", status=503)])
    with pytest.raises(LLMError, match="backup down") as info:
        llm.chat([], [])
    assert info.value.__cause__ is first


def test_open_fallback_circuit_raises_circuit_open():
    llm, breaker, fallback_breaker, _ = make_llm([LLMError("down", status=503)], [reply()], 1)
    fallback_breaker.record_failure()
    with pytest.raises(CircuitOpenError) as info:
        llm.chat([], [])
    assert info.value.name == "llm_fallback" and breaker.state == OPEN


def test_fallback_client_requires_a_model_name():
    with pytest.raises(ValueError):
        ResilientLLM(
            ScriptedClient([]),
            "p",
            CircuitBreaker("x"),
            UsageMeter(PRICES),
            fallback=ScriptedClient([]),
        )


def test_resilient_client_passes_messages_and_tools_through():
    primary = ScriptedClient([text_response("hi")])
    llm = ResilientLLM(primary, "primary", CircuitBreaker("x"), UsageMeter(PRICES))
    llm.chat([{"role": "user", "content": "q"}], [{"name": "tool"}])
    assert primary.calls == [[{"role": "user", "content": "q"}]]
    assert primary.tool_specs == [[{"name": "tool"}]]


def test_usage_meter_is_thread_safe():
    meter = UsageMeter(PRICES)

    def work():
        for _ in range(200):
            meter.add("primary", 10, 5)

    threads = [threading.Thread(target=work) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert meter.calls == 1600 and meter.total_tokens == 1600 * 15


def test_concurrency_limiter_enforces_the_limit_and_releases():
    limiter = ConcurrencyLimiter(2, 0.0)
    assert limiter.acquire() and limiter.acquire()
    assert limiter.in_flight == 2 and limiter.acquire() is False
    limiter.release()
    assert limiter.in_flight == 1 and limiter.acquire() is True


def test_concurrency_slot_context_manager_releases_on_error():
    limiter = ConcurrencyLimiter(1, 0.0)
    with pytest.raises(ValueError), limiter.slot():
        raise ValueError("inside")
    assert limiter.in_flight == 0
    with limiter.slot():
        with pytest.raises(CapacityError), limiter.slot():
            pass


def test_concurrency_limiter_waits_for_a_free_slot():
    limiter = ConcurrencyLimiter(1, 2.0)
    assert limiter.acquire()
    threading.Timer(0.15, limiter.release).start()
    started = time.monotonic()
    assert limiter.acquire() is True
    assert 0.1 <= time.monotonic() - started < 1.5


def test_concurrency_limiter_times_out_when_nothing_frees_up():
    limiter = ConcurrencyLimiter(1, 0.1)
    assert limiter.acquire()
    assert limiter.acquire() is False


def test_concurrency_limiter_validates_its_limit():
    with pytest.raises(ValueError):
        ConcurrencyLimiter(0)


def test_rate_limiter_allows_a_burst_then_refuses():
    clock = FakeClock()
    limiter = RateLimiter(60, 3, clock)
    assert [limiter.check("a").allowed for _ in range(4)] == [True, True, True, False]


def test_rate_limiter_tells_the_client_when_to_retry_and_refills():
    clock = FakeClock()
    limiter = RateLimiter(6, 1, clock)
    assert limiter.check("a").allowed
    denied = limiter.check("a")
    assert denied.allowed is False and denied.retry_after_s == 10
    clock.advance(10)
    assert limiter.check("a").allowed is True


def test_rate_limiter_isolates_clients():
    limiter = RateLimiter(60, 1, FakeClock())
    assert limiter.check("a").allowed and not limiter.check("a").allowed
    assert limiter.check("b").allowed


def test_rate_limiter_does_not_exceed_burst_after_idle_time():
    clock = FakeClock()
    limiter = RateLimiter(60, 2, clock)
    clock.advance(3600)
    assert [limiter.check("a").allowed for _ in range(3)] == [True, True, False]


def test_disabled_rate_limiter_allows_everything():
    limiter = RateLimiter(0)
    assert limiter.enabled is False
    assert all(limiter.check("a").allowed for _ in range(100)) and len(limiter) == 0


def test_rate_limiter_memory_is_bounded():
    limiter = RateLimiter(60, 5, FakeClock(), max_clients=50)
    for index in range(500):
        limiter.check(f"client-{index}")
    assert len(limiter) == 50


def test_rate_limiter_rejects_negative_settings():
    with pytest.raises(ValueError):
        RateLimiter(-1)


def day(hour=12, d=1):
    return datetime(2026, 3, d, hour, 0, tzinfo=UTC)


class FakeNow:
    def __init__(self, moment):
        self.moment = moment

    def __call__(self):
        return self.moment


def test_daily_run_cap_is_exact_under_concurrency():
    budget = DailyBudget(max_runs=5, now=FakeNow(day()))
    results = []

    def work():
        results.append(budget.admit().allowed)

    threads = [threading.Thread(target=work) for _ in range(20)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert results.count(True) == 5 and results.count(False) == 15


def test_daily_budget_blocks_on_tokens_and_cost_with_a_reason():
    budget = DailyBudget(max_tokens=1000, max_usd=1.0, now=FakeNow(day()))
    assert budget.admit().allowed
    budget.record(1200, 0.1)
    blocked = budget.admit()
    assert blocked.allowed is False and blocked.reason == "daily_tokens"
    other = DailyBudget(max_usd=1.0, now=FakeNow(day()))
    other.record(10, 1.5)
    assert other.admit().reason == "daily_cost"


def test_blocked_requests_report_seconds_until_midnight_utc():
    budget = DailyBudget(max_runs=1, now=FakeNow(day(hour=23)))
    budget.admit()
    assert budget.admit().retry_after_s == 3600


def test_released_runs_are_not_counted():
    budget = DailyBudget(max_runs=1, now=FakeNow(day()))
    assert budget.admit().allowed
    budget.release()
    assert budget.admit().allowed


def test_budget_resets_on_a_new_utc_day():
    now = FakeNow(day(d=1))
    budget = DailyBudget(max_runs=1, now=now)
    assert budget.admit().allowed and not budget.admit().allowed
    now.moment = day(d=2)
    assert budget.admit().allowed
    assert budget.snapshot()["day"] == "2026-03-02"


def test_budget_is_seeded_from_the_store_so_restarts_keep_the_count():
    store = RunStore()
    stamp = datetime.now(UTC)
    for _ in range(3):
        run_id = store.create_run("q", "en", "agent", {})
        store.finish_run(run_id, prompt_tokens=100, completion_tokens=50)
        store.annotate_run(run_id, cost_usd=0.01)
    budget = DailyBudget(max_runs=3, max_tokens=10_000, store=store, now=FakeNow(stamp))
    snapshot = budget.snapshot()
    assert snapshot["runs"] == 3 and snapshot["tokens"] == 450
    assert snapshot["cost_usd"] == pytest.approx(0.03)
    assert budget.admit().reason == "daily_runs"


def test_disabled_budget_reports_itself_and_admits():
    budget = DailyBudget(now=FakeNow(day()))
    assert budget.enabled is False and budget.admit().allowed


def test_snapshot_exposes_caps_and_reset_time():
    budget = DailyBudget(max_runs=9, max_tokens=5, max_usd=2.5, now=FakeNow(day(hour=0)))
    snapshot = budget.snapshot()
    assert snapshot["max_runs"] == 9 and snapshot["max_tokens"] == 5 and snapshot["max_usd"] == 2.5
    assert snapshot["resets_in_s"] == 86400


def test_client_address_trusts_only_the_proxy_appended_hop():
    assert client_address("10.0.0.1", "1.2.3.4, 5.6.7.8", False) == "10.0.0.1"
    assert client_address("10.0.0.1", "spoofed, 5.6.7.8", True) == "5.6.7.8"
    assert client_address(None, None, False) == "unknown"
    assert client_address("10.0.0.1", " , ", True) == "10.0.0.1"


def test_client_hash_is_stable_per_process_and_not_the_address():
    first = hash_client("203.0.113.9")
    assert first == hash_client("203.0.113.9") and "203" not in first and len(first) == 16
    assert hash_client("203.0.113.9", salt="other") != first


def test_timedelta_helpers_keep_day_boundaries_consistent():
    budget = DailyBudget(max_runs=1, now=FakeNow(day(hour=0)))
    assert budget.snapshot()["resets_in_s"] == int(timedelta(days=1).total_seconds())

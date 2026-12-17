from __future__ import annotations

import hashlib
import math
import secrets
import threading
import time
from collections import OrderedDict
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from analystagent.llm.base import LLMClient, LLMError, LLMResponse, LLMToolFormatError
from analystagent.ops.pricing import CostEstimate, PricingTable
from analystagent.store import day_start_iso, seconds_until_next_day

if TYPE_CHECKING:
    from collections.abc import Iterator

    from analystagent.ops.metrics import Metrics
    from analystagent.store import RunStore

CLOSED = "closed"
HALF_OPEN = "half_open"
OPEN = "open"

REQUEST_SCOPED_STATUSES = frozenset({400, 404, 413, 422})
PROCESS_SALT = secrets.token_hex(8)


class CircuitOpenError(LLMError):
    def __init__(self, name: str, retry_after_s: float) -> None:
        super().__init__(f"circuit '{name}' is open; retry in {math.ceil(retry_after_s)}s")
        self.name = name
        self.retry_after_s = retry_after_s


class CapacityError(RuntimeError):
    pass


def counts_against_breaker(exc: Exception) -> bool:
    if isinstance(exc, LLMToolFormatError):
        return False
    status = getattr(exc, "status", None)
    return status not in REQUEST_SCOPED_STATUSES


class CircuitBreaker:
    def __init__(
        self,
        name: str,
        failure_threshold: int = 5,
        reset_s: float = 30.0,
        clock: Callable[[], float] = time.monotonic,
        on_transition: Callable[[str, str], None] | None = None,
    ) -> None:
        if failure_threshold < 1:
            raise ValueError("failure_threshold must be at least 1")
        if reset_s <= 0:
            raise ValueError("reset_s must be positive")
        self.name = name
        self._threshold = failure_threshold
        self._reset_s = reset_s
        self._clock = clock
        self._on_transition = on_transition
        self._lock = threading.Lock()
        self._state = CLOSED
        self._failures = 0
        self._opened_at = 0.0
        self._probe_in_flight = False

    def _emit(self, events: list[str]) -> None:
        if self._on_transition is not None:
            for state in events:
                self._on_transition(self.name, state)

    def _move(self, state: str, events: list[str]) -> None:
        if state == self._state:
            return
        self._state = state
        events.append(state)
        self._probe_in_flight = False
        if state == OPEN:
            self._opened_at = self._clock()
        elif state == CLOSED:
            self._failures = 0

    def _refresh(self, events: list[str]) -> None:
        if self._state == OPEN and self._clock() - self._opened_at >= self._reset_s:
            self._move(HALF_OPEN, events)

    @property
    def state(self) -> str:
        events: list[str] = []
        with self._lock:
            self._refresh(events)
            current = self._state
        self._emit(events)
        return current

    def allow(self) -> bool:
        events: list[str] = []
        with self._lock:
            self._refresh(events)
            if self._state == CLOSED:
                allowed = True
            elif self._state == HALF_OPEN and not self._probe_in_flight:
                self._probe_in_flight = True
                allowed = True
            else:
                allowed = False
        self._emit(events)
        return allowed

    def record_success(self) -> None:
        events: list[str] = []
        with self._lock:
            if self._state == HALF_OPEN:
                self._move(CLOSED, events)
            elif self._state == CLOSED:
                self._failures = 0
        self._emit(events)

    def record_failure(self) -> None:
        events: list[str] = []
        with self._lock:
            if self._state == HALF_OPEN:
                self._move(OPEN, events)
            elif self._state == CLOSED:
                self._failures += 1
                if self._failures >= self._threshold:
                    self._move(OPEN, events)
        self._emit(events)

    def retry_after_s(self) -> float:
        events: list[str] = []
        with self._lock:
            self._refresh(events)
            if self._state == OPEN:
                remaining = self._reset_s - (self._clock() - self._opened_at)
            elif self._state == HALF_OPEN:
                remaining = 1.0
            else:
                remaining = 0.0
        self._emit(events)
        return max(0.0, remaining)

    def reset(self) -> None:
        events: list[str] = []
        with self._lock:
            self._move(CLOSED, events)
            self._failures = 0
        self._emit(events)

    def snapshot(self) -> dict[str, Any]:
        events: list[str] = []
        with self._lock:
            self._refresh(events)
            data = {"name": self.name, "state": self._state, "consecutive_failures": self._failures}
        self._emit(events)
        return data


class UsageMeter:
    def __init__(self, pricing: PricingTable) -> None:
        self._pricing = pricing
        self._lock = threading.Lock()
        self._prompt = 0
        self._completion = 0
        self._calls = 0
        self._cost = 0.0
        self._known = True
        self._fallback_used = False
        self._models: dict[str, int] = {}

    def add(
        self, model: str, prompt_tokens: int, completion_tokens: int, fallback: bool = False
    ) -> CostEstimate:
        estimate = self._pricing.cost(model, prompt_tokens, completion_tokens)
        with self._lock:
            self._prompt += prompt_tokens
            self._completion += completion_tokens
            self._calls += 1
            self._cost += estimate.cost_usd
            self._known = self._known and estimate.known
            self._fallback_used = self._fallback_used or fallback
            self._models[model] = self._models.get(model, 0) + 1
        return estimate

    @property
    def prompt_tokens(self) -> int:
        with self._lock:
            return self._prompt

    @property
    def completion_tokens(self) -> int:
        with self._lock:
            return self._completion

    @property
    def total_tokens(self) -> int:
        with self._lock:
            return self._prompt + self._completion

    @property
    def calls(self) -> int:
        with self._lock:
            return self._calls

    @property
    def cost_usd(self) -> float:
        with self._lock:
            return round(self._cost, 8)

    @property
    def cost_known(self) -> bool:
        with self._lock:
            return self._known

    @property
    def fallback_used(self) -> bool:
        with self._lock:
            return self._fallback_used

    @property
    def models(self) -> dict[str, int]:
        with self._lock:
            return dict(self._models)


class ResilientLLM:
    def __init__(
        self,
        primary: LLMClient,
        primary_model: str,
        breaker: CircuitBreaker,
        meter: UsageMeter,
        metrics: Metrics | None = None,
        fallback: LLMClient | None = None,
        fallback_model: str | None = None,
        fallback_breaker: CircuitBreaker | None = None,
        clock: Callable[[], float] = time.perf_counter,
    ) -> None:
        if fallback is not None and not fallback_model:
            raise ValueError("a fallback client needs a fallback model name")
        self._primary = primary
        self._primary_model = primary_model
        self._breaker = breaker
        self._meter = meter
        self._metrics = metrics
        self._fallback = fallback
        self._fallback_model = fallback_model or ""
        self._fallback_breaker = fallback_breaker or CircuitBreaker("fallback")
        self._clock = clock

    @property
    def meter(self) -> UsageMeter:
        return self._meter

    def chat(self, messages: list[dict[str, Any]], tools: list[dict[str, Any]]) -> LLMResponse:
        reason: LLMError
        if self._breaker.allow():
            try:
                return self._call(
                    self._primary, self._primary_model, self._breaker, messages, tools, False
                )
            except LLMToolFormatError:
                raise
            except LLMError as exc:
                if self._fallback is None or not counts_against_breaker(exc):
                    raise
                reason = exc
        else:
            reason = CircuitOpenError(self._breaker.name, self._breaker.retry_after_s())
            if self._fallback is None:
                self._observe(self._primary_model, "circuit_open", None)
                raise reason
        return self._call_fallback(messages, tools, reason)

    def _call_fallback(
        self, messages: list[dict[str, Any]], tools: list[dict[str, Any]], reason: LLMError
    ) -> LLMResponse:
        assert self._fallback is not None
        if not self._fallback_breaker.allow():
            self._observe(self._fallback_model, "circuit_open", None)
            raise CircuitOpenError(
                self._fallback_breaker.name, self._fallback_breaker.retry_after_s()
            ) from reason
        if self._metrics is not None:
            self._metrics.fallback_uses.inc()
        try:
            return self._call(
                self._fallback, self._fallback_model, self._fallback_breaker, messages, tools, True
            )
        except LLMError as exc:
            raise exc from reason

    def _call(
        self,
        client: LLMClient,
        model: str,
        breaker: CircuitBreaker,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        fallback: bool,
    ) -> LLMResponse:
        started = self._clock()
        try:
            response = client.chat(messages, tools)
        except Exception as exc:
            elapsed = self._clock() - started
            if counts_against_breaker(exc):
                breaker.record_failure()
                outcome = "error" if isinstance(exc, LLMError) else "crash"
            else:
                breaker.record_success()
                outcome = "format_error" if isinstance(exc, LLMToolFormatError) else "rejected"
            self._observe(model, outcome, elapsed)
            raise
        elapsed = self._clock() - started
        breaker.record_success()
        usage = response.usage
        estimate = self._meter.add(
            model, usage.prompt_tokens, usage.completion_tokens, fallback=fallback
        )
        self._observe(model, "ok", elapsed, usage.prompt_tokens, usage.completion_tokens)
        if self._metrics is not None and estimate.known:
            self._metrics.observe_cost(model, estimate.cost_usd, True)
        return response

    def _observe(
        self,
        model: str,
        outcome: str,
        seconds: float | None,
        prompt_tokens: int = 0,
        completion_tokens: int = 0,
    ) -> None:
        if self._metrics is not None:
            self._metrics.observe_llm_call(
                model, outcome, seconds, prompt_tokens, completion_tokens
            )


class ConcurrencyLimiter:
    def __init__(self, limit: int, wait_s: float = 0.0) -> None:
        if limit < 1:
            raise ValueError("limit must be at least 1")
        self._limit = limit
        self._wait_s = max(0.0, wait_s)
        self._semaphore = threading.BoundedSemaphore(limit)
        self._lock = threading.Lock()
        self._in_flight = 0

    @property
    def limit(self) -> int:
        return self._limit

    @property
    def in_flight(self) -> int:
        with self._lock:
            return self._in_flight

    def acquire(self) -> bool:
        if self._wait_s > 0:
            acquired = self._semaphore.acquire(timeout=self._wait_s)
        else:
            acquired = self._semaphore.acquire(blocking=False)
        if acquired:
            with self._lock:
                self._in_flight += 1
        return acquired

    def release(self) -> None:
        with self._lock:
            self._in_flight -= 1
        self._semaphore.release()

    @contextmanager
    def slot(self) -> Iterator[None]:
        if not self.acquire():
            raise CapacityError("no free capacity")
        try:
            yield
        finally:
            self.release()


@dataclass(frozen=True)
class RateDecision:
    allowed: bool
    retry_after_s: int = 0


class RateLimiter:
    def __init__(
        self,
        per_minute: int,
        burst: int = 0,
        clock: Callable[[], float] = time.monotonic,
        max_clients: int = 10_000,
    ) -> None:
        if per_minute < 0 or burst < 0:
            raise ValueError("rate and burst must not be negative")
        self.enabled = per_minute > 0
        self._capacity = float(burst or per_minute)
        self._refill_per_s = per_minute / 60.0
        self._clock = clock
        self._max_clients = max(1, max_clients)
        self._lock = threading.Lock()
        self._buckets: OrderedDict[str, tuple[float, float]] = OrderedDict()

    def __len__(self) -> int:
        with self._lock:
            return len(self._buckets)

    def check(self, key: str) -> RateDecision:
        if not self.enabled:
            return RateDecision(True)
        now = self._clock()
        with self._lock:
            tokens, last = self._buckets.get(key, (self._capacity, now))
            tokens = min(self._capacity, tokens + max(0.0, now - last) * self._refill_per_s)
            if tokens >= 1.0:
                self._buckets[key] = (tokens - 1.0, now)
                self._buckets.move_to_end(key)
                self._trim()
                return RateDecision(True)
            self._buckets[key] = (tokens, now)
            self._buckets.move_to_end(key)
            self._trim()
            wait = math.ceil((1.0 - tokens) / self._refill_per_s)
        return RateDecision(False, max(1, wait))

    def _trim(self) -> None:
        while len(self._buckets) > self._max_clients:
            self._buckets.popitem(last=False)


@dataclass(frozen=True)
class BudgetDecision:
    allowed: bool
    reason: str | None = None
    retry_after_s: int = 0


class DailyBudget:
    def __init__(
        self,
        max_runs: int = 0,
        max_tokens: int = 0,
        max_usd: float = 0.0,
        store: RunStore | None = None,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self.max_runs = max_runs
        self.max_tokens = max_tokens
        self.max_usd = max_usd
        self._store = store
        self._now = now
        self._lock = threading.Lock()
        self._day = ""
        self._runs = 0
        self._tokens = 0
        self._cost = 0.0
        with self._lock:
            self._roll()

    @property
    def enabled(self) -> bool:
        return bool(self.max_runs or self.max_tokens or self.max_usd)

    def _roll(self) -> None:
        current = self._now()
        key = current.astimezone(UTC).strftime("%Y-%m-%d")
        if key == self._day:
            return
        self._day = key
        self._runs = self._tokens = 0
        self._cost = 0.0
        if self._store is not None:
            used = self._store.usage_since(day_start_iso(current))
            self._runs = int(used["runs"])
            self._tokens = int(used["tokens"])
            self._cost = float(used["cost_usd"])

    def admit(self) -> BudgetDecision:
        with self._lock:
            self._roll()
            reason = None
            if self.max_runs and self._runs >= self.max_runs:
                reason = "daily_runs"
            elif self.max_tokens and self._tokens >= self.max_tokens:
                reason = "daily_tokens"
            elif self.max_usd and self._cost >= self.max_usd:
                reason = "daily_cost"
            if reason is not None:
                return BudgetDecision(False, reason, seconds_until_next_day(self._now()))
            self._runs += 1
            return BudgetDecision(True)

    def release(self) -> None:
        with self._lock:
            self._runs = max(0, self._runs - 1)

    def record(self, tokens: int, cost_usd: float) -> None:
        with self._lock:
            self._roll()
            self._tokens += max(0, int(tokens))
            self._cost += max(0.0, float(cost_usd))

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            self._roll()
            return {
                "day": self._day,
                "runs": self._runs,
                "tokens": self._tokens,
                "cost_usd": round(self._cost, 8),
                "max_runs": self.max_runs,
                "max_tokens": self.max_tokens,
                "max_usd": self.max_usd,
                "resets_in_s": seconds_until_next_day(self._now()),
            }


def client_address(peer: str | None, forwarded_for: str | None, trust_proxy: bool) -> str:
    address = peer or "unknown"
    if trust_proxy and forwarded_for:
        parts = [part.strip() for part in forwarded_for.split(",") if part.strip()]
        if parts:
            address = parts[-1]
    return address


def hash_client(address: str, salt: str = PROCESS_SALT) -> str:
    return hashlib.sha256(f"{salt}:{address}".encode()).hexdigest()[:16]

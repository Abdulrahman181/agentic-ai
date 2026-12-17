from __future__ import annotations

import math
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from analystagent.config import ConfigError
from analystagent.llm.base import LLMClient
from analystagent.ops.metrics import Metrics
from analystagent.ops.pricing import PricingTable
from analystagent.ops.resilience import (
    OPEN,
    CircuitBreaker,
    ConcurrencyLimiter,
    DailyBudget,
    RateLimiter,
    ResilientLLM,
    UsageMeter,
)
from analystagent.ops.settings import OpsSettings

if TYPE_CHECKING:
    from analystagent.store import RunStore

LLM_BREAKER = "llm"
FALLBACK_BREAKER = "llm_fallback"


class Rejected(Exception):
    def __init__(
        self,
        status: int,
        code: str,
        message: str,
        retry_after_s: int | None = None,
        reason: str | None = None,
    ) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.retry_after_s = retry_after_s
        self.reason = reason


class AdmissionTicket:
    def __init__(self, context: OpsContext) -> None:
        self._context = context
        self._open = True

    def finish(self, tokens: int, cost_usd: float) -> None:
        if not self._open:
            return
        self._open = False
        context = self._context
        context.daily.record(tokens, cost_usd)
        context._release_slot()
        context.refresh_daily_gauges()

    def abort(self) -> None:
        if not self._open:
            return
        self._open = False
        context = self._context
        context.daily.release()
        context._release_slot()
        context.refresh_daily_gauges()


@dataclass
class OpsContext:
    settings: OpsSettings
    pricing: PricingTable
    metrics: Metrics
    breaker: CircuitBreaker
    fallback_breaker: CircuitBreaker
    limiter: ConcurrencyLimiter
    rates: RateLimiter
    daily: DailyBudget

    @classmethod
    def build(
        cls,
        settings: OpsSettings | None = None,
        pricing: PricingTable | None = None,
        store: RunStore | None = None,
        metrics: Metrics | None = None,
        clock: Callable[[], float] = time.monotonic,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> OpsContext:
        settings = settings or OpsSettings()
        if pricing is None:
            pricing = (
                PricingTable.from_file(settings.pricing_file)
                if settings.pricing_file
                else PricingTable.empty()
            )
        if settings.daily_budget_usd and pricing.is_empty:
            raise ConfigError(
                "ANALYST_DAILY_BUDGET_USD needs a pricing file (ANALYST_PRICING_FILE); "
                "without prices every run costs 0 and the cap would never trigger."
            )
        metrics = metrics or Metrics()
        breaker = CircuitBreaker(
            LLM_BREAKER,
            settings.breaker_failures,
            settings.breaker_reset_s,
            clock,
            metrics.circuit_transition,
        )
        fallback_breaker = CircuitBreaker(
            FALLBACK_BREAKER,
            settings.breaker_failures,
            settings.breaker_reset_s,
            clock,
            metrics.circuit_transition,
        )
        metrics.observe_circuit(LLM_BREAKER, "closed")
        if settings.fallback_model:
            metrics.observe_circuit(FALLBACK_BREAKER, "closed")
        daily = DailyBudget(
            settings.daily_max_runs,
            settings.daily_max_tokens,
            settings.daily_budget_usd,
            store,
            now,
        )
        context = cls(
            settings=settings,
            pricing=pricing,
            metrics=metrics,
            breaker=breaker,
            fallback_breaker=fallback_breaker,
            limiter=ConcurrencyLimiter(settings.max_concurrency, settings.queue_wait_s),
            rates=RateLimiter(settings.rate_limit_per_min, settings.effective_rate_burst, clock),
            daily=daily,
        )
        context.refresh_daily_gauges()
        return context

    def refresh_daily_gauges(self) -> None:
        snap = self.daily.snapshot()
        self.metrics.set_daily(snap["runs"], snap["tokens"], snap["cost_usd"])

    def _release_slot(self) -> None:
        self.limiter.release()
        self.metrics.inflight.dec()

    def wrap_llm(
        self,
        primary: LLMClient,
        primary_model: str,
        fallback: LLMClient | None = None,
    ) -> ResilientLLM:
        return ResilientLLM(
            primary,
            primary_model,
            self.breaker,
            UsageMeter(self.pricing),
            self.metrics,
            fallback=fallback,
            fallback_model=self.settings.fallback_model if fallback else None,
            fallback_breaker=self.fallback_breaker,
        )

    def _reject(self, reason: str, error: Rejected) -> Rejected:
        self.metrics.reject(reason)
        return error

    def admit(self, client_key: str, has_fallback: bool = False) -> AdmissionTicket:
        decision = self.rates.check(client_key)
        if not decision.allowed:
            raise self._reject(
                "rate_limit",
                Rejected(
                    429,
                    "rate_limited",
                    "Too many requests. Slow down and retry shortly.",
                    decision.retry_after_s,
                ),
            )
        primary_down = self.breaker.state == OPEN
        fallback_up = has_fallback and self.fallback_breaker.state != OPEN
        if primary_down and not fallback_up:
            wait = max(1, math.ceil(self.breaker.retry_after_s()))
            raise self._reject(
                "llm_unavailable",
                Rejected(
                    503,
                    "llm_unavailable",
                    "The language model provider is failing right now; retry shortly.",
                    wait,
                ),
            )
        if not self.limiter.acquire():
            raise self._reject(
                "capacity",
                Rejected(
                    503,
                    "at_capacity",
                    "The service is at capacity; retry shortly.",
                    max(1, math.ceil(self.settings.queue_wait_s)),
                ),
            )
        self.metrics.inflight.inc()
        verdict = self.daily.admit()
        if not verdict.allowed:
            self._release_slot()
            raise self._reject(
                verdict.reason or "daily_limit",
                Rejected(
                    429,
                    "daily_limit_reached",
                    "The daily usage limit was reached; it resets at 00:00 UTC.",
                    verdict.retry_after_s,
                    verdict.reason,
                ),
            )
        self.refresh_daily_gauges()
        return AdmissionTicket(self)

    def status(self) -> dict[str, Any]:
        snap = self.daily.snapshot()
        return {
            "env": self.settings.env,
            "daily": snap,
            "limits": {
                "rate_limit_per_min": self.settings.rate_limit_per_min,
                "max_concurrency": self.settings.max_concurrency,
                "max_question_chars": self.settings.max_question_chars,
                "run_max_tokens": self.settings.run_max_tokens,
            },
            "circuits": {
                LLM_BREAKER: self.breaker.snapshot(),
                FALLBACK_BREAKER: self.fallback_breaker.snapshot(),
            },
            "pricing_models": list(self.pricing.models),
        }

from __future__ import annotations

import pytest
from prometheus_client.parser import text_string_to_metric_families

from analystagent import __version__
from analystagent.ops.metrics import CIRCUIT_STATE_VALUES, Metrics


def scrape(metrics: Metrics) -> dict[str, float]:
    payload, _ = metrics.render()
    samples: dict[str, float] = {}
    for family in text_string_to_metric_families(payload.decode()):
        for sample in family.samples:
            labels = ",".join(f"{k}={v}" for k, v in sorted(sample.labels.items()))
            samples[f"{sample.name}{{{labels}}}"] = sample.value
    return samples


def test_render_uses_the_prometheus_content_type():
    payload, content_type = Metrics().render()
    assert content_type.startswith("text/plain") and b"analyst_build_info" in payload


def test_build_info_carries_the_version():
    samples = scrape(Metrics())
    assert samples[f"analyst_build_info{{version={__version__}}}"] == 1


def test_each_instance_has_its_own_registry():
    first, second = Metrics(), Metrics()
    first.reject("rate_limit")
    assert scrape(first)["analyst_rejected_requests_total{reason=rate_limit}"] == 1
    assert "analyst_rejected_requests_total{reason=rate_limit}" not in scrape(second)


def test_http_observation_records_count_and_latency():
    metrics = Metrics()
    metrics.observe_http("POST", "/v1/ask", 200, 0.3)
    metrics.observe_http("POST", "/v1/ask", 429, -5)
    samples = scrape(metrics)
    assert samples["analyst_http_requests_total{method=POST,route=/v1/ask,status=200}"] == 1
    assert samples["analyst_http_requests_total{method=POST,route=/v1/ask,status=429}"] == 1
    assert samples["analyst_http_request_duration_seconds_count{route=/v1/ask}"] == 2
    assert samples["analyst_http_request_duration_seconds_sum{route=/v1/ask}"] == pytest.approx(0.3)


def test_llm_calls_track_tokens_by_kind_and_outcome():
    metrics = Metrics()
    metrics.observe_llm_call("m", "ok", 0.5, 120, 30)
    metrics.observe_llm_call("m", "error", None)
    samples = scrape(metrics)
    assert samples["analyst_llm_tokens_total{kind=prompt,model=m}"] == 120
    assert samples["analyst_llm_tokens_total{kind=completion,model=m}"] == 30
    assert samples["analyst_llm_calls_total{model=m,outcome=ok}"] == 1
    assert samples["analyst_llm_calls_total{model=m,outcome=error}"] == 1
    assert samples["analyst_llm_call_duration_seconds_count{model=m}"] == 1


def test_cost_is_counted_only_for_priced_models():
    metrics = Metrics()
    metrics.observe_cost("m", 0.25, True)
    metrics.observe_cost("m", 0.5, True)
    metrics.observe_cost("unpriced", 0.0, False)
    samples = scrape(metrics)
    assert samples["analyst_llm_cost_usd_total{model=m}"] == pytest.approx(0.75)
    assert samples["analyst_unpriced_runs_total{}"] == 1
    assert "analyst_llm_cost_usd_total{model=unpriced}" not in samples


def test_run_observation_updates_all_run_level_series():
    metrics = Metrics()
    metrics.observe_run("agent", "answered", "finished", "high", 1.5, 3, 2, 1, 4)
    metrics.observe_run("agent", "failed", "max_steps", "low", 9.0, 10, 0, 0, 0)
    samples = scrape(metrics)
    assert samples["analyst_runs_total{mode=agent,status=answered,stop_reason=finished}"] == 1
    assert samples["analyst_answer_confidence_total{confidence=low}"] == 1
    assert samples["analyst_run_duration_seconds_count{}"] == 2
    assert samples["analyst_run_steps_sum{}"] == 13
    assert samples["analyst_guard_blocks_total{}"] == 2
    assert samples["analyst_grounding_rejections_total{}"] == 1
    assert samples["analyst_query_errors_total{}"] == 4


def test_circuit_state_and_transitions_are_exported():
    metrics = Metrics()
    metrics.observe_circuit("llm", "closed")
    metrics.circuit_transition("llm", "open")
    samples = scrape(metrics)
    assert samples["analyst_circuit_state{name=llm}"] == CIRCUIT_STATE_VALUES["open"]
    assert samples["analyst_circuit_transitions_total{name=llm,to=open}"] == 1
    metrics.circuit_transition("llm", "half_open")
    assert scrape(metrics)["analyst_circuit_state{name=llm}"] == CIRCUIT_STATE_VALUES["half_open"]


def test_unknown_circuit_state_is_rejected():
    with pytest.raises(KeyError):
        Metrics().observe_circuit("llm", "broken")


def test_daily_gauges_and_inflight():
    metrics = Metrics()
    metrics.set_daily(4, 900, 0.12)
    metrics.inflight.inc()
    metrics.inflight.inc()
    metrics.inflight.dec()
    metrics.fallback_uses.inc()
    samples = scrape(metrics)
    assert samples["analyst_daily_runs{}"] == 4
    assert samples["analyst_daily_tokens{}"] == 900
    assert samples["analyst_daily_cost_usd{}"] == pytest.approx(0.12)
    assert samples["analyst_inflight_runs{}"] == 1
    assert samples["analyst_llm_fallback_total{}"] == 1

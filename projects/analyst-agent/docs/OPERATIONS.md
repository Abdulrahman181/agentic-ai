# Operations guide

How AnalystAgent v0.3 is configured, protected, observed and run. Every statement about behaviour
is covered by a test named in the last column of the tables, or by a command you can run.

Scope: one service process (one uvicorn worker) with one SQLite trace store. That is a deliberate
limit, see [Scaling limits](#scaling-limits).

## Environments

`ANALYST_ENV` selects a profile. Anything not set explicitly follows the profile.

| | `dev` (default) | `demo` | `production` |
|---|---|---|---|
| Intended for | local work, tests | a public showcase with a spending ceiling | an internal or customer-facing service |
| `/v1/ask` | open, or key-protected if a key is set | open, rate limited, capped | requires `X-API-Key` |
| Admin routes (`/v1/runs/{id}`, `/v1/usage`) | open, or key-protected | `403` until a key is set, then a key is required | require a key |
| Refuses to start unless | nothing | a daily cap and a rate limit are set | `ANALYST_API_KEY` or `ANALYST_API_KEYS` is set |
| Default log format | text | json | json |
| `/docs`, `/openapi.json` | served | served | **not served** |
| Demo UI at `/` | on | on | **off** unless `ANALYST_UI_ENABLED=1` |
| Demo defaults | none | concurrency 4, 6 requests/min (burst 3), questions up to 300 characters, 20,000 tokens per run | none |

A non-`dev` instance also refuses to start without a configured model, and a configured fallback
model that cannot be built stops a production start (it only warns in `dev`).

Tests: `test_ops_settings.py`, `test_cli_ops.py::test_invalid_operations_configuration_stops_startup`,
`test_api_ops.py::test_demo_mode_*`, `test_api_ops.py::test_production_requires_a_key_hides_docs_and_the_ui`.

## Configuration reference

All values come from environment variables (or `.env`). `0` means "off" for limits.

| Variable | Default | Meaning |
|---|---|---|
| `ANALYST_ENV` | `dev` | Profile, see above |
| `PORT` | `8000` | Listen port (`--port` wins). Many hosts set it for you |
| `ANALYST_DB` | `data/chinook.sqlite` | Database the agent queries |
| `ANALYST_API_KEY` | none | One key for the `X-API-Key` header, named `default` in logs and usage. At least 8 characters outside `dev` |
| `ANALYST_API_KEYS` | none | Named keys, `name=key` separated by commas, spaces or newlines. See [Authentication](#authentication-and-key-rotation) |
| `LLM_PROVIDER`, `LLM_MODEL`, `GEMINI_API_KEY`, `LLM_THINKING`, `LLM_MAX_TOKENS` | none | Model settings, see `docs/GEMINI.md` |
| `ANALYST_MAX_CONCURRENCY` | 64 (demo 4) | Runs executing at once |
| `ANALYST_QUEUE_WAIT_S` | 2 | How long a request waits for a free slot before `503 at_capacity` |
| `ANALYST_RATE_LIMIT_PER_MIN` | 0 (demo 6) | Per-client token bucket refill rate |
| `ANALYST_RATE_LIMIT_BURST` | 0 (demo 3) | Bucket size. Defaults to the per-minute rate |
| `ANALYST_MAX_QUESTION_CHARS` | 1000 (demo 300) | Longer questions get `422 question_too_long` before any work |
| `ANALYST_MAX_BODY_BYTES` | 16384 | Larger request bodies get `413` |
| `ANALYST_RUN_MAX_TOKENS` | 0 (demo 20000) | Per-run token ceiling, lower of this and the agent budget |
| `ANALYST_DAILY_MAX_RUNS` | 0 | Runs per UTC day |
| `ANALYST_DAILY_MAX_TOKENS` | 0 | Tokens per UTC day |
| `ANALYST_DAILY_BUDGET_USD` | 0 | Spend per UTC day. **Needs a pricing file** |
| `ANALYST_PRICING_FILE` | none | YAML price table, see [Cost tracking](#cost-tracking) |
| `ANALYST_BREAKER_FAILURES` | 5 | Consecutive provider failures that open the circuit |
| `ANALYST_BREAKER_RESET_S` | 30 | Cool-down before one probe call is allowed |
| `LLM_FALLBACK_PROVIDER`, `LLM_FALLBACK_MODEL` | none | Second model used when the primary fails. The provider needs its own key |
| `ANALYST_TRUST_PROXY` | 0 | Trust `X-Forwarded-For` (right-most entry only). See [Client identity](#client-identity) |
| `ANALYST_CORS_ORIGINS` | none | Comma-separated allowed origins. `*` is refused when a key is set |
| `ANALYST_METRICS_ENABLED` | 1 | Serve `/metrics` |
| `ANALYST_METRICS_TOKEN` | none | Bearer token for `/metrics` (at least 8 characters) |
| `ANALYST_UI_ENABLED` | 1 (production 0) | Serve the demo page |
| `ANALYST_LOG_FORMAT` | text (demo and production json) | `text` or `json` |
| `ANALYST_LOG_LEVEL` | `INFO` | Standard level names |
| `ANALYST_RETENTION_DAYS` | 0 | Delete runs older than this, at startup and then every 6 hours |
| `ANALYST_STORE_TEXT` | 1 | `0` stores no question, answer, SQL, tool arguments or result previews. See [Data](#data) |

Invalid values stop the start with exit code 2 and one readable message, never a traceback.

## Request lifecycle

```
request -> middleware (request id, body limits, security headers, metrics, access log)
        -> auth -> validation -> admission (rate limit -> circuit -> concurrency -> daily budget)
        -> agent run (LLM calls go through breaker, fallback, usage meter)
        -> cost + usage recorded, daily counters updated, response
```

Admission happens before any model call, so a refused request costs nothing.

### Response policy

A run that ends badly (`failed`, `ungrounded`) is still a successful HTTP exchange: `200` with the
status in the body. Protection decisions made before the run use HTTP errors:

| Status | `code` | When | `Retry-After` |
|---|---|---|---|
| 400 | `bad_request` | Malformed body or `Content-Length` | no |
| 401 | `unauthorized` | Missing or wrong key | no |
| 403 | `forbidden` | Admin route on a demo instance without a key | no |
| 411 | `length_required` | Chunked upload without a length | no |
| 413 | `payload_too_large` | Body over `ANALYST_MAX_BODY_BYTES` | no |
| 422 | `invalid_request` / `question_too_long` | Invalid payload, over-long question | no |
| 429 | `rate_limited` | Per-client bucket empty | yes |
| 429 | `daily_limit_reached` | Daily cap hit, `reason` is `daily_runs`, `daily_tokens` or `daily_cost` | until 00:00 UTC |
| 503 | `llm_unavailable` | Circuit open and no usable fallback | yes |
| 503 | `at_capacity` | No free slot within `ANALYST_QUEUE_WAIT_S` | yes |
| 503 | `unavailable` | Model not configured | no |
| 500 | `internal_error` | Unexpected error. Body is generic, details go to the log | no |

Every error body is `{"detail", "code", "request_id"}`, with `reason` on the daily cap.

Tests: `test_api_ops.py` (one test per row), `test_service_e2e.py` (the same paths over real
sockets).

### Request ids

Each response carries `X-Request-ID`. A client-supplied id is kept if it is 8 to 64 characters of
letters, digits, `.`, `_` or `-`, otherwise a new one is generated. The id appears in the response body,
every log line of that request, and the stored run (`request_id` column).

### Authentication and key rotation

Every key has a name: the legacy `ANALYST_API_KEY` is called `default`, the others come from
`ANALYST_API_KEYS=web=<key>,reports=<key>`. Names are 1 to 32 characters (letters, digits, `_`, `.`,
`-`). The name, never the value, is stored with each run (`key_name`), written to the `run finished`
log line as `key`, and summarised per key in `/v1/usage` (`by_key`). Calls without a key show as
`unattributed`. Keys are compared in constant time against every configured key, as bytes, so a
header with non-ASCII characters is a plain `401`.

Rotate without downtime:

1. Add the new key next to the old one (`ANALYST_API_KEYS=web=OLD,web-2=NEW`) and redeploy.
2. Move the client to the new key.
3. Check `by_key` in `/v1/usage`: the old name should stop receiving runs.
4. Remove the old key and redeploy.

Two keys with the same value, a repeated or malformed name, and the reserved name `default` stop
the start with a message that names the problem but not the key. Rate limits apply **per key**
when a key is presented, and per client address otherwise.

Tests: `test_auth_keys.py::test_each_named_key_is_accepted`,
`test_runs_are_attributed_to_the_key_name_never_the_key_value`,
`test_usage_reports_spend_per_key`, `test_rate_limits_apply_per_key_not_per_address`,
`test_a_non_ascii_api_key_header_is_a_401_not_a_server_error`,
`test_parse_rejects_malformed_entries_without_echoing_keys`.

### Client identity

Rate limits are keyed by client (or by key name, see above). The key is a salted SHA-256 prefix of the peer address, so
addresses are never stored or logged. `X-Forwarded-For` is ignored unless `ANALYST_TRUST_PROXY=1`,
and then only the right-most entry is used (the hop your own proxy appended). Behind a platform
whose proxy chain is longer, or one that does not append the client address, all visitors share one
bucket. That fails safe (the budget caps still hold) but makes a busy demo feel throttled. Verify
after deploying: call `/v1/ask` from two networks and compare `client_hash` in
`GET /v1/runs/{id}`.

## Cost tracking

AnalystAgent ships **no prices**. Provider prices change and a wrong built-in number is worse than
none. You supply a YAML file:

```yaml
models:
  your-model-id:
    input_per_million: 0.50
    output_per_million: 1.50
default:
  input_per_million: 1.00
  output_per_million: 2.00
```

(`deploy/pricing.example.yaml` is a template. The numbers above are placeholders.)

- Each run records `prompt_tokens`, `completion_tokens`, `cost_usd`, `cost_known`, the model, the
  request id and whether the fallback served it.
- A model with no price (and no `default`) gets cost `0` and `cost_known = false`. Those runs are
  counted in `analyst_unpriced_runs_total` and in `runs_with_unknown_cost`, so a missing price is
  visible instead of looking like a free run.
- The file is strict: unknown keys, negative or non-numeric values and wrong shapes stop the start.
- `ANALYST_DAILY_BUDGET_USD` needs a pricing file, otherwise the cap could never trigger and the
  start is refused.

Reports:

```powershell
python -m analystagent usage --days 7          # table
python -m analystagent usage --days 7 --json
curl -H "X-API-Key: $KEY" "http://localhost:8000/v1/usage?days=7"
```

They show totals, per day, per model, per API key, per status, per confidence band, latency (p50, p95, max,
nearest-rank) and the remaining daily budget. Cost for a run with several LLM calls is the sum of
each call at the price of the model that served it.

Tests: `test_ops_pricing.py`, `test_api_ops.py::test_cost_*`, `test_store_ops.py::test_usage_*`,
`test_service_e2e.py::test_concurrent_load_is_served_correctly_and_accounted_exactly`.

## Daily budget

Caps count UTC days (Google's daily quotas reset at midnight Pacific time, see `docs/GEMINI.md`). The counters live in memory, which is what makes admission exact under
concurrency, and are re-seeded from the store at startup, so a restart does not reset a day's usage
(`test_service_e2e.py::test_daily_usage_survives_a_restart`).

- Run and token caps are checked at admission. A run's tokens are known only when it ends, so a
  burst can overshoot the token or USD cap by at most `concurrency x per-run token ceiling`. Set
  `ANALYST_RUN_MAX_TOKENS` to bound it.
- The run cap is exact: 24 concurrent requests against `ANALYST_DAILY_MAX_RUNS=5` produce exactly 5
  runs (`test_the_daily_cap_is_exact_under_real_concurrency`).
- The counters assume **one process**. Two workers would each enforce the cap separately.
- A deleted or replaced store file resets the day. Ephemeral disks reset it on every restart.

## Resilience

**Circuit breaker.** Provider-side failures (network errors, timeouts, 5xx, 429, 401/403) count
towards the breaker. Request-scoped failures (HTTP 400, 404, 413, 422) and malformed tool calls do
not, because retrying a different model call would not help and they would otherwise let one bad
prompt take the service down. After `ANALYST_BREAKER_FAILURES` consecutive failures the circuit
opens: new requests get `503 llm_unavailable` immediately, without touching the provider. After
`ANALYST_BREAKER_RESET_S` one probe call is allowed (half-open). Success closes the circuit, failure
re-opens it with a fresh cool-down. States are exported as `analyst_circuit_state`
(0 closed, 1 half-open, 2 open).

**Fallback model.** With `LLM_FALLBACK_MODEL` set, a failed primary call is retried once on the
fallback, which has its own breaker. While the primary circuit is open the fallback serves the call
directly. The response says `fallback_used: true` and cost is computed at the fallback's price.

**Readiness vs. liveness.** `/healthz` answers whether the process is alive. `/readyz` answers
whether it can do work: database opens, store is writable, a model is configured. A provider outage
does **not** make `/readyz` fail: restarting or rescheduling your service does not fix someone
else's outage. The circuit state is reported inside `/readyz` and in `/v1/demo/status`
(`llm_available`).

**Load shedding.** At most `ANALYST_MAX_CONCURRENCY` runs execute at once. An excess request waits
up to `ANALYST_QUEUE_WAIT_S`, then gets `503 at_capacity` with `Retry-After`. The service never
queues without bound.

Tests: `test_ops_resilience.py`, `test_ops_context.py`,
`test_service_e2e.py::test_a_provider_outage_opens_the_circuit_fails_fast_and_recovers` (stub
provider switched to 100% errors over a real socket, breaker opens, requests fail in under a second
without reaching the provider, recovery after the cool-down),
`test_the_service_sheds_load_instead_of_queueing_forever`.

## Endpoints

| Endpoint | Auth | Purpose |
|---|---|---|
| `POST /v1/ask` | per environment | Ask a question. Optional `include_trace: true` returns the steps |
| `GET /v1/runs/{id}` | admin | Stored run and steps |
| `GET /v1/usage?days=1..90` | admin | Usage and cost report plus today's budget |
| `GET /v1/demo/status` | none | Remaining daily runs, pause state, model, circuit availability. Used by the page |
| `GET /healthz` | none | Liveness, version, environment, whether auth is required |
| `GET /readyz` | none | Readiness with per-check detail |
| `GET /metrics` | optional bearer token | Prometheus exposition |
| `GET /` | none | Demo page (or a small JSON document when the UI is off) |

`/v1/demo/status` is hidden (`404`) outside `demo` when the UI is disabled.

The `/v1/ask` response adds to v0.1: `request_id`, `model`, `cost_usd`, `cost_known`,
`fallback_used`, and `trace` (null unless requested).

## Metrics

Served at `/metrics` by a per-process registry. Labels are bounded: the route label is the route
template (`/v1/runs/{run_id}`), and unknown paths collapse into `unmatched`, so scanners cannot
create unbounded series.

| Metric | Type | Labels | Meaning |
|---|---|---|---|
| `analyst_http_requests_total` | counter | method, route, status | HTTP traffic |
| `analyst_http_request_duration_seconds` | histogram | route | Request latency |
| `analyst_runs_total` | counter | mode, status, stop_reason | Finished agent runs |
| `analyst_answer_confidence_total` | counter | confidence | Runs per confidence band |
| `analyst_run_duration_seconds` | histogram | | Wall time per run |
| `analyst_run_steps` | histogram | | Steps per run |
| `analyst_llm_calls_total` | counter | model, outcome | `ok`, `error`, `crash`, `format_error`, `rejected` |
| `analyst_llm_call_duration_seconds` | histogram | model | Provider latency |
| `analyst_llm_tokens_total` | counter | model, kind | `prompt` and `completion` tokens |
| `analyst_llm_cost_usd_total` | counter | model | Priced spend only |
| `analyst_unpriced_runs_total` | counter | | Runs with no configured price |
| `analyst_llm_fallback_total` | counter | | LLM calls served by the fallback |
| `analyst_guard_blocks_total` | counter | | Statements the SQL guard blocked |
| `analyst_grounding_rejections_total` | counter | | Answers rejected by the verifier |
| `analyst_query_errors_total` | counter | | SQL execution errors |
| `analyst_rejected_requests_total` | counter | reason | Admission refusals (`rate_limit`, `llm_unavailable`, `capacity`, `daily_runs`, `daily_tokens`, `daily_cost`) |
| `analyst_inflight_runs` | gauge | | Runs executing now |
| `analyst_circuit_state` | gauge | name | 0 closed, 1 half-open, 2 open |
| `analyst_circuit_transitions_total` | counter | name, to | Breaker transitions |
| `analyst_daily_runs`, `analyst_daily_tokens`, `analyst_daily_cost_usd` | gauge | | Today's counters |
| `analyst_build_info` | gauge | version | Always 1 |

`deploy/alerts.yml` holds eleven alert rules over these series. `tests/test_deploy_files.py`
checks that every rule references metrics that exist and, when `promql-parser` is installed, that
the expressions parse. The thresholds are starting points, not tuned values.

## Logs

One line per event. In `json` format each line is an object with `ts` (UTC), `level`, `logger`,
`msg`, `request_id`, plus event fields. uvicorn's own messages go through the same formatter, so a
log shipper never sees a mixed stream.

- **Redaction.** Bearer tokens, `gsk_`, `sk-` and `AIza` keys, `key=`/`token=`/`secret=`/`password=`
  assignments and every configured secret (`ANALYST_API_KEY`, every value in `ANALYST_API_KEYS`,
  `ANALYST_METRICS_TOKEN`, provider keys) are replaced with `[REDACTED]` in messages, extra fields and exception text.
- **No question text.** A finished run logs `question_chars`, never the question. Questions may
  contain personal data and live only in the trace store.
- **No raw addresses.** The client appears as the hashed key.
- One access line per request, one `run finished` line per run (status, stop reason, steps,
  tokens, cost, model, latency, fallback flag).

Tests: `test_ops_logs.py`, `test_api_ops.py::test_logs_record_the_run_but_never_the_question_or_the_key`.

## Data

The trace store keeps the question, the answer, the cited SQL and every step of every run. That is
personal data if users type personal data. Two controls:

- **Retention.** `ANALYST_RETENTION_DAYS=N` deletes runs older than `N` days at startup and then every
  6 hours while the service runs (a background thread, stopped cleanly on shutdown, a failed pass is
  logged and retried on the next one). `python -m analystagent prune --older-than-days N` does the
  same from a scheduler. Deleted rows free pages for reuse, the file does not shrink until you run
  `VACUUM` offline.
- **No text.** `ANALYST_STORE_TEXT=0` keeps the numbers (status, tokens, cost, timings, key name,
  tool names, success flags) and replaces the question with `[not stored] chars=N`, the answer and the
  cited SQL with `[not stored]`, and drops tool arguments and result previews. The caller still gets
  the full answer in the response, and `include_trace` returns steps without arguments or previews.
  It applies to `serve`, `ask` and `eval` alike. The agent still sends the question and results to
  the model provider, this setting only controls what this service keeps.

Tests: `test_privacy_retention.py::test_disabling_text_storage_keeps_no_question_answer_sql_or_results`,
`test_the_service_stores_no_text_but_still_answers_the_caller`,
`test_the_service_prunes_old_runs_on_startup_and_stops_the_pruner_on_shutdown`,
`test_the_pruner_survives_a_failing_store_and_counts_the_failure`.

The store schema is version 3 (adds the key name). Older databases upgrade in place
(`test_a_version_two_database_is_upgraded_in_place`). The store uses WAL, a 5 second
busy timeout, and `PRAGMA user_version` migrations: a v0.1 database is upgraded in place on first
open, an unknown newer version is refused (`test_store_ops.py`).

Back up the store file with SQLite's online backup (`sqlite3 runs/analystagent.db ".backup out.db"`),
not by copying a live WAL database.

## Demo page

A single static page (HTML, one script, one stylesheet, no build step, no external requests) served
with a strict Content-Security-Policy: `default-src 'none'`, scripts, styles and fetches only from
the same origin, no framing. All dynamic text is inserted with `textContent`; the tests fail if the
script ever uses `innerHTML`, `eval` or a remote URL. English and Arabic with right-to-left layout.
It polls `/v1/demo/status` to show the remaining daily runs and pauses the form when the cap is hit.

## Runbook

| Symptom | Check | Action |
|---|---|---|
| `503 llm_unavailable` | `analyst_circuit_state`, `/readyz` -> `llm_circuit`, provider status page | Fix the key or wait for the provider. The circuit probes by itself after the cool-down. Configure `LLM_FALLBACK_MODEL` for resilience |
| `429 daily_limit_reached` | `GET /v1/usage`, `/v1/demo/status` | Working as designed. Raise the cap only after looking at the spend. Resets 00:00 UTC |
| Many `429 rate_limited` from "everyone" | `client_hash` values in recent runs | Proxy headers: set `ANALYST_TRUST_PROXY` only if the platform appends the real client address as the last entry |
| `503 at_capacity` | `analyst_inflight_runs`, provider latency | Provider is slow. Raise `ANALYST_MAX_CONCURRENCY` only if the provider and host allow it |
| `/readyz` 503 | The `checks` object in the body | `store` false: disk full or file not writable. `llm_configured` false: missing model or key. `database` false: wrong `ANALYST_DB` |
| Cost shows 0 | `runs_with_unknown_cost` in `/v1/usage` | The served model has no entry in the pricing file |
| Suspected key leak | Search logs for the key | Rotate the API key (see [rotation](#authentication-and-key-rotation)) and the provider key. Logs redact, but provider consoles may still show the key |
| `503 llm_unavailable` after repeated `429` from Google | Log lines from the Gemini client, `docs/GEMINI.md` | Daily quota exhausted. Wait for the Pacific-time reset, raise the quota, or configure a fallback |
| Failed start after upgrade | Read the one-line message | Config errors name the variable. A store from a newer build is refused, restore the matching version |

## Scaling limits

Honest list of what this design does not do:

- **One process.** The rate limiter, daily counters and circuit breaker live in process memory.
  Running several workers or replicas multiplies every limit. Scaling out needs a shared store
  (for example Redis) behind those three components.
- **SQLite trace store.** One writer. Fine for a demo and low traffic, not for high write rates.
- **Authentication is API keys only.** Named keys give per-client attribution, limits and
  rotation, but there is no per-user identity, no scopes (every key can use the admin routes) and no
  expiry. Changing the key list needs a redeploy.
- **No TLS.** Terminate it at the platform or a proxy.
- **Load numbers are service overhead only.** `loadtest` against the bundled stub model measures
  the cost of the service itself (validation, guard, SQL, verification, store), not a real model.
  A real model adds seconds per run and changes the picture completely.
- **Alerts are untuned.** Nothing here was observed under real production traffic.

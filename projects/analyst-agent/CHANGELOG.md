# Changelog

## 0.3.0

Provider and hardening release. The agent core, SQL guard, verifier, benchmark and every v0.1 and
v0.2 endpoint and command are unchanged. All 402 v0.1 tests pass without modification.

### Added

- **Google AI Studio (Gemini API) provider.** A native `generateContent` client (`llm/gemini.py`)
  instead of the OpenAI-compatible endpoint: thought signatures are kept and echoed back, tool
  results are grouped and named as Gemini requires, thinking tokens count as completion tokens,
  `LLM_THINKING` maps to a thinking level or budget, per-minute 429s wait for the delay Google
  returns, an exhausted daily quota fails fast, blocked and malformed responses are classified so the
  loop and the circuit breaker react correctly. See `docs/GEMINI.md`.
- **`preflight` command.** Live check of the configured provider on your own key: model lookup, plain
  reply, token usage, tool-call round trip, rejected-key classification and up to four real agent
  runs. Writes a JSON report without secrets and exits 1 on any failure.
- **Named API keys.** `ANALYST_API_KEYS=name=key,...` beside the existing `ANALYST_API_KEY`. The key
  name is stored with each run, logged, summarised per key in `/v1/usage` (`by_key`) and used as the
  rate-limit identity. Keys can be rotated without downtime.
- **`ANALYST_STORE_TEXT=0`.** Stores no question, answer, SQL, tool arguments or result previews, and
  keeps status, tokens, cost, timings and key names.
- **Periodic retention.** `ANALYST_RETENTION_DAYS` now prunes every 6 hours while the service runs,
  not only at startup.
- Log redaction of Google API keys (`AIza...`).
- Test double of Google's documented request rules (`ops/stub_gemini.py`), served by `stub-llm`.
- 588 new tests (990 in total), including PromQL validation through the development dependency `promql-parser`.

### Changed

- Gemini is the default provider when no `LLM_PROVIDER` is set and a Gemini key is present. An
  explicit `LLM_PROVIDER` always wins. Groq, Ollama and OpenAI-compatible endpoints remain available.
- Trace store schema is version 3 (adds `runs.key_name`). Databases from v0.1 and v0.2 upgrade in
  place. v0.2 refuses a version 3 database, so back up before upgrading.
- Production accepts `ANALYST_API_KEYS` in place of `ANALYST_API_KEY`.
- `.env.example`, `render.yaml`, the pricing template and the documentation describe Google AI Studio.

### Fixed

- A non-ASCII `X-API-Key` header (or metrics bearer token) made the key comparison raise and the
  request end in `500`. It is now a plain `401`.

### Not verified

- The Google API itself was never called: no key and no network route to Google were available. The
  client is checked against the official SDK's wire format and a strict test double. Run `preflight`.
- `docker build`: Docker Hub is blocked from the build environment, so the image has never been
  built. Compose files and the CI workflow validate against their schemas.
- Accuracy of any model, Windows, Render, Prometheus rules under load.

## 0.2.0

Operations release. The agent core, SQL guard, verifier, benchmark and every v0.1 endpoint and
command are unchanged. All 402 v0.1 tests still pass without modification.

### Added

- **Service protection.** Per-client rate limit, concurrency limit with bounded wait, per-run token
  ceiling, daily run, token and USD caps, request body and question size limits, request ids,
  security headers, optional CORS allow-list. Refusals use `429` and `503` with `Retry-After`.
- **Resilience.** Circuit breaker (closed, half-open with a single probe, open) around the model
  client, optional fallback model with its own breaker, request-scoped provider errors excluded from
  the breaker.
- **Cost tracking.** User-supplied pricing file, per-run cost stored with the run, unknown prices
  reported as unknown, `GET /v1/usage`, `usage` command, USD daily cap.
- **Observability.** Structured JSON logs with secret redaction and no question text, Prometheus
  `/metrics` (23 metric families), `/readyz`, eleven alert rules in `deploy/alerts.yml`.
- **Environments.** `ANALYST_ENV` with `dev`, `demo` and `production` profiles and fail-fast
  validation. Demo refuses to start without a daily cap and a rate limit. Production requires a key
  and hides docs and the UI.
- **Demo page.** Static bilingual (English and Arabic, right-to-left) page with a strict
  Content-Security-Policy and no external requests, plus `GET /v1/demo/status`.
- **CLI.** `usage`, `prune`, `smoke`, `loadtest`, `stub-llm`. `serve` reads `PORT` and the new
  settings.
- **Packaging and deployment files.** `Dockerfile`, `docker-compose.yml`, stand-in model override,
  Prometheus config, Render blueprint, pricing template, expanded `.env.example`, CI jobs for the
  service smoke test and the image. These have not been built or run, see `docs/DEPLOYMENT.md`.
- **Documentation.** `docs/OPERATIONS.md`, `docs/DEPLOYMENT.md`, updated architecture, threat model
  and plan.
- **Tests.** 380 new tests (782 in total): unit tests for every new module, API tests for each
  protection path, a migration test from a real v0.1 database, deployment-file checks, a check that
  every test named in the docs exists, and a real-socket suite that runs the service against a
  stand-in model (load, exact daily cap under concurrency, throttling, load shedding, outage and
  recovery).

### Changed

- The trace store gained columns (`cost_usd`, `cost_known`, `request_id`, `client_hash`,
  `fallback_used`) and an index. It upgrades itself from v0.1 on first open, uses WAL and a busy
  timeout, and refuses a database written by a newer version.
- `GET /healthz` has additional keys (`version`, `env`). Existing keys are unchanged.
- `POST /v1/ask` responses have additional fields. Existing fields are unchanged.
- Validation errors (422) now use the standard `{detail, code, request_id}` body. `detail` is a list
  of `{loc, msg, type}` and never echoes the submitted input.
- uvicorn's own log lines go through the configured formatter, so a JSON log stream stays JSON.

### Fixed

- Found by the real-socket tests: validation errors previously bypassed the standard error shape.

### Not done

- No real-model evaluation and no live deployment. Both need an API key and a hosting account.
- The container image, Render blueprint and CI workflow were never built or run.
- Multi-process operation. Limits and counters are per process.

## 0.1.0

First release: SQL guard, read-only engine, tool-using agent loop, answer verifier, glossary,
50-question bilingual benchmark, evaluation harness with self-check, FastAPI service, CLI, trace
store. 402 tests.

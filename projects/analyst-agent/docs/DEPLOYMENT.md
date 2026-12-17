# Deployment guide

Ways to run AnalystAgent v0.3 and what was and was not verified for each.

## What was verified, and where

| Path | Verified | Not verified |
|---|---|---|
| `pip install` from the built wheel into a clean venv, `serve` + `stub-llm` + `smoke` + `loadtest` | **Yes**, on Linux with Python 3.13, against the Gemini test double. Smoke 8/8, `preflight` 9/9, 80 of 80 load requests answered | Real model, Windows |
| In-process and real-socket test suites | **Yes**, `python -m pytest` | |
| `docker compose config` on both compose files, merged with the stub override | **Yes**, they parse and merge. Both also validate against the published Compose schema | |
| GitHub Actions workflow | **Yes** against the published workflow schema, and YAML lint. Never run | Running it |
| `docker build` and running the image | **No.** A Docker daemon could be started, but the build environment blocks Docker Hub, so the base image `python:3.12-slim` could not be pulled. The Dockerfile follows the same install path as the verified wheel, but it has never been built | Everything about the image |
| Calls to the Google API | **No.** Verified against the SDK's wire format and a test double only, see `docs/GEMINI.md` | The real API, real models |
| `render.yaml` | Parsed and checked against the documented Blueprint fields by a test | Never applied to a Render account |
| Prometheus config and alert rules | YAML parsed, PromQL expressions parsed, every metric name checked against the live registry | Never loaded into a Prometheus server, thresholds untuned |
| A public URL | **No.** Nothing is deployed | |

Do not describe this project as "deployed" until you have deployed it, run the checklist below
against the live URL, and kept the output.

## Option 1: local, no model key needed

Runs the whole service against a stand-in model. The stub answers the benchmark questions with their
golden SQL, so it exercises everything except real model behaviour. It is **not** a model: it only
knows the 50 benchmark questions and declines everything else.

```powershell
python -m pip install -e ".[dev]"
copy deploy\pricing.example.yaml deploy\pricing.yaml

python -m analystagent stub-llm --port 9100
```

In a second terminal:

```powershell
$env:LLM_PROVIDER = "ollama"
$env:LLM_MODEL = "stub-model"
$env:LLM_BASE_URL = "http://127.0.0.1:9100/v1"
$env:ANALYST_ENV = "demo"
$env:ANALYST_DAILY_MAX_RUNS = "200"
$env:ANALYST_RATE_LIMIT_PER_MIN = "6000"
$env:ANALYST_RATE_LIMIT_BURST = "1000"
$env:ANALYST_PRICING_FILE = "deploy/pricing.yaml"
python -m analystagent serve
```

The two rate-limit lines raise the demo default (6 requests a minute per client) so the load test
below is not throttled. Leave them out to see the limiter work.

Open <http://localhost:8000>. In a third terminal:

```powershell
python -m analystagent smoke --url http://localhost:8000
python -m analystagent loadtest --url http://localhost:8000 --requests 100 --concurrency 8
python -m analystagent usage --days 1
```

On Linux or macOS use `export VAR=value` instead of `$env:VAR = "value"`.

`stub-llm` also accepts `--latency-ms` and `--error-rate`, and can be changed while running with
`POST /__stub/config {"error_rate": 1.0}`. That is how the outage behaviour is exercised: switch
the error rate to 1 and watch the circuit open, then back to 0 and watch it recover.

## Option 2: local, real model (Google AI Studio)

Put `LLM_PROVIDER=gemini`, `LLM_MODEL` and `GEMINI_API_KEY` in `.env` (see `.env.example` and
`docs/GEMINI.md`), then check the integration before you start the service:

```powershell
python -m analystagent preflight
python -m analystagent serve
```

Set up `ANALYST_PRICING_FILE` with the real prices for that model before enabling a USD cap.

## Option 3: Docker Compose

Untested image, see the table above. Expect to fix small things on first build and send them back.

```powershell
copy .env.example .env
docker compose up --build
```

`.env` is read by the `analyst` service. The store lives in the named volume `analyst-runs`
(mounted at `/app/runs`). Docker initialises a new named volume with the ownership of the image
directory, so the non-root user (`uid 10001`) can write to it. A bind mount would need
`chown 10001` on the host.

Without a key, run against the stub model:

```powershell
docker compose -f docker-compose.yml -f docker-compose.stub.yml up --build
```

With Prometheus (port 9090, alert rules loaded from `deploy/alerts.yml`):

```powershell
docker compose --profile monitoring up --build
```

If `ANALYST_METRICS_TOKEN` is set, put the same value in `deploy/metrics_token`, mount it into the
Prometheus service and enable the commented `authorization` block in `deploy/prometheus.yml`.

Pricing: copy `deploy/pricing.example.yaml` to `deploy/pricing.yaml`, edit it, and set
`ANALYST_PRICING_FILE=/app/deploy/pricing.yaml` in `.env` (the `deploy` folder is mounted read-only).

## Option 4: Render

`render.yaml` is a Blueprint for one Docker web service in demo mode.

1. Push the project to a GitHub repository.
2. In Render: New, Blueprint, select the repository.
3. Provide the secret values it asks for: `GEMINI_API_KEY` and `LLM_MODEL`. `ANALYST_API_KEY` is
   generated for you. Read it in the dashboard, you need it for the admin routes. For several
   clients, add `ANALYST_API_KEYS` as described in `docs/OPERATIONS.md`.
4. After the first deploy, run the checklist below.

Things to know before choosing the plan:

- A free instance has an ephemeral filesystem: run history and the daily counters **reset on every
  restart or redeploy**, which also resets the daily cap. Free instances may also spin down when idle
  and take a while to wake. Check Render's current terms. A persistent disk needs a paid plan, see the
  commented `disk` block in `render.yaml`.
- `ANALYST_TRUST_PROXY` is `false` in the file. With it off, the platform's proxy address is the
  client, so all visitors share one rate-limit bucket (6 a minute in demo mode). Fine for a portfolio
  demo with few visitors. Turn it on only after checking, as described in `OPERATIONS.md`.
- Any other host that runs a Docker image (Fly.io, Railway, a VPS) works the same way: run the
  image with the environment variables from `.env.example`, set `PORT` if the host does not, mount a
  persistent volume at `/app/runs`.

## Going live checklist

Run these against the real URL and keep the output; it is your evidence.

```powershell
python -m analystagent smoke --url https://YOUR-URL
python -m analystagent loadtest --url https://YOUR-URL --requests 8 --concurrency 1 --out reports\live-load.json
```

In demo mode the rate limiter (burst of 3, then 6 a minute per client) answers most of those eight
requests with `429 rate_limited`. That is the expected result and is itself evidence the limiter
works. Every answered request also spends real tokens, so do not load-test a public demo harder
than this.

- [ ] `python -m analystagent preflight` passes with the production key and model, and you kept the
  report from `reports/`. Run it before the first deploy, not after.
- [ ] `smoke` passes. It checks health, readiness, a grounded answer, request id propagation, that
  a destructive request is never answered with a write, input validation, the body size limit and
  metrics.
- [ ] `GET /v1/demo/status` shows the cap you set and `llm_available: true`.
- [ ] `GET /v1/usage` (with the key) shows cost for the runs you made. If `cost_known` is false,
  the pricing file does not list the model.
- [ ] Hit `/v1/ask` from two different networks, then compare `client_hash` in two runs. If they are
  equal behind a proxy, decide about `ANALYST_TRUST_PROXY`.
- [ ] Exceed the daily cap on purpose with a small cap and confirm `429 daily_limit_reached`, then
  restore the cap.
- [ ] Confirm `/docs` is not served in production mode and `/metrics` is protected or disabled if
  the URL is public.
- [ ] Set `ANALYST_DAILY_MAX_RUNS` below your Gemini daily quota (Google resets at midnight
  Pacific time, this service counts UTC days) and confirm the quota for your tier on Google's rate
  limit page.
- [ ] Decide about question text: `ANALYST_STORE_TEXT=0` if the store must not hold it, and
  `ANALYST_RETENTION_DAYS` otherwise.
- [ ] Create one named key per client in `ANALYST_API_KEYS`, and test a rotation once on a staging
  copy.
- [ ] Set provider-side spending limits too. The daily cap protects against this service's own
  traffic, not against a leaked provider key.
- [ ] Only then write "live demo" with the URL on a CV or LinkedIn. Write "uptime" only after you
  have measured it for a stated period.

## Upgrading

**From v0.2.** Nothing to migrate by hand. The trace store moves to schema 3 on first open (one new
column, old rows keep `NULL`). Existing `ANALYST_API_KEY` deployments keep working unchanged, the key
simply appears as `default` in usage reports. The default provider is now Gemini only when no
`LLM_PROVIDER` is set and a Gemini key is present, so an existing Groq or Ollama configuration that
sets `LLM_PROVIDER` is unaffected. Take a backup of the store file first, a schema 3 database is
refused by v0.2.

**From v0.1.** The trace store upgrades itself on first open (columns are added, old rows keep NULL
for the new fields). The v0.1 endpoints, CLI commands and response fields are unchanged.
`GET /healthz` has extra keys (`version`, `env`).

# Project plan

## Goal

Build an analyst agent that answers Arabic and English questions about a SQLite database, cannot
modify the data, cannot return a number it did not retrieve, and comes with a harness that turns any
model into a comparable score in both languages.

## Requirements

Functional

- Accept a question in Arabic or English and answer it from a SQLite database through a fixed tool
  set (schema inspection, read-only SQL, final answer).
- Validate every query before it runs and refuse anything that is not a read-only `SELECT`.
- Recover from SQL errors and from answers that fail verification.
- Return the SQL, a grounding verdict and a confidence signal with every answer.
- Persist every run and step. Expose the agent through a CLI and an HTTP API.
- Evaluate execution accuracy, valid-SQL rate, correct refusals and grounded-answer rate per
  language, and compare agent mode with a single-shot baseline.

Non-functional

- No agent framework. Plain HTTP to any OpenAI-compatible endpoint.
- Runs on a CPU-only laptop with 8 GB of RAM. No GPU and no Docker required (Docker is optional
  from v0.2).
- Works from VS Code on Windows and on Linux.
- Every claim in the documentation is backed by a test or a command that can be re-run.

## Architecture

See `ARCHITECTURE.md`. A loop calls a model through an LLM client, executes tool calls through a
registry, runs SQL through a guard and a read-only engine, and verifies the final answer against the
retrieved rows. An evaluation harness drives the same code over a benchmark.

## Technology choices

| Choice | Why | Trade-off |
|---|---|---|
| httpx against `/chat/completions` | One client for Groq, Ollama and OpenAI, testable with a mock transport and a stub server. | No streaming and no provider-specific structured-output modes. |
| sqlglot for the guard | A real SQL parser gives an AST to inspect instead of fragile string matching. | It is not SQLite's own parser, so the engine layers back it up. |
| sqlite3 with `mode=ro`, authorizer and progress handler | Enforces read-only access and time limits inside the engine itself. | SQLite specific. |
| pydantic for tool arguments | Validation errors become readable feedback and tool specs come from the same models. | Schemas avoid `Optional` because some providers reject `anyOf`. |
| FastAPI | Typed request and response models and generated docs. | A static API key only, see limitations. |
| prometheus-client | The standard metrics format, one registry per app instance. | Counters live in process memory. |
| In-process limits (rate, daily budget, breaker) | No extra infrastructure, exact under one process. | Single worker only, see `OPERATIONS.md`. |
| User-supplied price table | A wrong built-in price is worse than none. | Cost is only as good as the file. |
| YAML glossary | Domain knowledge a non-programmer can edit. | Hand-maintained, no automatic discovery. |
| SQLite for traces | Zero setup and one file. | Single writer, guarded by a lock. |

## Folder structure

```
src/analystagent/
  config.py            settings and budgets
  text.py              digit and Arabic normalisation, language detection
  database.py          database handle with schema
  db/                  schema introspection, SQL guard, read-only connection
  semantic/            glossary loader and the bundled glossary
  grounding.py         answer verifier
  llm/                 client protocol, OpenAI-compatible client, scripted client for tests
  agent/               prompts, tools, decision loop
  store.py             SQLite traces, migrations, usage reports, pruning
  api.py               FastAPI application and middleware
  ops/                 settings, pricing, logs, metrics, resilience, admission, smoke and load tools,
                       stand-in model server
  web/                 static demo page
  eval/                dataset, scoring, harness, metrics, report, baselines, self-check
  cli.py               command line interface
data/                  Chinook database and its license
benchmarks/            questions.json with golden SQL
deploy/                Prometheus config, alert rules, pricing template
tests/                 unit, integration and end-to-end tests
docs/                  this folder
Dockerfile, docker-compose*.yml, render.yaml, .github/workflows/ci.yml
```

## Data design

`runs(id, created_at, finished_at, question, language, mode, provider, model, status, stop_reason,
answer, cited_sql, grounded, confidence, steps, prompt_tokens, completion_tokens, security_blocks,
query_errors, grounding_rejections, wall_s, meta_json)`

`steps(id, run_id, idx, kind, tool, args_json, result_preview, ok, security_block, latency_s,
prompt_tokens, completion_tokens)` with an index on `(run_id, idx)`.

Schema version 2 (v0.2) adds to `runs`: `cost_usd`, `cost_known`, `request_id`, `client_hash`,
`fallback_used`, and an index on `created_at`. Migration is automatic and idempotent.

## API design

| Endpoint | Purpose |
|---|---|
| `POST /v1/ask` | Answer a question. Body: `question` (1 to 1000 characters), optional `language`, `mode` |
| `GET /v1/runs/{id}` | Stored run and steps |
| `GET /healthz` | Liveness, table count, whether an LLM and an API key are configured |
| `GET /readyz`, `GET /metrics`, `GET /v1/usage`, `GET /v1/demo/status`, `GET /` | v0.2, see `OPERATIONS.md` |

Errors: 401 bad key, 403 admin route disabled, 404 unknown run, 411/413 body problems, 422 invalid
body, 429 rate limit or daily cap, 503 no model, open circuit or at capacity, 500 with a generic
message. All error bodies carry `code` and `request_id`.

## Roadmap and milestones

| Milestone | Content | State |
|---|---|---|
| M1 | Database layer: schema, guard, read-only engine | done |
| M2 | Agent: tools, loop, glossary, verifier | done |
| M3 | Service: store, API, CLI | done |
| M4 | Evaluation: benchmark, scoring, harness, baselines, self-check | done |
| M5 | Live evaluation with a real model | **open, needs an API key** |
| M6 | Windows run and CI run | **open** |
| v0.2-A | Operations core: settings, pricing, logs, metrics, store migration | done |
| v0.2-B | Resilience: breaker, fallback, limits, daily budget | done |
| v0.2-C | Service integration, CLI tools, demo page | done |
| v0.2-D | Test suite, including real-socket outage and load tests | done |
| v0.2-E | Deployment files, wheel run against the stand-in model | done, image and CI never run |
| v0.2-F | Real deployment and live smoke run | **open, needs a hosting account and an API key** |

Complexity was highest in the guard (parser behaviour and bypass attempts) and the verifier (number
formats in two languages). Main risks: parser differences between sqlglot and SQLite, models that
call tools unreliably, and benchmark contamination.

## Testing strategy

- Unit tests per module, with adversarial cases for the guard, engine and verifier.
- Loop tests with a scripted model for every stop reason and recovery path.
- API tests with the FastAPI test client, including authentication and concurrency.
- An end-to-end test that runs the CLI evaluation against a stub OpenAI-compatible server over real
  sockets.
- A harness self-check that must pass before any model result is trusted.

## Deployment plan

Local: `pip install -e .`, `python -m analystagent serve`. Container: `Dockerfile` and
`docker-compose.yml` (plus a Prometheus profile and a stand-in model override), and a Render
blueprint. These files were written without a Docker daemon, so the image has never been built.
`DEPLOYMENT.md` lists what was verified and gives the checklist to run against a live URL. Behind a
gateway for any wider exposure.

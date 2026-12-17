# AnalystAgent v0.3.0 — Local audit and verification report

## Scope

This archive was rebuilt from the two ZIP files supplied in the conversation: `analyst-agent.zip` and `analyst-agent-modified.zip`.

A file-by-file comparison showed that the earlier modified ZIP differed from the baseline only in `docker-compose.stub.yml` plus `LOCAL-CHANGES.md`. In particular, earlier progress messages about changes to grounding, API body limits, LLM configuration validation, and localhost-only port binding were **not present in that ZIP**. Those claims should not be treated as completed work.

## Changes actually applied in this reviewed archive

1. `docker-compose.stub.yml`: retained the dedicated health check for the stub service at `/__stub/config` on port 9100. The endpoint exists in `src/analystagent/ops/stub_llm.py`.
2. `src/analystagent/grounding.py`: added row-label-aware numeric checking. When a result row label is present next to a numeric claim, the number is checked against numeric cells from that same row, helping catch swapped values such as assigning Canada's value to USA. Regression tests were added.
3. `src/analystagent/api.py`: requests using body methods and lacking `Content-Length` are now rejected with HTTP 411. The old middleware allowed a body without either `Content-Length` or `Transfer-Encoding: chunked` to bypass its declared-size check. This is a strict API choice; clients must send a valid `Content-Length`.
4. `docker-compose.yml`: published AnalystAgent and Prometheus ports now bind to `127.0.0.1` by default instead of all network interfaces. The existing `ANALYST_HOST_PORT` and `PROMETHEUS_HOST_PORT` variables still control the host-side port numbers.

## Checks performed here

- Python `compileall` over `src/` and `tests/`: PASS.
- YAML parsing of both Compose files and Prometheus config/rules: PASS.
- Manual isolated checks of numeric grounding, including swapped row labels, correct row labels, rounding, and injected numeric text: PASS.
- ZIP inspection: `.env` and `.venv` are not included.
- The stub health-check path was confirmed against the source handler.

## Checks not completed — do not claim these passed

- Full pytest suite: BLOCKED because `sqlglot` is not installed in this environment and network access prevented installing it. Pytest fails during `tests/conftest.py` import, before test collection.
- Docker Compose validation, image build, and live container tests: NOT RUN because Docker is not available here.
- Prometheus `promtool` validation: NOT RUN because `promtool` is not available here.
- Real Gemini API / preflight / accuracy: NOT RUN. The conversation shows the Gemini quota was exhausted, and this environment cannot make the real provider call.
- Windows execution: NOT RUN.

## Important accuracy limitation

The grounding system checks numerical provenance, and the added heuristic improves row/value pairing. It does not prove every natural-language statement is semantically correct. A model could still describe the wrong concept using a number that exists in the result, or state a quantity in words. A reliable accuracy claim requires the complete test suite, benchmark evaluation against the real Gemini model, and human review of representative Arabic and English answers.

## Recommended verification on the user's WSL machine

From the project root, with the project virtual environment active:

```bash
python -m pip install -e "[dev]"
python -m compileall -q src tests
python -m pytest
docker compose -f docker-compose.yml config --quiet
docker compose -f docker-compose.yml -f docker-compose.stub.yml config --quiet
docker compose -f docker-compose.yml -f docker-compose.stub.yml --profile monitoring up -d --build
docker compose -f docker-compose.yml -f docker-compose.stub.yml --profile monitoring ps
```

Then run the project's documented `selfcheck`, `eval`, and `preflight` commands. Report Gemini preflight as successful only if it actually reaches Google AI Studio with a working key and available quota.

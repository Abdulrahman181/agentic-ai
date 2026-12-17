# Local changes

This archive is a reviewed derivative of the supplied `analyst-agent-modified.zip`.

## Applied changes

- `docker-compose.stub.yml`: dedicated health check for the stub LLM at `http://127.0.0.1:9100/__stub/config`.
- `src/analystagent/grounding.py`: row-label-aware checking for numeric values, with regression tests for swapped labels and correctly paired values.
- `src/analystagent/api.py`: reject body-method requests without `Content-Length` (HTTP 411) so they cannot bypass the declared request-size limit.
- `docker-compose.yml`: bind published AnalystAgent and Prometheus ports to `127.0.0.1` by default.

See `AUDIT-REPORT.md` for scope, verification evidence, limitations, and checks that remain to be run on the user's WSL machine.

## Excluded local state

- `.env` (may contain API credentials)
- `.venv/`
- Docker containers, images, and volumes
- local runtime databases and run history not present in the supplied ZIP

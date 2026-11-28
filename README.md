# Agentic-AI

Agentic AI systems, tool-using agents, and autonomous workflows.

## Projects

- [Agentic Data Analyst](projects/agentic-data-analyst/README.md) — deterministic, safety-first data-analysis agent.
- [RepairAgent](projects/repair-agent/README.md) — a sandboxed code-repair agent with hidden-test verification, policy enforcement, run tracing, and reproducible evaluation.

## Run RepairAgent

From the repository root, the following command bootstraps the project, installs its dependencies, runs the harness self-check, and starts the full model evaluation:

```bash
chmod +x run.sh
cp projects/repair-agent/.env.example projects/repair-agent/.env
# Edit projects/repair-agent/.env and add the model API key.
./run.sh
```

For a single benchmark task:

```bash
./run.sh run paginate-off-by-one
```

For a fast smoke test:

```bash
REPEATS=1 ./run.sh
```

The root runner delegates to the self-contained project runner. Project code, dependencies, tests, and reports stay under `projects/repair-agent`; the existing projects in this repository are not overwritten.

## Engineering standard

Each project keeps its own README, dependencies, tests, notebooks, and engineering review. CI validates syntax and data files for the portfolio and runs the project-specific quality gates for each self-contained project.

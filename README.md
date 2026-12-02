# Agentic-AI

Agentic AI systems, tool-using agents, and autonomous workflows.

## Projects

- [Agentic Data Analyst](projects/agentic-data-analyst/README.md) — deterministic tool-using agent foundation for safe data-analysis workflows.
- [AnalystAgent](projects/analyst-agent/README.md) — Arabic/English text-to-SQL agent with layered read-only protection, grounded answers, traces, and evaluation.
- [RepairAgent](projects/repair-agent/README.md) — code-repair agent with policy-enforced tools, sandboxed execution, hidden-test verification, and reproducible evaluation.

Each project is self-contained under `projects/` with its own README, dependencies, tests, documentation, and license. Run commands from the individual project directory.

## Engineering standard

Projects must keep model behavior inspectable, tool permissions explicit, side effects reviewable, and evaluation reproducible. No live-model performance number is claimed unless it was produced by a documented real run.

from __future__ import annotations

import re
from pathlib import Path

import pytest
import yaml
from prometheus_client.parser import text_string_to_metric_families

from analystagent.ops.metrics import Metrics
from analystagent.ops.pricing import PricingTable

ROOT = Path(__file__).resolve().parents[1]
KNOWN_REJECTION_REASONS = {
    "rate_limit",
    "llm_unavailable",
    "capacity",
    "daily_runs",
    "daily_tokens",
    "daily_cost",
    "unauthorized",
    "admin_disabled",
    "body_size",
    "question_too_long",
}


def load(name: str):
    return yaml.safe_load((ROOT / name).read_text(encoding="utf-8"))


def text(name: str) -> str:
    return (ROOT / name).read_text(encoding="utf-8")


def alert_rules() -> list[dict]:
    return [rule for group in load("deploy/alerts.yml")["groups"] for rule in group["rules"]]


def metric_names() -> set[str]:
    payload, _ = Metrics().render()
    names: set[str] = set()
    for family in text_string_to_metric_families(payload.decode()):
        for suffix in ("", "_total", "_bucket", "_count", "_sum"):
            names.add(family.name + suffix)
    return names


def test_dockerfile_runs_as_a_non_root_user_and_checks_health():
    dockerfile = text("Dockerfile")
    assert re.search(r"^USER app$", dockerfile, flags=re.M)
    assert "uid 10001" in dockerfile or "--uid 10001" in dockerfile
    assert "HEALTHCHECK" in dockerfile and "/healthz" in dockerfile
    assert 'CMD ["analystagent", "serve", "--host", "0.0.0.0"]' in dockerfile
    assert "EXPOSE 8000" in dockerfile and "PORT=8000" in dockerfile
    assert "COPY data ./data" in dockerfile and "COPY benchmarks ./benchmarks" in dockerfile
    assert 'VOLUME ["/app/runs"]' in dockerfile


def test_dockerfile_contains_no_secrets_and_never_copies_env_files():
    dockerfile = text("Dockerfile")
    assert not re.search(r"(KEY|TOKEN|SECRET|PASSWORD)\s*=", dockerfile)
    assert not re.search(r"COPY\s+.*\.env\b", dockerfile)
    assert not re.search(r"gsk_|sk-[A-Za-z0-9]", dockerfile)


def test_dockerignore_keeps_secrets_and_state_out_of_the_image():
    lines = set(text(".dockerignore").split())
    assert {".env", ".git", "runs", "reports", ".venv"} <= lines


def test_every_path_the_dockerfile_copies_exists():
    for name in ("pyproject.toml", "README.md", "LICENSE", "src", "data", "benchmarks"):
        assert (ROOT / name).exists(), name
    assert (ROOT / "data" / "chinook.sqlite").is_file()


def test_compose_publishes_the_port_and_persists_the_store():
    analyst = load("docker-compose.yml")["services"]["analyst"]
    assert "8000" in analyst["ports"][0] and analyst["environment"]["PORT"] == "8000"
    assert any(str(volume).endswith(":/app/runs") for volume in analyst["volumes"])
    assert "ALL" in analyst["cap_drop"]
    assert "no-new-privileges:true" in analyst["security_opt"]
    assert "analyst-runs" in load("docker-compose.yml")["volumes"]


def test_compose_has_no_hard_coded_secrets():
    for name in ("docker-compose.yml", "docker-compose.stub.yml"):
        content = text(name)
        assert not re.search(r"gsk_|sk-[A-Za-z0-9]|API_KEY\s*:\s*\S", content), name


def test_the_stub_override_points_the_service_at_the_stub():
    override = load("docker-compose.stub.yml")["services"]
    stub, analyst = override["stub-llm"], override["analyst"]
    port = stub["command"][stub["command"].index("--port") + 1]
    assert analyst["environment"]["LLM_BASE_URL"] == f"http://stub-llm:{port}/v1"
    assert analyst["environment"]["LLM_PROVIDER"] == "ollama"
    assert "stub-llm" in analyst["depends_on"]
    assert stub["command"][:2] == ["analystagent", "stub-llm"]


def test_prometheus_scrapes_the_service_and_loads_the_alert_rules():
    config = load("deploy/prometheus.yml")
    compose = load("docker-compose.yml")["services"]["prometheus"]
    assert config["scrape_configs"][0]["static_configs"][0]["targets"] == ["analyst:8000"]
    assert config["scrape_configs"][0]["metrics_path"] == "/metrics"
    assert config["rule_files"] == ["/etc/prometheus/alerts.yml"]
    mounts = {str(v).split(":")[1] for v in compose["volumes"] if str(v).startswith("./")}
    assert {"/etc/prometheus/prometheus.yml", "/etc/prometheus/alerts.yml"} <= mounts
    assert compose["profiles"] == ["monitoring"]


def test_alert_rules_are_complete_and_only_use_metrics_that_exist():
    rules = alert_rules()
    assert len(rules) >= 8
    known = metric_names()
    seen = set()
    for rule in rules:
        assert rule["alert"] not in seen
        seen.add(rule["alert"])
        assert rule["labels"]["severity"] in {"info", "warning", "critical"}
        assert rule["annotations"]["summary"] and rule["annotations"]["description"]
        used = set(re.findall(r"\banalyst_[a-z_]+", rule["expr"]))
        if rule["alert"] == "AnalystDown":
            job = load("deploy/prometheus.yml")["scrape_configs"][0]["job_name"]
            assert rule["expr"] == f'up{{job="{job}"}} == 0'
            continue
        assert used and used <= known, (rule["alert"], used - known)


def test_alert_rules_only_reference_real_rejection_reasons_and_outcomes():
    for rule in alert_rules():
        for group in re.findall(r'reason=~?"([^"]+)"', rule["expr"]):
            assert set(group.split("|")) <= KNOWN_REJECTION_REASONS, rule["alert"]
    llm = next(r for r in alert_rules() if r["alert"] == "AnalystLLMErrorRatio")
    assert 'outcome=~"error|crash"' in llm["expr"]
    breaker = next(r for r in alert_rules() if r["alert"] == "AnalystLLMCircuitOpen")
    assert 'name="llm"' in breaker["expr"] and "== 2" in breaker["expr"]


def test_alert_expressions_are_valid_promql():
    parser = pytest.importorskip("promql_parser")
    for rule in alert_rules():
        parser.parse(rule["expr"])


def test_render_blueprint_keeps_secrets_out_of_the_file():
    service = load("render.yaml")["services"][0]
    assert service["runtime"] == "docker" and service["healthCheckPath"].startswith("/")
    assert service["autoDeployTrigger"] == "off"
    assert (ROOT / service["dockerfilePath"]).is_file()
    env = {item["key"]: item for item in service["envVars"]}
    assert env["ANALYST_ENV"]["value"] == "demo"
    for key in ("GEMINI_API_KEY", "LLM_MODEL"):
        assert env[key].get("sync") is False and "value" not in env[key]
    assert (
        env["ANALYST_API_KEY"].get("generateValue") is True
        and "value" not in env["ANALYST_API_KEY"]
    )
    assert any(key.startswith("ANALYST_DAILY_") for key in env)
    assert env["ANALYST_TRUST_PROXY"]["value"] == "false"


def test_the_render_demo_configuration_is_valid_for_the_service(monkeypatch):
    from analystagent.ops.settings import OpsSettings

    env = {
        item["key"]: item["value"]
        for item in load("render.yaml")["services"][0]["envVars"]
        if "value" in item
    }
    env["ANALYST_API_KEY"] = "generated-by-render-0001"
    settings = OpsSettings.from_env(env)
    assert settings.is_demo and settings.has_daily_cap and settings.rate_limit_per_min > 0


def test_env_example_documents_every_variable_the_code_reads():
    documented = text(".env.example")
    source = "\n".join(path.read_text(encoding="utf-8") for path in (ROOT / "src").rglob("*.py"))
    used = set(re.findall(r'"((?:ANALYST|LLM|GROQ|OPENAI|GEMINI|GOOGLE)_[A-Z_]+)"', source))
    used.add("PORT")
    missing = sorted(name for name in used if not re.search(rf"^#?\s*{name}=", documented, re.M))
    assert not missing, missing


def test_env_example_defaults_are_safe_to_copy():
    active = [line for line in text(".env.example").splitlines() if re.match(r"^[A-Z_]+=", line)]
    names = {line.split("=", 1)[0] for line in active}
    assert names == {"LLM_PROVIDER", "LLM_MODEL", "GEMINI_API_KEY"}
    assert "replace-with-your-key" in text(".env.example")


def test_the_pricing_example_loads_and_contains_no_real_model_prices():
    table = PricingTable.from_file(ROOT / "deploy" / "pricing.example.yaml")
    assert table.models == ("stub-model",)


def test_ci_runs_lint_tests_selfcheck_and_a_service_smoke_test():
    workflow = load(".github/workflows/ci.yml")
    steps = "\n".join(
        str(step.get("run", ""))
        for job in workflow["jobs"].values()
        for step in job.get("steps", [])
    )
    for command in ("ruff check", "pytest", "selfcheck", "analystagent smoke", "docker build"):
        assert command in steps, command

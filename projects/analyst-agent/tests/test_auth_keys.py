from __future__ import annotations

import pytest
from conftest import final, run_sql
from fastapi.testclient import TestClient

from analystagent.api import create_app
from analystagent.config import ConfigError
from analystagent.llm.scripted import ScriptedClient
from analystagent.ops.auth import ANONYMOUS, ApiKeys, parse_api_keys, secrets_equal
from analystagent.ops.context import OpsContext
from analystagent.ops.pricing import ModelPrice, PricingTable
from analystagent.ops.settings import OpsSettings
from analystagent.store import RunStore

COUNT = "SELECT COUNT(*) FROM Customer"
SCRIPT = [run_sql(COUNT), final("There are 59 customers.", COUNT)]
QUESTION = {"question": "How many customers are there?"}
WEB = "web-key-0123456789"
REPORTS = "reports-key-0123456789"
NAMED = f"web={WEB},reports={REPORTS}"
PRICES = PricingTable({"m": ModelPrice(1.0, 2.0)})


def build(chinook, **settings):
    base = {"api_keys": parse_api_keys(NAMED)}
    base.update(settings)
    store = RunStore()
    ops = OpsContext.build(OpsSettings(**base), pricing=PRICES, store=store)
    app = create_app(
        chinook,
        lambda: ScriptedClient(list(SCRIPT * 40)),
        store,
        ops=ops,
        run_meta={"model": "m"},
    )
    return TestClient(app), store


def ask(client, key=None):
    headers = {"X-API-Key": key} if key else {}
    return client.post("/v1/ask", json=QUESTION, headers=headers)


def test_parse_accepts_commas_spaces_and_newlines():
    parsed = parse_api_keys("a=key-one-1234, b=key-two-1234\nc=key-three-123")
    assert [name for name, _ in parsed] == ["a", "b", "c"]


def test_parse_splits_on_the_first_equals_sign_only():
    assert parse_api_keys("a=abc=def==")[0] == ("a", "abc=def==")


@pytest.mark.parametrize("raw", [None, "", "   \n "])
def test_parse_of_nothing_is_empty(raw):
    assert parse_api_keys(raw) == ()


@pytest.mark.parametrize(
    "raw, fragment",
    [
        ("justakey123456", "name=key"),
        ("name=", "name=key"),
        ("=somekey123456", "the name must be"),
        ("bad name=x1234567", "name=key"),
        ("-lead=key123456789", "the name must be"),
        ("a=key123456789,a=other12345678", "repeats the name 'a'"),
        ("default=key123456789", "reserved"),
        (f"{'x' * 33}=key123456789", "the name must be"),
    ],
)
def test_parse_rejects_malformed_entries_without_echoing_keys(raw, fragment):
    with pytest.raises(ConfigError, match=fragment) as raised:
        parse_api_keys(raw)
    assert "key123456789" not in str(raised.value)


def test_the_legacy_key_is_named_default_and_listed_first():
    ring = ApiKeys.build("legacy-secret-1", parse_api_keys("a=named-secret-1"))
    assert ring.names == ("default", "a")


def test_two_keys_with_the_same_value_are_rejected():
    with pytest.raises(ConfigError, match="same value"):
        ApiKeys.build("shared-secret-1", parse_api_keys("a=shared-secret-1"))


def test_identify_returns_the_name_or_none():
    ring = ApiKeys.build(None, parse_api_keys(NAMED))
    assert ring.identify(WEB) == "web" and ring.identify(REPORTS) == "reports"
    assert ring.identify("nope") is None and ring.identify(None) is None
    assert ring.identify("") is None and ApiKeys().identify(WEB) is None


def test_a_prefix_of_a_key_does_not_match():
    ring = ApiKeys.build(None, parse_api_keys(NAMED))
    assert ring.identify(WEB[:-1]) is None and ring.identify(WEB + "x") is None


@pytest.mark.parametrize("candidate", ["é", "Ã©", "密钥", "\x00"])
def test_comparison_never_raises_on_non_ascii_input(candidate):
    assert secrets_equal(candidate, "ascii-secret-123") is False
    assert ApiKeys.build("ascii-secret-123").identify(candidate) is None


def test_comparison_of_equal_non_ascii_secrets_succeeds():
    assert secrets_equal("密钥-secret", "密钥-secret") is True
    assert secrets_equal("a", None) is False and secrets_equal(None, "a") is False


def test_settings_read_the_named_keys_from_the_environment():
    settings = OpsSettings.from_env({"ANALYST_ENV": "production", "ANALYST_API_KEYS": NAMED})
    assert settings.key_ring.names == ("web", "reports")


def test_production_accepts_named_keys_without_the_legacy_key():
    OpsSettings.from_env({"ANALYST_ENV": "production", "ANALYST_API_KEYS": NAMED})
    with pytest.raises(ConfigError, match="ANALYST_API_KEYS"):
        OpsSettings.from_env({"ANALYST_ENV": "production"})


def test_a_short_named_key_is_rejected_by_name_and_never_echoed():
    with pytest.raises(ConfigError, match="'tiny' must be at least 8") as raised:
        OpsSettings.from_env({"ANALYST_ENV": "production", "ANALYST_API_KEYS": "tiny=abc"})
    assert "abc" not in str(raised.value).replace("API key", "")


def test_the_cors_wildcard_is_refused_with_only_named_keys():
    with pytest.raises(ConfigError, match="CORS"):
        OpsSettings.from_env({"ANALYST_API_KEYS": NAMED, "ANALYST_CORS_ORIGINS": "*"})


def test_an_unauthenticated_request_is_refused(chinook):
    client, _ = build(chinook)
    assert ask(client).status_code == 401
    assert ask(client, "wrong-key-0123456").status_code == 401


def test_each_named_key_is_accepted(chinook):
    client, _ = build(chinook)
    assert ask(client, WEB).status_code == 200
    assert ask(client, REPORTS).status_code == 200


def test_the_legacy_key_keeps_working_beside_named_keys(chinook):
    client, store = build(chinook, api_key="legacy-key-0123456")
    assert ask(client, "legacy-key-0123456").status_code == 200
    assert store.list_runs()[0]["key_name"] == "default"


def test_runs_are_attributed_to_the_key_name_never_the_key_value(chinook):
    client, store = build(chinook)
    ask(client, WEB)
    ask(client, REPORTS)
    ask(client, REPORTS)
    names = sorted(run["key_name"] for run in store.list_runs())
    assert names == ["reports", "reports", "web"]
    dump = "\n".join(store._conn.iterdump())
    assert WEB not in dump and REPORTS not in dump


def test_usage_reports_spend_per_key(chinook):
    client, _ = build(chinook)
    ask(client, WEB)
    ask(client, REPORTS)
    ask(client, REPORTS)
    usage = client.get("/v1/usage", headers={"X-API-Key": WEB}).json()
    counts = {row["key"]: row["runs"] for row in usage["by_key"]}
    assert counts == {"reports": 2, "web": 1}


def test_admin_routes_require_a_valid_named_key(chinook):
    client, _ = build(chinook)
    assert client.get("/v1/usage").status_code == 401
    assert client.get("/v1/usage", headers={"X-API-Key": "bad-key-0123456"}).status_code == 401
    assert client.get("/v1/usage", headers={"X-API-Key": REPORTS}).status_code == 200


def test_the_response_and_logs_name_the_key_but_not_its_value(chinook, caplog):
    client, _ = build(chinook)
    with caplog.at_level("INFO"):
        ask(client, WEB)
    finished = [r for r in caplog.records if r.getMessage() == "run finished"]
    assert finished and finished[0].key == "web"
    assert WEB not in "\n".join(f"{r.getMessage()} {r.__dict__}" for r in caplog.records)


def test_a_non_ascii_api_key_header_is_a_401_not_a_server_error(chinook):
    client, _ = build(chinook)
    response = client.post("/v1/ask", json=QUESTION, headers={"X-API-Key": "密钥".encode()})
    assert response.status_code == 401
    assert client.get("/v1/usage", headers={"X-API-Key": "é".encode()}).status_code == 401


def test_a_non_ascii_metrics_token_is_a_401_not_a_server_error(chinook):
    client, _ = build(chinook, metrics_token="metrics-token-12345")
    assert client.get("/metrics", headers={"Authorization": "Bearer é".encode()}).status_code == 401
    assert (
        client.get("/metrics", headers={"Authorization": "Bearer metrics-token-12345"}).status_code
        == 200
    )


def test_rate_limits_apply_per_key_not_per_address(chinook):
    client, _ = build(chinook, rate_limit_per_min=60, rate_limit_burst=1)
    assert ask(client, WEB).status_code == 200
    assert ask(client, WEB).status_code == 429
    assert ask(client, REPORTS).status_code == 200


def test_demo_mode_keeps_ask_open_and_admin_closed_without_a_key(chinook):
    demo = {"env": "demo", "daily_max_runs": 50, "rate_limit_per_min": 600, "rate_limit_burst": 50}
    client, store = build(chinook, api_keys=(), **demo)
    assert ask(client).status_code == 200
    assert client.get("/v1/usage").status_code == 403
    assert store.list_runs()[0]["key_name"] is None


def test_demo_mode_with_named_keys_attributes_a_valid_key_but_does_not_require_one(chinook):
    demo = {"env": "demo", "daily_max_runs": 50, "rate_limit_per_min": 600, "rate_limit_burst": 50}
    client, store = build(chinook, **demo)
    assert ask(client).status_code == 200
    assert ask(client, WEB).status_code == 200
    assert ask(client, "wrong-key-0123456").status_code == 200
    assert client.get("/v1/usage").status_code == 401
    assert [run["key_name"] for run in reversed(store.list_runs())][:2] == [None, "web"]


def test_anonymous_is_not_a_valid_key_name_to_present():
    assert ApiKeys.build(None, parse_api_keys(NAMED)).identify(ANONYMOUS) is None

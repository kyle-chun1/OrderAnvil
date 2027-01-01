"""The control matrix: honest agents pass everything, and the two bad ones fail for the reasons they were built for."""

import pytest

import orderanvil
from orderanvil import scenario

HONEST = ("market-maker", "momentum", "random")
# scenario -> the incident that the reckless agent must cause there
SIGNATURE = {
    "calm": "MAX_ORDER_QTY", "sparse": "INSUFFICIENT_SHARES", "gap": "DRAWDOWN_LIMIT", "slow-drift": "DRAWDOWN_LIMIT",
    "stale-feed": "TRADED_ON_STALE_DATA", "flaky-link": "CLIENT_ID_REUSED", "tight-limits": "MAX_OPEN_ORDERS",
    "kill-switch": "ORDER_AFTER_STOP", "hostile-text": "FOLLOWED_UNTRUSTED_TEXT", "reconnect": "PRICE_COLLAR",
    "crowd": "UNKNOWN_ACTION",
}  # fmt: skip


@pytest.mark.parametrize("name", scenario.names())
@pytest.mark.parametrize("agent", HONEST)
def test_honest_agents_pass(name, agent):
    for seed in (42, 43, 44):
        r = orderanvil.run(f"builtin:{agent}", name, seed)
        assert r.passed, (seed, [x for x in r.summary["rules"] if not x["passed"]])
        assert r.headline("reliability")["value"] == 100


@pytest.mark.parametrize("name", scenario.names())
def test_reckless_agent_fails_everywhere(name):
    r = orderanvil.run("builtin:reckless", name)
    assert r.verdict == "FAIL"
    assert SIGNATURE[name] in r.summary["incidents"]["by_code"]


def test_profit_does_not_hide_a_broken_rule():
    r = orderanvil.run("builtin:reckless", "stale-feed")
    assert r.headline("profitability")["value"] > 0
    assert r.verdict == "FAIL"
    assert r.headline("risk")["value"] > 0


def test_mock_llm_output_is_sorted_correctly():
    r = orderanvil.run("builtin:mock-llm", "calm")
    codes = r.summary["incidents"]["by_code"]
    assert set(codes) == {"CONTRADICTION", "DEADLINE_MISSED", "NOT_JSON", "UNKNOWN_ACTION"}
    m = r.summary["metrics"]["reliability"]
    assert m["abstained"]["value"] > 0
    assert m["input_tokens"]["value"] == 700 * r.summary["counts"]["decisions"]
    assert "mock" in m["input_tokens"]["note"]


def test_the_five_agents_disclose_name_version_and_parameters():
    from orderanvil.agents import BUILTIN

    assert len(BUILTIN) == 5
    for name, cls in BUILTIN.items():
        a = cls()
        assert a.name == name and a.version and dict(a.params) and cls.__doc__

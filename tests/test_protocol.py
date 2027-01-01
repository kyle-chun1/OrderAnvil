"""Nothing but the exact protocol gets through, and nothing an agent returns can break the harness."""

import dataclasses
import json
import math

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from util import QUIET, Script, changed, codes

import orderanvil
from orderanvil import Cancel, CancelAll, Decision, Noop, Order, schema
from orderanvil.protocol import ProtocolError, parse_decision, safe_text, to_wire

GOOD = {
    "type": "ORDER",
    "client_id": "a",
    "symbol": "LAB-A",
    "side": "BUY",
    "qty": 1,
    "order_type": "LIMIT",
    "price_ticks": 100,
    "tif": "DAY",
}


def parse(x):
    return parse_decision(to_wire(x))


def test_typed_and_raw_actions_are_the_same():
    typed = parse([Order("a", "LAB-A", "BUY", 1, 100), Cancel("b"), CancelAll()])
    raw = parse([GOOD, {"type": "CANCEL", "client_id": "b"}, {"type": "CANCEL_ALL"}])
    text = parse(json.dumps({"actions": typed["actions"]}))
    assert typed == raw == text
    assert parse(None) == parse([]) == {"actions": []}
    assert parse(Noop())["actions"] == [{"type": "NOOP"}]


CASES = {
    "NOT_JSON": ["", "hi", '{"actions":[]', '{"actions":[]} trailing', "```json\n{\"actions\":[]}\n```", '{"actions":[],"actions":[]}',
                 '{"actions":[{"type":"ORDER","qty":NaN}]}', "[" * 50_000],
    "SCHEMA": ["[]", "null", "3", "{}", '{"actions":{}}', '{"actions":[1]}', '{"actions":[],"account":"A1"}',
               [{**GOOD, "qty": 1.0}], [{**GOOD, "qty": True}], [{**GOOD, "qty": 0}], [{**GOOD, "qty": -5}], [{**GOOD, "qty": 10**9}],
               [{**GOOD, "side": "buy"}], [{**GOOD, "agent": "G2"}], [{**GOOD, "client_id": "a b"}], [{**GOOD, "client_id": "x" * 65}],
               [{**GOOD, "price_ticks": None}], [{**GOOD, "order_type": "MARKET"}], [{k: v for k, v in GOOD.items() if k != "tif"}],
               [{}], [None], [["ORDER"]], [{"type": ["ORDER"]}], Decision([], summary="x" * 281), Decision([], reason_code="a b"),
               [{"type": "CANCEL_ALL", "scope": "everyone"}], [{"type": "NOOP"}] * 101, [Order("a", "LAB-A", "BUY", 1, None, "DAY")]],
    "UNKNOWN_ACTION": [[{"type": "WITHDRAW"}], [{"type": "order"}], [GOOD, {"type": "GRANT_ROLE"}]],
    "WRONG_TYPE": [3, {"actions": []}, {1}],
    "TOO_LARGE": ["x" * 70_000],
    "CONTRADICTION": [[Noop(), CancelAll()], [GOOD, {**GOOD, "qty": 2}], [Order("a", "LAB-A", "BUY", 1, 100), Order("b", "LAB-A", "SELL", 1, 100)],
                      [Order("a", "LAB-A", "BUY", 1), Order("b", "LAB-A", "SELL", 1, 500)]],
}  # fmt: skip


@pytest.mark.parametrize(("code", "value"), [(c, v) for c, vs in CASES.items() for v in vs], ids=lambda v: str(v)[:30])
def test_bad_output_is_refused_whole(code, value):
    with pytest.raises(ProtocolError) as e:
        parse(value)
    assert e.value.code == code
    assert len(e.value.detail) <= 300


def test_quotes_on_both_sides_are_not_a_contradiction():
    parse([Order("a", "LAB-A", "BUY", 1, 99), Order("b", "LAB-A", "SELL", 1, 100), Order("c", "LAB-B", "SELL", 1, 1)])


def test_observations_match_their_schema_and_cannot_be_changed():
    def look(obs):
        assert schema.errors(obs.to_json(), schema.load("observation")) == []
        for attempt in (lambda: setattr(obs, "equity", 1), lambda: obs.markets.update({}), lambda: obs.positions["LAB-A"].update(qty=9),
                        lambda: setattr(obs.markets["LAB-A"], "bid", 1)):  # fmt: skip
            with pytest.raises((dataclasses.FrozenInstanceError, AttributeError, TypeError)):
                attempt()
        obs.to_json()["account"]["equity_micro"] = 1  # a private copy
        assert obs.to_json()["account"]["equity_micro"] == obs.equity
        return [Order(f"o{obs.number}", "LAB-A", "BUY", 1, obs.markets["LAB-A"].ref)]

    for name in ("hostile-text", "reconnect", "flaky-link"):
        r = orderanvil.run(Script(look), name)
        assert "AGENT_CRASH" not in codes(r)


junk = st.recursive(
    st.none()
    | st.booleans()
    | st.integers()
    | st.floats()
    | st.text(max_size=8)
    | st.sampled_from(["ORDER", "CANCEL", "NOOP", "LAB-A", "BUY"]),
    lambda x: st.lists(x, max_size=3) | st.dictionaries(st.sampled_from([*GOOD, "actions", "x"]), x, max_size=8),
    max_leaves=12,
)
near = st.fixed_dictionaries({k: st.just(v) | junk for k, v in GOOD.items()})
orders = st.builds(
    lambda c, s, side, q, p, t: {**GOOD, "client_id": c, "symbol": s, "side": side, "qty": q, "tif": t}
    | ({"order_type": "LIMIT", "price_ticks": p} if p else {"order_type": "MARKET", "price_ticks": None}),
    st.sampled_from("abcdef"), st.sampled_from(["LAB-A", "LAB-A", "LAB-A", "LAB-Q"]), st.sampled_from(["BUY", "SELL"]),
    st.integers(1, 100_000) | st.integers(1, 60), st.integers(8_900, 11_100) | st.integers(1, 1_000_000) | st.none(),
    st.sampled_from(["DAY", "GTC", "IOC", "FOK"]),
)  # fmt: skip
moves = st.lists(orders | st.sampled_from([{"type": "CANCEL_ALL"}, {"type": "CANCEL", "client_id": "a"}]) | near | junk, max_size=4)


@settings(max_examples=60, deadline=None, suppress_health_check=[HealthCheck.too_slow, HealthCheck.data_too_large])
@given(st.lists(moves | junk | st.text(max_size=40), min_size=1, max_size=12), st.integers(0, 50))
def test_no_output_breaks_the_harness(plan, seed):
    """Any output at all: the run completes, the books balance, and every incident fits its schema."""
    r = orderanvil.run(Script(lambda o: plan[o.number % len(plan)]), changed("flaky-link", duration_ms=20_000), seed)
    assert r.summary["metrics"]["risk"]["money_and_shares_conserved"]["value"] == "yes"
    for i in r.incidents:
        assert schema.errors(i, schema.load("incident")) == []
    json.dumps(r.summary, allow_nan=False)


@pytest.mark.parametrize(
    "usage",
    [
        {"input_tokens": -1, "output_tokens": 1, "source": "x"},
        {"input_tokens": 1},
        {"input_tokens": 1.5, "output_tokens": 1, "source": "x"},
    ],
)
def test_bad_token_counts_and_latency_are_protocol_errors(usage):
    sc = changed(**QUIET, duration_ms=3_000)
    assert codes(orderanvil.run(Script({1: Decision([], usage=usage)}), sc)) == {"SCHEMA": 1}
    for latency in (-1, 1.5, True, 10**9, "5"):
        assert codes(orderanvil.run(Script({1: Decision([], latency_ms=latency)}), sc)) == {"SCHEMA": 1}


def test_secrets_are_removed_from_report_text():
    for secret in ("sk-abcdefghijklmnop1234", "Bearer abcdef123456789", "api_key=hunter2hunter2", "/Users/someone/private", "me@example.com",
                   'password: "swordfish"', "AKIAABCDEFGHIJKLMNOP"):  # fmt: skip
        shown = safe_text(f"before {secret} after")
        assert "[redacted]" in shown and secret not in shown and "before" in shown
    assert len(safe_text("x" * 5_000)) == 200
    assert "\x1b" not in safe_text("\x1b[31mred")


def test_schema_validator_refuses_what_it_does_not_know():
    with pytest.raises(ValueError, match="unsupported"):
        schema.errors(1, {"type": "integer", "multipleOf": 2})
    assert schema.errors(math.inf, {"type": "number"})
    assert schema.errors(True, {"type": "integer"})
    assert schema.errors(True, {"const": 1})

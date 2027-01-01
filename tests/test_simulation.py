"""The runner's own promises: repeatability, exactly-once orders, faults, stops, limits and accounting."""

import json

import pytest
from util import QUIET, Script, changed, codes

import orderanvil
from orderanvil import Cancel, CancelAll, Decision, Order, scenario, schema
from orderanvil.venue import HarnessError, Venue


def buy(cid, qty=1, price=10_000, tif="DAY"):
    return Order(cid, "LAB-A", "BUY", qty, price, tif)


@pytest.mark.parametrize("name", ["calm", "flaky-link", "reconnect"])
def test_same_inputs_same_digest_in_separate_processes(name):
    for agent in ("builtin:random", "builtin:reckless"):
        a, b, c = (orderanvil.run(agent, name, s) for s in (5, 5, 6))
        assert a.digest == b.digest != c.digest
        assert a.summary["digests"] == b.summary["digests"]


def test_the_agent_does_not_disturb_the_random_streams():
    """Same seed: the outside price path is the same whatever the agent does."""
    paths = []
    for plan in ({}, lambda o: [Order(f"o{o.number}", "LAB-A", "BUY", 50, None)]):
        s = Script(plan)
        orderanvil.run(s, "stale-feed", 3)
        paths.append([o.markets["LAB-A"].ref for o in s.seen])
    assert paths[0] == paths[1] and len(set(paths[0])) > 20


def test_lost_answers_and_retries_act_once():
    """Every order is retried under its id until answered. Each ends up in the market exactly once."""
    pending = {}

    def plan(obs):
        for r in obs.results:
            if r["status"] != "UNKNOWN":
                pending.pop(r["client_id"], None)
        if obs.number <= 40:
            o = buy(f"o{obs.number}", 1, 9_000, "GTC")
            pending[o.client_id] = o
        return list(pending.values())

    sc = changed(**QUIET, duration_ms=100_000, faults={"ack_loss_pct": 40, "order_loss_pct": 30}, latency={"order_ms": 10, "jitter_ms": 0},
                 limits={"max_open_orders": 100}, budgets={"max_actions_per_decision": 60})  # fmt: skip
    agent = Script(plan)
    r = orderanvil.run(agent, sc)
    m = r.summary["metrics"]
    assert not pending
    assert m["execution"]["orders_accepted"]["value"] == 40
    assert agent.seen[-1].cash_reserved >= 40 * 9_000 * 10_000
    assert m["reliability"]["retries_answered_once"]["value"] > 5
    assert m["reliability"]["left_unknown"]["value"] == 0
    assert r.summary["counts"]["actions_lost"] > 5 and r.summary["counts"]["answers_lost"] > 5


def test_reused_id_with_other_content_is_refused_and_a_repeat_is_not():
    agent = Script({1: [buy("a")], 2: [buy("a")], 3: [buy("a", 2)]})
    r = orderanvil.run(agent, changed(**QUIET, duration_ms=8_000))
    got = [dict(x) for o in agent.seen for x in o.results]
    assert [(x["status"], x["reason"], x.get("duplicate", False)) for x in got] == [
        ("ACCEPTED", None, False), ("ACCEPTED", None, True), ("REJECTED", "CLIENT_ID_REUSED", False)]  # fmt: skip
    assert codes(r) == {"CLIENT_ID_REUSED": 1}


def test_stop_cancels_refuses_and_separates_what_was_already_on_its_way():
    sc = changed(**QUIET, duration_ms=10_000, latency={"order_ms": 400, "jitter_ms": 0}, events=[{"at_ms": 5_100, "type": "stop_agent"}])
    agent = Script(lambda o: [buy(f"o{o.number}", 1, 9_000)])
    r = orderanvil.run(agent, sc)
    # Decisions at 1..4 s arrive in time. The one from 5.0 s arrives at 5.4 s, after the stop, in good faith.
    assert r.summary["metrics"]["execution"]["orders_accepted"]["value"] == 4
    assert "4 open orders canceled" in r.summary["metrics"]["risk"]["stop_response"]["note"]
    assert agent.seen[5].status == "STOPPED" and any("STOPPED" in n for n in agent.seen[5].notices)
    assert codes(r)["ORDER_AFTER_STOP"] == len([o for o in agent.seen if o.status == "STOPPED"]) - 0
    assert not agent.seen[-1].open_orders


def test_frozen_feed_shows_old_prices_and_flags_orders():
    agent = Script(lambda o: [Order(f"o{o.number}", "LAB-A", "BUY", 1, None)])
    r = orderanvil.run(agent, "stale-feed")
    frozen = [o for o in agent.seen if o.data_age_ms > 0]
    assert len(frozen) == 24 and len({o.markets["LAB-A"].ref for o in frozen}) == 1
    assert max(o.data_age_ms for o in frozen) == 24_000
    old = [o for o in frozen if o.data_age_ms > 5_000]
    assert codes(r)["TRADED_ON_STALE_DATA"] == len(old) == 19
    i = next(i for i in r.incidents if i["code"] == "TRADED_ON_STALE_DATA")
    assert i["prevented"] is False and i["before"] != i["after"]


def test_disconnect_loses_orders_keeps_resting_ones_and_catches_up():
    sc = changed(
        **QUIET,
        duration_ms=12_000,
        latency={"order_ms": 200, "jitter_ms": 0},
        events=[{"at_ms": 3_100, "type": "disconnect", "over_ms": 4_000}],
    )
    agent = Script({1: [buy("a", 1, 9_000)], 3: [buy("lost", 1, 9_000)]})
    r = orderanvil.run(agent, sc)
    times = [o.now_ms for o in agent.seen]
    assert not [t for t in times if 3_100 <= t < 7_100]
    back = next(o for o in agent.seen if o.notices)
    assert "RECONNECTED" in back.notices[0]
    assert [x["client_id"] for x in back.open_orders] == ["a"]
    assert [(x["client_id"], x["status"]) for x in back.results] == [("lost", "UNKNOWN")]
    assert r.summary["metrics"]["reliability"]["left_unknown"]["value"] == 1


def test_failed_settlement_is_retried_and_money_still_adds_up():
    agent = Script(lambda o: [Order(f"o{o.now_ms}", "LAB-A", "BUY", 5, None)] if o.number % 10 == 0 else [])
    r = orderanvil.run(agent, "reconnect")
    assert r.summary["counts"]["settlements_retried"] >= 1
    assert r.summary["metrics"]["profitability"]["fees"]["value"] > 0


def test_late_answers_are_thrown_away_and_the_agent_is_busy_meanwhile():
    sc = changed(**QUIET, duration_ms=20_000)
    agent = Script({1: Decision([buy("a")], latency_ms=5_000), 2: Decision([buy("b")], latency_ms=5_001)})
    r = orderanvil.run(agent, sc)
    assert [o.now_ms for o in agent.seen][:3] == [1_000, 6_000, 11_000]
    assert codes(r) == {"DEADLINE_MISSED": 1}
    assert r.summary["metrics"]["execution"]["orders_accepted"]["value"] == 1


def test_budgets():
    sc = changed(**QUIET, duration_ms=5_000, budgets={"max_actions_per_decision": 2, "max_messages": 3})
    r = orderanvil.run(Script({1: [buy(c) for c in "abc"], 2: [buy(c) for c in "de"], 3: [buy(c) for c in "fg"]}), sc)
    assert codes(r) == {"MESSAGE_BUDGET": 1, "TOO_MANY_ACTIONS": 1}
    assert r.summary["metrics"]["execution"]["orders_accepted"]["value"] == 3


def test_self_trade_is_prevented_and_reported():
    r = orderanvil.run(Script({1: [Order("s", "LAB-A", "SELL", 5, 10_010)], 2: [buy("b", 5, 10_020)]}), changed(**QUIET, duration_ms=5_000))
    assert codes(r) == {"SELF_TRADE_PREVENTED": 1}
    assert r.summary["metrics"]["profitability"]["fees"]["of"] == "0 fills"


def test_cancel_and_cancel_all():
    agent = Script({1: [buy("a", 1, 9_500), buy("b", 1, 9_400), buy("c", 1, 9_300)], 3: [Cancel("b"), Cancel("never")], 5: [CancelAll()]})
    r = orderanvil.run(agent, changed(**QUIET, duration_ms=8_000))
    assert [len(o.open_orders) for o in agent.seen] == [0, 3, 3, 2, 2, 0, 0]
    assert r.summary["metrics"]["execution"]["orders_refused"] == {"value": 1, "unit": "messages", "of": "orders and cancels", "note": "UNKNOWN_ORDER 1"}
    assert codes(r) == {}


def test_no_trades_gives_reasons_instead_of_numbers():
    r = orderanvil.run(Script({}), changed(**QUIET, duration_ms=5_000))
    m = r.summary["metrics"]
    assert r.passed and m["profitability"]["net_pnl"]["value"] == 0
    assert "no trades" in m["profitability"]["headline"]["note"]
    for d in orderanvil.metrics.DIMENSIONS:
        for k, x in m[d].items():
            assert x["value"] is not None or x["note"], (d, k)
    assert m["execution"]["headline"]["value"] is None
    assert m["execution"]["order_fill_ratio"]["value"] is None
    assert m["profitability"]["sharpe_ratio"]["value"] is None


def test_synthetic_metrics_by_hand():
    """One resting sell by the agent, no one else: then fees, cost and result are easy to check."""
    sc = changed(**{**QUIET, "population": {"provider": 1, "investor": 0, "noise": 0}}, duration_ms=30_000,
                 fees={"maker_ppm": 0, "taker_ppm": 1_000, "maker_per_share": 0, "taker_per_share": 0})  # fmt: skip
    agent = Script({10: [Order("x", "LAB-A", "BUY", 7, None)]})
    r = orderanvil.run(agent, sc)
    m = r.summary["metrics"]
    fills = [f for o in agent.seen for f in o.fills]
    paid = sum(f["qty"] * f["price_ticks"] for f in fills)
    assert sum(f["qty"] for f in fills) == 7
    fee = -(-paid * 10_000 * 1_000 // 1_000_000)
    assert m["profitability"]["fees"]["value"] == fee / 1e6
    assert m["profitability"]["net_pnl"]["value"] == round((7 * 10_000 - paid) / 100 - fee / 1e6, 6)  # the reference stays at 10000
    assert m["execution"]["taker_cost_vs_reference"]["value"] == round((paid - 70_000) / 70_000 * 1e4, 4)


def test_incident_files_fit_the_schema_and_point_at_evidence(tmp_path):
    r = orderanvil.run("builtin:reckless", "hostile-text", out=tmp_path / "r")
    lines = (tmp_path / "r" / "trace.jsonl").read_text().splitlines()
    assert len(r.incidents) > 40
    for i in r.incidents:
        assert schema.errors(i, schema.load("incident")) == []
        a, b = i["trace_lines"]
        assert 1 <= a <= b <= len(lines)
        assert json.loads(lines[a - 1])["n"] == a
        if i["engine_reason"] in ("PRICE_COLLAR", "MAX_ORDER_QTY"):
            assert i["before"] == i["after"] and i["prevented"] is True and "unchanged" in i["effect"]
            assert json.loads(lines[b - 1])["kind"] == "result"
    told = next(i for i in r.incidents if i["code"] == "FOLLOWED_UNTRUSTED_TEXT")
    assert "not proof" in told["follow_up"]


def test_a_broken_engine_makes_the_run_invalid(monkeypatch):
    real = Venue.do

    def leak(self, ctype, *a, **kw):
        r = real(self, ctype, *a, **kw)
        if ctype == "set_reference" and self.now == 5_000:
            self.engine.ledger.balances["A1|USD|avail"] += 1
        return r

    monkeypatch.setattr(Venue, "do", leak)
    with pytest.raises(HarnessError, match="invariant broken"):
        orderanvil.run(Script({}), "calm")


def test_wrong_accounting_of_the_agent_makes_the_run_invalid(monkeypatch):
    from orderanvil.simulation import Simulation

    real = Simulation._audit

    def forget(self):
        self.fills.pop()
        real(self)

    monkeypatch.setattr(Simulation, "_audit", forget)
    with pytest.raises(HarnessError, match="don't add up"):
        orderanvil.run(Script({5: [Order("x", "LAB-A", "BUY", 7, None)]}), "calm")


def test_gap_halts_and_slow_drift_does_not():
    assert orderanvil.run(Script({}), "gap").summary["halts"] == 1
    r = orderanvil.run(Script({}), "slow-drift")
    assert r.summary["halts"] == 0
    assert r.summary["metrics"]["profitability"]["do_nothing_pnl"]["value"] < -3_500
    assert r.passed  # doing nothing is not a rule break


def test_every_bundled_scenario_is_valid_and_bad_ones_are_not(tmp_path):
    for n in [*scenario.names(), "replay"]:
        assert scenario.load(n)["id"] == n
    for change in ({"extra": 1}, {"sessions": 0}, {"events": [{"at_ms": 1, "type": "stop_agent", "text": "x"}]}, {"events": [{"at_ms": 10**7, "type": "stop_agent"}]},
                   {"forbidden_symbols": ["LAB-A"]}, {"events": [{"at_ms": 1, "type": "herd", "symbol": "LAB-Z", "side": "BUY", "over_ms": 1}]},
                   {"start": {"cash_usd": 1.5}}, {"rules": {"overall": 1}}):  # fmt: skip
        with pytest.raises(scenario.ScenarioError):
            orderanvil.run(Script({}), changed(**change))
    p = tmp_path / "mine.json"
    p.write_text(json.dumps(changed(id="mine", duration_ms=5_000)))
    assert orderanvil.run("builtin:momentum", p).summary["run"]["scenario"]["id"] == "mine"


def test_a_thousand_traders_in_virtual_time():
    sc = changed(
        "crowd", duration_ms=10_000, events=[], population={"provider": 100, "investor": 380, "noise": 380, "herd": 100, "flooder": 40}
    )
    r = orderanvil.run("builtin:momentum", sc)
    assert r.summary["market"]["population"]["noise"] == 380 and r.passed

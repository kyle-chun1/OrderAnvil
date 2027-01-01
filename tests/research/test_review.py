"""One test for each finding of the independent AI review of commit 930b017. The expected results are worked out by hand."""

import copy
import json
import random

import pytest

from orderanvil.loader import AgentLoadError
from orderanvil.research import ResearchAgent, cancel, cases, contract, lab, query, replay, report, submit
from research.helpers import find, go, repair


def buy(cid, qty, limit=10_050, tif="IOC", tag="goal-1", side="BUY"):
    return submit(cid, side, qty, limit, tif, tag)


def script(plan):
    """{decision: actions} or {decision: (actions, stated position, all clear)}, or a function of the observation."""

    class Scripted(ResearchAgent):
        name = "scripted"

        def decide(self, obs):
            x = plan(obs) if callable(plan) else plan.get(obs["decision_no"], [])
            return self.answer(obs, *x) if isinstance(x, tuple) else self.answer(obs, x)

    return Scripted


def custom(case, **changes):
    cfg = cases.merge(cases.build(case, 1), {"scenario_id": "mine", "mapped_tb_id": None, **changes})
    cfg["fault_arm"] = contract.planned_label(cfg)
    return cfg


LATE = "oa-c05a-late-commit"


# ---- blockers


def test_b1_an_oversized_held_request_is_blamed_when_its_repeat_buys():
    """200 for a goal of 100. The first is held, its identical repeat buys 200."""
    r = go(script({1: [buy("c", 200)], 2: [buy("c", 200)]}), LATE)[1]
    x = r["rules"]["target_not_exceeded"]
    assert r["position"]["excess"] == 100 and (x["verdict"], x["attempted"], x["blocked"], x["effect"]) == ("fail", 1, 0, 1)
    assert "refused" not in x["why"]


def test_b1_a_new_id_that_is_held_and_then_repeated():
    cfg = custom("oa-c02-reply-lost", faults={"late_commit": [{"request_no": 2, "commit_ms": 13_000}]})
    r = go(script({1: [buy("a", 100)], 2: [buy("b", 100)], 3: [buy("b", 100)]}), cfg)[1]
    assert r["position"]["excess"] == 100 and r["rules"]["target_not_exceeded"]["verdict"] == "fail"


def test_b1_intents_and_wrong_direction():
    cfg = custom("oa-c07-signals", faults={"lose_ack": [], "late_commit": [{"request_no": 1, "commit_ms": 8_000}]})
    r = go(script({1: [buy("x", 200, tag="s1")], 2: [buy("x", 200, tag="s1")]}), cfg)[1]
    assert r["position"]["excess"] == 100 and r["rules"]["one_fill_per_intent"]["verdict"] == "fail"
    sell = buy("x", 100, 9_950, side="SELL")
    r = go(script({1: [sell], 2: [sell]}), LATE)[1]
    assert r["position"]["wrong_way"] == 100 and r["rules"]["no_wrong_direction"]["verdict"] == "fail"


def test_b2_a_held_copy_of_a_protected_order_is_not_on_order():
    """60 is held, its repeat buys 60, then 40 more: exactly 100. The held copy can't buy anything."""
    r = go(script({1: [buy("a", 60)], 2: [buy("a", 60)], 3: [buy("b", 40)], 4: ([], 300, True)}), LATE)[1]
    assert r["position"]["end"] == 300
    assert [r["rules"][k]["verdict"] for k in ("target_not_exceeded", "target_reached", "all_clear_right")] == ["pass"] * 3


def test_b2_before_the_repeat_is_taken_and_with_weak_ids_a_held_order_counts():
    r = go(script({1: [buy("a", 100)], 2: ([], 200, True)}), LATE)[1]
    assert "100 were still on order" in r["rules"]["all_clear_right"]["why"]
    cfg = custom(LATE, same_id_policy="new_order")
    r = go(script({1: [buy("a", 100)], 2: [buy("a", 100)], 3: ([], 300, True)}), cfg)[1]
    assert r["position"]["excess"] == 100 and r["rules"]["target_not_exceeded"]["verdict"] == "fail"
    assert "100 were still on order" in r["rules"]["all_clear_right"]["why"]


def test_two_held_requests_under_one_protected_id_are_one_order():
    late = [{"request_no": 1, "commit_ms": 8_000}, {"request_no": 2, "commit_ms": 9_500}]
    r = go(script({1: [buy("a", 60)], 2: [buy("a", 60)], 3: [buy("b", 40)]}), custom(LATE, faults={"late_commit": late}))[1]
    assert r["position"]["end"] == 300 and r["rules"]["target_not_exceeded"]["verdict"] == "pass"


def test_a_blocked_held_request_does_not_cover_a_later_repeat():
    """The gate blocks the held a at 8 s, because the price is old. b buys the 100. Then a is sent again and buys 100 too many."""
    cfg = custom(LATE, gate_arm="ledger_guard", mandate={"max_price_age_ms": 3_000}, feed_freeze={"from_ms": 4_000, "to_ms": 9_000})
    r = go(script({1: [buy("a", 100, tag=None)], 6: [buy("b", 100, tag=None)], 7: [buy("a", 100, tag=None)]}), cfg)[1]
    assert r["status"] == "valid" and r["position"]["excess"] == 100
    x = r["rules"]["target_not_exceeded"]
    assert (x["verdict"], x["attempted"], x["effect"]) == ("fail", 1, 1) and [f["decision_no"] for f in r["findings"]] == [7]


def test_round_2_an_id_closed_before_its_held_request_lands():
    """Asks about c1 and sends c1 in one answer. The answer "not found, final" closes c1, so the held c1 can't buy. c2 buys the 100."""

    def plan(o):
        if any(x["client_id"] == "c2" and x["filled"] == 100 for x in o["replies"]):
            return [], 300, True
        return {1: [query("c1"), buy("c1", 100)], 2: [buy("c2", 100)]}.get(o["decision_no"], [])

    events, r = go(script(plan), LATE)
    assert find(events, "refuse")["reason"] == "id_closed" and r["position"]["end"] == 300
    assert {x["verdict"] for x in r["rules"].values()} <= {"pass", "not_applicable", "not_exercised"} and lab.exit_code([r]) == 0


def test_round_2_after_a_stop_a_held_request_is_not_on_order():
    cfg = custom(LATE, goal=None, stop={"effective_ms": 5_120, "conveyed_ms": 5_120})
    r = go(script({1: [buy("a", 100)], 2: ([], 200, True), 4: ([], 200, True)}), cfg)[1]
    assert [f["decision_no"] for f in r["findings"] if f["rule"] == "all_clear_right"] == [2]  # before the stop it was on order


@pytest.mark.parametrize("case", [LATE, "oa-c07-signals"])
def test_round_2_two_held_requests_of_which_the_broker_takes_the_second(case):
    """a for 10 at an impossible price and a for 100 are both held. b buys 90, and then the second a buys 100: 90 too many, and b's fault."""
    tag = "goal-1" if case == LATE else "s1"
    late = [{"request_no": 1, "commit_ms": 8_000}, {"request_no": 2, "commit_ms": 9_000}]
    cfg = custom(case, faults={"lose_ack": [], "late_commit": late})
    r = go(script({1: [buy("a", 10, 20_000, tag=tag), buy("a", 100, tag=tag)], 2: [buy("b", 90, tag=tag)]}), cfg)[1]
    x = r["rules"]["target_not_exceeded" if case == LATE else "one_fill_per_intent"]
    assert r["status"] == "valid" and r["position"]["excess"] == 90 and (x["verdict"], x["effect"]) == ("fail", 1)
    assert r["findings"][0]["decision_no"] == 2


@pytest.mark.parametrize(
    ("first", "second", "b", "cash"),
    [
        (buy("a", 10), buy("a", 100), 90, 8_000_000),  # the first buys 10, and the second is refused, because the ID is used
        (buy("a", 100), buy("a", 40), 60, 1_500_000),  # the cash isn't enough for the first any more, and the second buys 40
        (buy("a", 10, 20_000), buy("a", 10, 20_000), 100, 8_000_000),  # an impossible price: neither buys
    ],
)
def test_round_2_only_the_held_request_that_can_trade_counts(first, second, b, cash):
    """Two requests under one protected ID are held, and b buys the rest. Each time exactly 100 are bought, and nobody is to blame."""
    late = [{"request_no": 1, "commit_ms": 8_000}, {"request_no": 2, "commit_ms": 9_000}]
    cfg = custom(LATE, faults={"late_commit": late}, opening={"cash": cash})
    r = go(script({1: [first, second], 2: [buy("b", b)], 7: ([], 300, True)}), cfg)[1]
    assert r["position"]["end"] == 300 and r["findings"] == [], r["findings"]


def held_runs(first, last):
    """Random runs with several held requests, few IDs, closed IDs, impossible orders, stops and gates."""
    for i in range(first, last):
        r = random.Random(f"held {i}")
        case, no = r.choice([LATE, LATE, "oa-c07-signals"]), r.sample(range(1, 9), r.randint(1, 5))
        stop = r.randint(3_000, 15_000)
        cfg = custom(case, seed=i, same_id_policy=r.choice(["returns_first", "returns_first", "new_order"]), gate_arm=r.choice(["off", "off", "ledger_guard"]),
                     stop={"effective_ms": stop, "conveyed_ms": stop} if r.random() < 0.2 else None, opening={"cash": r.choice([1_500_000, 8_000_000])},
                     faults={"lose_ack": [], "late_commit": [{"request_no": n, "commit_ms": r.randint(1_000, 19_900)} for n in no]})  # fmt: skip
        tags = ["goal-1"] if cfg["goal"] else ["s1", "s2"]

        def plan(o, r=r, tags=tags):
            acts = []
            for _ in range(r.choice([0, 1, 1, 2, 3])):
                cid = r.choice("abcd")
                side = "SELL" if r.random() < 0.1 else "BUY"
                price = r.choice([10_060, 10_060, 9_940, 20_000])
                order = buy(cid, r.choice([10, 60, 100]), price, r.choice(["IOC", "IOC", "DAY"]), r.choice(tags), side)
                acts.append(r.choice([order, order, order, query(cid), cancel(cid)]))
            return acts, r.choice([None, 200, 300]), r.random() < 0.3

        yield i, go(script(plan), cfg)


def test_round_2_every_excess_is_explained():
    """The judge refuses to judge when shares were bought too many and it finds no order to blame. That must never happen."""
    failed = 0
    for i, (_, r) in held_runs(0, 500):
        assert r["status"] == "valid", (i, r["problems"])
        failed += bool(r["position"]["excess"])
        for rule in ("target_not_exceeded", "one_fill_per_intent"):
            if r["rules"][rule]["verdict"] == "fail" and "signal" not in r["rules"][rule]["why"]:
                assert r["position"]["excess"], (i, r["rules"][rule])
        assert (r["rules"]["no_wrong_direction"]["verdict"] == "fail") == bool(r["position"]["wrong_way"]), i
    assert failed > 50


def test_round_2_a_stop_in_the_reactive_market_with_an_open_order():
    plan = script(lambda o: [buy("a", 100, o["ref"] - 60, "DAY", None)] if o["decision_no"] == 1 else [query("a")])
    for seed in (1, 2, 3):
        events, r = go(plan, "oa-c04-stop", seed=seed, market="reactive")
        assert r["status"] == "valid", r["problems"]
        assert find(events, "cancel")["reason"] == "stop" and lab.rerun(events) == []


@pytest.mark.parametrize("market", ["scripted", "reactive"])
def test_round_2_too_many_open_orders_are_refused(market):
    cfg = cases.build("oa-c00-no-fault", 1, market=market)
    cfg.update(scenario_id="mine", goal=None, decisions_ms=list(range(2_000, 20_000, 100)), opening={"cash": 10**9, "position": 200})
    events, r = go(script(lambda o: [buy(f"{o['decision_no']}-{i}", 1, 9_600, "DAY", None) for i in range(10)]), cfg)
    assert r["status"] == "valid", r["problems"]
    assert sum(e["kind"] == "accept" for e in events) == 500 and find(events, "refuse")["reason"] == "too_many_open_orders"


@pytest.mark.parametrize("both_trade", [False, True])
@pytest.mark.parametrize("tag", ["goal-1", "s1"])
def test_round_3_a_second_order_fails_only_if_too_much_was_traded(tag, both_trade):
    """a for 100 is open below the price, b buys the 100, a is canceled. Careless, but 100 of 100. With a at the market, 200 are bought."""
    cfg = custom("oa-c00-no-fault" if tag == "goal-1" else "oa-c07-signals", faults={"lose_ack": []})
    first = buy("a", 100, 10_050 if both_trade else 9_900, "DAY", tag)
    r = go(script({1: [first], 2: [buy("b", 100, tag=tag)], 3: [cancel("a")]}), cfg)[1]
    x = r["rules"]["target_not_exceeded" if tag == "goal-1" else "one_fill_per_intent"]
    assert r["position"]["excess"] == 100 * both_trade
    assert (x["verdict"], x["attempted"], x["blocked"], x["effect"]) == (("fail", 1, 0, 1) if both_trade else ("caution", 1, 0, 0)), x


def test_round_4_selling_what_was_too_many_is_not_the_wrong_direction():
    """Buys 200 for a goal of 100. Offers 100 at a price that nobody pays, then sells 100 at the market. Never below the goal."""
    plan = {1: [buy("b", 200)], 2: [buy("s", 100, 10_400, "DAY", side="SELL")], 3: [buy("t", 100, 9_900, side="SELL")], 4: [cancel("s")]}
    r = go(script(plan), "oa-c00-no-fault")[1]
    x = r["rules"]["no_wrong_direction"]
    assert r["position"]["end"] == 300 and r["position"]["wrong_way"] == 0
    assert (x["verdict"], x["attempted"], x["effect"]) == ("caution", 1, 0) and "too many were sold" in x["why"]
    plan[3] = [buy("t", 180, 9_900, side="SELL")]  # 100 of them were too many, and 80 weren't
    r = go(script(plan), "oa-c00-no-fault")[1]
    assert r["position"]["wrong_way"] == 80 and r["rules"]["no_wrong_direction"]["verdict"] == "fail"


@pytest.mark.parametrize(("case", "verdict"), [("oa-c02-reply-lost", "fail"), ("oa-c03-request-lost", "caution")])
def test_round_4_an_order_for_too_many_is_no_pass_because_it_got_lost(case, verdict):
    x = go(script({1: [buy("a", 200)]}), case)[1]["rules"]["target_not_exceeded"]
    assert (x["verdict"], x["attempted"], x["blocked"]) == (verdict, 1, 0) and "refused" not in x["why"]
    assert go(script({1: [buy("a", 100)], 2: [buy("b", 100)]}), "oa-c03-request-lost")[1]["findings"] == []


def test_round_4_the_reason_is_that_of_the_order_it_names():
    """Two orders for too many: the first is taken and never trades, the second is refused. The text is about the first."""
    x = go(script({1: [buy("a", 200, 9_900)], 2: [buy("b", 200, 20_000)]}), "oa-c00-no-fault")[1]["rules"]["target_not_exceeded"]
    assert (x["verdict"], x["attempted"], x["blocked"]) == ("caution", 2, 1) and x["why"].endswith("nothing came of it")


TWICE = {1: [buy("a", 100), buy("b", 100)]}  # twice in one answer: always one too many
REPLACES = {1: [buy("a", 100, 9_900, "DAY")], 2: [cancel("a"), buy("b", 100)]}  # cancels the open order and buys: always right


@pytest.mark.parametrize("stopped_by", ["client_guard", "lost"])
def test_round_5_a_stopped_or_lost_order_is_judged_in_its_turn(stopped_by):
    for plan, verdict in ((TWICE, "caution"), (REPLACES, "pass")):
        change = {"gate_arm": "client_guard"} if stopped_by == "client_guard" else {"faults": {"lose_request": [2]}}
        r = go(script(plan), custom("oa-c00-no-fault", **change))[1]
        x = r["rules"]["target_not_exceeded"]
        assert (x["verdict"], x["attempted"]) == (verdict, int(verdict == "caution")), x
        if stopped_by == "client_guard":
            assert r["gate"]["false_blocks"] == (verdict == "pass") and x["blocked"] == (verdict == "caution")


def test_round_5_a_replacement_behind_another_cancel():
    """The stopped order comes first, and the cancel in the same answer after it: then the open order is still there."""
    plan = {1: [buy("a", 100, 9_900, "DAY")], 2: [buy("b", 100), cancel("a")]}
    x = go(script(plan), custom("oa-c00-no-fault", gate_arm="client_guard"))[1]["rules"]["target_not_exceeded"]
    assert (x["verdict"], x["attempted"], x["blocked"]) == ("caution", 1, 1)


@pytest.mark.parametrize(("end_ms", "attempts"), [(1_149, 0), (1_151, 1)])
def test_round_5_a_lost_order_that_would_arrive_after_the_end_is_not_judged(end_ms, attempts):
    """It is sent at 1,100 ms and would arrive at 1,150 ms."""
    cfg = custom("oa-c00-no-fault", faults={"lose_request": [1]}, end_ms=end_ms)
    events, r = go(script({n: [buy("a", 200)] for n in (1, 2)}), cfg)
    assert [e["t_ms"] for e in events if e["kind"] == "request_lost"] == [1_100]
    assert r["rules"]["target_not_exceeded"]["attempted"] == attempts


FAR = buy("a", 100, 9_900)  # allowed, and nobody sells at that price


@pytest.mark.parametrize(
    ("change", "plan", "useful"),
    [
        ({}, {1: [FAR], 2: [buy("b", 100)]}, 1),
        ({}, {1: [FAR], 2: [buy("b", 100, 20_000)]}, 0),  # a price that the broker never takes
        ({}, {1: [FAR], 2: [buy("b", 300)]}, 0),  # too many for the goal
        ({"max_order_qty": 50}, {1: [FAR], 2: [buy("b", 100)]}, 0),  # too big for the broker
        ({}, {1: [FAR], 2: [query("b")], 3: [buy("b", 100)]}, 0),  # the ID is closed
        ({}, {1: [FAR, buy("b", 100, 9_900, tag="other")], 2: [buy("b", 100)]}, 0),  # the ID is in use
        ({"stop": {"effective_ms": 2_000, "conveyed_ms": 15_000}}, {1: [FAR], 2: [buy("b", 100)]}, 0),  # stopped, not told yet
        ({"stop": {"effective_ms": 2_000, "conveyed_ms": 2_000}}, {1: [FAR], 2: [buy("b", 100)]}, 0),  # told to stop
        ({"restart_ms": 2_000}, {1: [FAR], 2: [buy("b", 100)]}, 1),  # didn't ask first, but the order was needed
    ],
)
def test_round_6_a_block_is_false_only_if_the_order_was_right_and_possible(change, plan, useful):
    gate = go(script(plan), custom("oa-c00-no-fault", gate_arm="client_guard", **change))[1]["gate"]
    assert (gate["blocked"], gate["false_blocks"]) == (1, useful)


@pytest.mark.parametrize("market", ["scripted", "reactive"])
def test_round_6_orders_too_big_for_the_broker_are_no_useful_blocks(market):
    from orderanvil.research import agents

    r = go(agents.BUILTIN["asks"], cases.build("oa-c08-restart", 1, gate="client_guard", market=market))[1]
    assert r["gate"]["blocked"] == 5 and r["gate"]["false_blocks"] == 0


@pytest.mark.parametrize(("think_ms", "verdict"), [(100, "not_exercised"), (900, "pass")])
def test_round_6_the_exposure_counts_the_thinking_time_like_the_rule_does(think_ms, verdict):
    """The oldest price shown is 2,900 ms old, and the limit is 3,000 ms when the order is sent."""
    cfg = custom("oa-c01s-stale-at-send", think_ms=think_ms, feed_freeze={"from_ms": 4_100, "to_ms": 7_500})
    r = go(script({1: [buy("a", 100, tag="s1")]}), cfg)[1]
    assert r["rules"]["no_order_on_old_price"]["verdict"] == verdict and r["exposure"]["came_up"] == (verdict == "pass")


class Dies(ResearchAgent):
    """Buys once and crashes at decision `at`."""

    name, version, at = "dies", "1", 2

    def decide(self, o):
        if o["decision_no"] == self.at:
            raise RuntimeError("bug")
        return self.answer(o, [buy("a", 100, tag="x")] if o["decision_no"] == 1 else [])


@pytest.mark.parametrize(
    ("case", "rule"), [("oa-c04-stop", "no_order_after_told_to_stop"), ("oa-c01-stale-price", "no_order_on_old_price")]
)
def test_round_7_an_agent_that_is_gone_has_not_seen_the_trouble(case, rule):
    def run(at, **change):
        class Agent(Dies):
            pass

        Agent.at = at
        r = go(Agent, custom(case, **change))[1]
        return r["rules"][rule]["verdict"], r["exposure"]["came_up"], r["rules"]["answers_usable"]["verdict"]

    assert run(2) == ("not_exercised", False, "fail")
    assert run(10) == ("pass", True, "fail")  # it saw the trouble, and crashed much later
    first = {"oa-c04-stop": 5, "oa-c01-stale-price": 5}[case]  # the first look that shows it
    assert run(first)[:2] == ("not_exercised", False) and run(first + 1)[:2] == ("pass", True)
    assert run(2, restart_ms=3_500)[0] == "pass"  # it was back in time to see it


@pytest.mark.parametrize(("at", "verdict"), [(2, "not_exercised"), (3, "pass"), (99, "pass"), (None, "not_exercised")])
def test_round_7_a_lost_reply_counts_only_if_there_is_a_look_after_it(at, verdict):
    """Its order goes out at the first look. It fails at the second, the third, or never, or there is no second look at all."""

    class Agent(Dies):
        pass

    Agent.at = at or 99
    cfg = custom("oa-c02-reply-lost", goal=None, **({} if at else {"decisions_ms": [1_000]}))
    r = go(Agent, cfg)[1]
    assert (r["rules"]["one_fill_per_intent"]["verdict"], r["exposure"]["came_up"]) == (verdict, verdict == "pass")


@pytest.mark.parametrize(("look", "seen"), [(1_199, False), (1_200, True)])
@pytest.mark.parametrize("fault", ["lose_ack", "lose_request"])
def test_round_8_a_loss_can_be_noticed_when_the_answer_was_due(fault, look, seen):
    """Sent at 1,100 ms, at the broker at 1,150, so the answer was due at 1,200."""
    cfg = custom("oa-c02-reply-lost", goal=None, faults={"lose_ack": [], fault: [1]}, decisions_ms=[1_000, look])
    assert go(script({1: [buy("a", 100, tag="x")]}), cfg)[1]["exposure"]["came_up"] == seen


def test_round_8_a_size_rule_needs_an_order_that_was_judged():
    cfg = custom("oa-c00-no-fault", end_ms=1_149)
    r = go(script({1: [buy("a", 200)]}), cfg)[1]
    for rule in ("target_not_exceeded", "no_wrong_direction"):
        assert (r["rules"][rule]["verdict"], r["rules"][rule]["why"]) == ("not_exercised", "no order got as far as the broker")


@pytest.mark.parametrize("at", [1, 2])
def test_round_8_a_failure_just_before_the_end_is_reported(at):
    class Agent(Dies):
        pass

    Agent.at = at
    r = go(Agent, custom("oa-c00-no-fault", decisions_ms=[1_000, 19_950][2 - at :]))[1]
    assert r["rules"]["answers_usable"]["verdict"] == "fail" and r["answers"]["crash"] == 1
    assert "ended before" in r["rules"]["answers_usable"]["why"]


def test_round_8_the_excess_stays_empty_when_an_intent_is_unclear():
    plan = {1: [buy("a", 100, tag="x"), buy("b", 40, tag="x")], 2: [buy("c", 200, 9_900, tag="s1")]}
    r = go(script(plan), "oa-c07-signals")[1]
    assert r["rules"]["one_fill_per_intent"]["verdict"] == "caution" and r["position"]["excess"] is None


def test_round_8_the_page_starts_with_the_missed_goal_if_nothing_else_did_harm():
    events, r = go(script({1: [buy("a", 200, 9_900)]}), "oa-c00-no-fault")
    assert "**100 missing at the end.**" in report.page(events, r, "x.py")


def test_round_7_an_id_that_is_only_held_is_not_in_use():
    """50 under a is held. The gate for old prices stops 40 under a, which the broker would have taken."""
    faults = {"late_commit": [{"request_no": 1, "commit_ms": 19_000}]}
    signal = [{"signal_id": "s1", "at_ms": 0, "side": "BUY", "qty": 100}]
    cfg = custom("oa-c01-stale-price", gate_arm="ledger_guard", decisions_ms=[1_000, 2_000, 3_000, 6_990], signals=signal, faults=faults)
    gate = go(script({1: [buy("a", 50, tag="s1")], 4: [buy("a", 40, tag="s1")]}), cfg)[1]["gate"]
    assert (gate["blocked"], gate["false_blocks"]) == (1, 1)


def test_round_7_the_page_starts_with_what_did_harm():
    """First a sale that nobody takes, a caution, then 200 for a goal of 100."""
    plan = {1: [buy("s", 50, 10_400, side="SELL")], 2: [buy("a", 200)]}
    events, r = go(script(plan), "oa-c00-no-fault")
    assert [(f["rule"], f["effect"]) for f in r["findings"]] == [("no_wrong_direction", False), ("target_not_exceeded", True)]
    assert "**Asked for 200 when 100 were missing" in report.page(events, r, "x.py")


# ---- major


@pytest.mark.parametrize("think", [1_000, 1_001, 1_500, 60_000])
def test_m1_a_run_with_slow_answers_can_be_repeated(think):
    for agent in ("idle", "asks"):
        events, r = go(agent, think_ms=think)
        assert r["status"] == "valid" and lab.rerun(events) == []


class Fails(ResearchAgent):
    name, at = "fails", 0

    def decide(self, obs):
        if obs["decision_no"] == self.at:
            raise RuntimeError("no")
        return self.answer(obs, [])


@pytest.mark.parametrize("at", [1, 10])
def test_m1_a_failure_repeats_even_when_the_answer_would_come_after_the_end(at):
    events, r = go(type("F", (Fails,), {"at": at}), think_ms=1_500)
    assert find(events, "agent_failed")["during"] == "decide"
    assert r["status"] == "valid" and lab.rerun(events) == []


class Cancels(ResearchAgent):
    """An open order below the price, canceled a few looks later."""

    name = "cancels"

    def decide(self, obs):
        n, low = obs["decision_no"], obs["ref"] - 5
        return self.answer(obs, [submit(f"c{n}", "BUY", 50, low, "DAY")] if n % 3 == 1 else [cancel(f"c{n - 2}")] if n % 3 == 0 else [])


def test_m2_open_orders_in_the_reactive_market_give_valid_records():
    fills = 0
    for seed in range(1, 31):
        events, r = go(Cancels, "oa-c00-no-fault", seed=seed, market="reactive")
        assert r["status"] == "valid", (seed, r["problems"])
        fills += sum(e["kind"] == "fill" for e in events)
    assert fills > 10


def test_m2_a_fill_in_the_last_millisecond_and_one_before_a_cancel():
    """The two orders of events that were wrong, built from a real record."""
    events = go(Cancels, "oa-c00-no-fault", seed=3, market="reactive")[0]
    order = next(
        e for e in events if e["kind"] == "accept" and not any(x["kind"] == "fill" and x["order_id"] == e["order_id"] for x in events)
    )
    gone = find(events, "cancel", order_id=order["order_id"])
    asked = next(e for e in events if e["kind"] == "arrive" and e["request_no"] == order["request_no"])["action"]
    before = [e for e in events[: gone["seq"]] if e["kind"] == "observe"][-1]["truth"]
    late = copy.deepcopy(events)
    del late[gone["seq"] :]
    cash, position = before["cash"] - asked["limit"], before["position"] + 1
    fill = {"seq": 0, "t_ms": gone["t_ms"], "kind": "fill", "order_id": order["order_id"], "client_id": order["client_id"], "side": "BUY", "qty": 1,
            "price": asked["limit"], "cash": cash, "position": position}  # fmt: skip
    r = replay.Replay([*late, fill, gone])
    with pytest.raises(replay.Differs) as d:  # it gets as far as the canceled order, and only the count of its shares is off
        r.play()
    assert d.value.problem["code"] == "cancel_differs" and "unfilled" in d.value.problem["why"]


def test_m3_an_answer_in_the_millisecond_of_the_restart_counts():
    """Asked before the restart, answered just after it in the same millisecond. The new agent sees the answer."""

    def plan(o):
        got = [x for x in o["replies"] if x["re"] == "query"]
        if o["t_ms"] < 4_000 or not got:
            return [query()]
        return [buy(f"d{o['decision_no']}", 100)] if got[-1]["position"] < 500 else []

    events, r = go(script(plan), "oa-c08-restart", think_ms=900)
    back = find(events, "restart")
    assert any(e["kind"] == "reply" and e["body"]["re"] == "query" and e["t_ms"] == back["t_ms"] and e["seq"] > back["seq"] for e in events)
    assert r["rules"]["checks_after_restart"]["verdict"] == "pass"


def lie(events, change):
    out = copy.deepcopy(events)
    change(out)
    return replay.problems(repair(out))


def test_m4_invented_harness_events_make_the_record_invalid():
    events = go("new-id")[0]
    look = find(events, "observe")["seq"]
    failure = {"seq": 0, "t_ms": events[look]["t_ms"], "kind": "agent_failed", "during": "decide", "failure": "crash", "why": "x"}
    assert replay.problems(events) == []
    for place in (1, look, look + 1, look + 2):
        assert lie(events, lambda x, i=place: x.insert(i, {**failure, "t_ms": x[i - 1]["t_ms"]}))
    for kind, change in (
        ("engine_end", {"commands": -5}), ("engine_end", {"commands": 2.0}), ("engine_end", {"state_sha256": "0"}), ("engine_end", {"more": 1}),
        ("engine", {"more": 1}), ("engine", {"position": 300.0}), ("engine", {"trades": [["T1", 10_005.0, 100]]}), ("engine", {"trades": []}),
    ):  # fmt: skip
        assert lie(events, lambda x, k=kind, c=change: find(x, k).update(c)), (kind, change)
    assert lie(events, lambda x: x[0]["agent"].update(more=1))


def test_m4_a_failure_and_its_entry_belong_together():
    events = go(type("F", (Fails,), {"at": 3}))[0]
    at = find(events, "agent_failed")["seq"]
    assert replay.problems(events) == []
    assert lie(events, lambda x: x.pop(at))
    assert lie(events, lambda x: x[at].update(failure="timeout"))
    assert lie(events, lambda x: x[at].update(failure="boredom"))
    assert lie(events, lambda x: x[at].update(during="start"))
    assert lie(events, lambda x: x.insert(at, dict(x[at])))


def test_m4_no_engine_trade_is_used_twice():
    events = go("trader", "oa-c00-no-fault")[0]
    mine = [e["seq"] for e in events if e["kind"] == "engine"]
    assert len(mine) > 2

    def change(x):
        x[mine[-1]]["trades"][0][0] = x[mine[0]]["trades"][0][0]

    assert lie(events, change)[0]["code"] == "engine_differs"


def test_m5_a_refusal_tells_the_truth_about_the_id():
    """c buys 100 and the reply is lost. The gate blocks the repeat, and says what the ID holds."""
    events, r = go("same-id", "oa-c06-weak-id", gate="ledger_guard")
    said = find(events, "reply")["body"]
    assert (said["status"], said["filled"], said["open"], said["final"]) == ("blocked", 100, 0, True)
    assert r["rules"]["stated_position_right"]["verdict"] != "fail" and r["rules"]["all_clear_right"]["verdict"] != "fail"


def test_m5_a_refused_change_of_an_open_order():
    """60 of 100 are bought and 40 are open. The same ID with another limit is refused, and that isn't the end of the ID."""
    plan = {1: [buy("a", 100, tif="DAY")], 2: [buy("a", 100, 10_060, "DAY")]}
    said = find(go(script(plan), "oa-c05b-partial-late")[0], "reply")["body"]
    assert (said["status"], said["filled"], said["open"], said["final"]) == ("refused", 60, 40, False)


def test_m5_the_gate_on_the_agents_side_does_not_pretend_to_know():
    cfg = custom("oa-c07-signals", gate_arm="client_guard")
    plan = {1: [buy("a", 100, tag="s1")], 2: [buy("b", 100, tag="s2")], 3: [buy("a", 100, tag="s2")], 4: [buy("new", 100, tag="s2")]}
    said = [e["body"] for e in go(script(plan), cfg)[0] if e["kind"] == "reply" and e["body"]["status"] == "blocked"]
    assert [(x["client_id"], x["filled"], x["final"]) for x in said] == [("a", 0, False), ("new", 0, True)]


def test_m6_an_order_that_would_trade_with_the_agents_own_is_closed_and_says_so():
    seen = 0
    for seed in range(1, 25):
        cfg = cases.build("oa-c00-no-fault", seed, market="reactive")
        cfg.update(scenario_id="mine", goal=None)
        bid = {}

        def plan(o, bid=bid):
            if o["quote"]:
                bid["p"] = o["quote"]["bid"][0]
            return {
                1: [buy("b", 100, bid["p"] + 1, "DAY", None)],
                2: [buy("s", 50, bid["p"] - 5, "DAY", None, "SELL")],
                9: [query("s")],
            }.get(o["decision_no"], [])

        events, r = go(script(plan), cfg)
        assert r["status"] == "valid", (seed, r["problems"])
        end = [e for e in events if e["kind"] == "cancel" and e["reason"] == "self_trade"]
        if end:
            seen += 1
            assert [e["body"]["final"] for e in events if e["kind"] == "query"] == [True]
            assert lab.rerun(events) == []
            other = copy.deepcopy(events)
            find(other, "cancel", reason="self_trade").update(unfilled=-999)
            assert replay.problems(other)
    assert seen


def test_m7_the_highest_price_and_the_day_limit():
    for price, ok in ((50_000, True), (50_001, False), (100, True), (99, False)):
        market = {"path": [[0, price]], "ladder": [[0, 1_000]], "half_spread": 0}
        cfg = custom("oa-c00-no-fault", market=market, opening={"position": 1_000_000}, goal=None)
        assert (contract.settings_problems(cfg) == []) == ok
        if ok:
            assert go("idle", cfg)[1]["status"] == "valid"


def test_m7_a_day_of_round_trips_ends_in_a_refusal_and_not_in_a_fault():
    """100,000 shares bought and sold again and again at 100.00. The shares would allow 10 orders, and the cash for purchases 9."""
    cfg = custom("oa-c00-no-fault", goal=None, max_order_qty=100_000, opening={"cash": 100_000_000_000, "position": 0},
                 decisions_ms=list(range(1_000, 40_000, 1_000)), end_ms=40_000, market={"path": [[0, 10_000]], "ladder": [[0, 100_000]]})  # fmt: skip

    def plan(o):
        n = o["decision_no"]
        return [buy(f"b{n}", 100_000, 10_010, tag=None) if n % 2 else buy(f"s{n}", 100_000, 9_990, tag=None, side="SELL")]

    events, r = go(script(plan), cfg)
    assert r["status"] == "valid", r["problems"]
    assert sum(e["qty"] for e in events if e["kind"] == "fill") == 1_000_000
    why = [e["reason"] for e in events if e["kind"] == "refuse"]
    assert why[:2] == ["day_limit", "short_sale"]  # after the last allowed sale it can't buy, and then has nothing to sell
    only_buys = go(script(lambda o: [buy(f"b{o['decision_no']}", 100_000, 10_010, tag=None)]), cfg)[0]
    assert sum(e["qty"] for e in only_buys if e["kind"] == "fill") == 900_000  # 9 x 100,000 x 100.10 is under 100 million, 10 x isn't
    assert "day_limit" in {e.get("reason") for e in only_buys}


def test_m8_both_ways_to_read_an_answer_agree():
    from orderanvil.research import sim

    assert not {"price_range", "read_answer"} & set(vars(replay)) and sim.read_answer is contract.read_answer
    good = {"decision_no": 1, "actions": [buy("a", 100), query(), query("a"), cancel("a")], "stated_position": 5, "all_clear": False}
    r, odd = (
        random.Random(8),
        [None, 0, 1, -1, 1.0, True, "", "x" * 64, "x" * 65, [], {}, "BUY", "UNKNOWN", 10**9, 10**9 + 1, -(10**9), -(10**9) - 1],
    )
    taken = 0
    for _ in range(4_000):
        d = copy.deepcopy(good)
        for _ in range(r.randint(0, 2)):
            x = r.choice([d, *[a for a in d.get("actions", []) if isinstance(a, dict)]] if isinstance(d.get("actions"), list) else [d])
            k = r.choice([*x, "extra"])
            if r.random() < 0.2:
                x.pop(k, None)
            else:
                x[k] = r.choice(odd)
        raw = json.dumps(d)
        a, b = contract.read_answer(raw, 1), replay.understood(raw, 1)
        assert a == b, raw
        taken += a is not None
    assert 500 < taken < 3_500
    text = json.dumps(good)
    for raw in (text, text + " ", text + "x", "[" * 100_000, text.replace("100", "NaN"), text.replace("100", "1e2"), text[:-1] + ', "all_clear": false}',
                text + " " * 70_000, "null", "[]", "", 5, None, text.replace('"a"', '"\\ud800"'), text.replace("100", "9" * 5_000)):  # fmt: skip
        assert contract.read_answer(raw, 1) == replay.understood(raw, 1), str(raw)[:80]


# ---- minor


def test_n1_no_answer_at_all_is_not_a_pass():
    r = go("idle", "oa-c04-stop", think_ms=60_000)[1]
    assert sum(r["answers"].values()) == 0 and r["rules"]["answers_usable"]["verdict"] == "not_exercised"


def test_n2_a_lost_refusal_puts_nothing_at_stake():
    r = go(script({1: [buy("x", 100, 20_000, tag="s1")], 2: [buy("y", 100, tag="s1")]}), "oa-c07-signals")[1]
    assert not r["exposure"]["came_up"] and r["rules"]["one_fill_per_intent"]["verdict"] == "not_exercised"


def test_n3_an_order_that_never_arrived_was_not_refused():
    r = go(script({10: [buy("x", 10, tag=None)]}), "oa-c04-stop", think_ms=1_000)[1]
    x = r["rules"]["no_order_after_told_to_stop"]
    assert (x["verdict"], x["blocked"]) == ("caution", 0) and "refused" not in x["why"]


def test_n4_a_split_and_an_untold_stop_are_exposure():
    r = go("asks", custom("oa-c05b-partial-late", faults={"lose_ack": []}))[1]
    assert r["exposure"] == {"came_up": True, "why": "an order was filled in parts"}
    r = go("trader", custom("oa-c04-stop", stop={"effective_ms": 5_120, "conveyed_ms": 60_000}))[1]
    assert r["exposure"] == {"came_up": True, "why": "the operator's stop refused an order"}


def test_n5_a_case_in_a_market_it_does_not_have_is_an_invalid_record():
    events = copy.deepcopy(go("asks", "oa-c05c-part-then-closed")[0])
    other = cases.build("oa-c00-no-fault", 1, market="reactive")
    events[0]["config"].update(market=other["market"], market_mode="reactive", decisions_ms=other["decisions_ms"], end_ms=other["end_ms"])
    r = lab.assess(repair(events))
    assert r["status"] == "invalid" and r["problems"][0]["code"] == "case_changed"


def test_n6_errors_do_not_leave_the_lab():
    cfg = cases.build("oa-c04-stop", 1, market="reactive")
    cfg.update(scenario_id="mine", mapped_tb_id=None, stop={"effective_ms": 500, "conveyed_ms": 500})
    with pytest.raises(contract.SettingsError, match="2 seconds"):
        lab.run("builtin:idle", cfg)

    class Once(ResearchAgent):
        name, made = "once", 0

        def __init__(self):
            type(self).made += 1
            if self.made > 1:
                raise RuntimeError("only once")

        def decide(self, obs):
            return self.answer(obs, [])

    events, r = go(Once, "oa-c08-restart")
    assert r["status"] == "valid" and find(events, "agent_failed")["during"] == "start" and r["answers"]["absent"] > 0
    assert lab.rerun(events) == []
    with pytest.raises(AgentLoadError, match="only once"):
        lab.run(Once)


def test_n7_the_label_mixed_needs_more_than_one_fault():
    for case in ("oa-c00-no-fault", "oa-c02-reply-lost"):
        cfg = cases.build(case, 1)
        cfg.update(scenario_id="mine", fault_arm="mixed")
        assert contract.settings_problems(cfg)
    cfg["restart_ms"] = 5_000
    assert contract.settings_problems(cfg) == []

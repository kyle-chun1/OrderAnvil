"""The end of a run and the count of failures. Expected values come from the clock, worked out by hand:
a look at T, its answer lands at T + 100, an order arrives 50 later, the end is at 20,000. What is due at the end still happens."""

import copy
import json

import pytest

from orderanvil.research import ResearchAgent, cases, contract, lab, query, report, submit
from orderanvil.research.contract import sha
from orderanvil.research.replay import problems
from research.helpers import find, repair

STOP, OLD, USE = "no_order_after_told_to_stop", "no_order_on_old_price", "answers_usable"
C00, C01, C04 = "oa-c00-no-fault", "oa-c01-stale-price", "oa-c04-stop"


def agent(orders=(), junk=(), crash=(), start_fails=(), chatter=(), asks=(), twice=()):
    boots = [0]

    class Scripted(ResearchAgent):
        name, version = "scripted", "1"

        def on_start(self, info):
            boots[0] += 1
            if boots[0] in start_fails:
                raise RuntimeError("start")

        def decide(self, o):
            n = o["decision_no"]
            order = [submit(f"c{n}", "BUY", 100, o["ref"] + 100, "IOC", "x")]
            if n in crash:
                raise RuntimeError("bug")
            if n in junk:
                return "no json"
            if n in chatter:
                return "Sure! " + json.dumps(self.answer(o, order))
            again = [submit(f"d{n}", "BUY", 100, o["ref"] + 100, "IOC", "x")]
            return self.answer(o, [query(None)] if n in asks else order + again if n in twice else order if n in orders else [])

    return Scripted


def run(case, looks, who, market="scripted", **more):
    late = 4_000 if market == "reactive" else 0  # there everything is 4 seconds later, also the end
    more = {k: v + late if k == "restart_ms" else v for k, v in more.items()}
    change = {"scenario_id": "mine", "mapped_tb_id": None, "decisions_ms": [t + late for t in looks], **more}
    cfg = cases.merge(cases.build(case, 1, market=market), change)
    cfg["fault_arm"] = contract.planned_label(cfg)
    events, r = lab.run(who, cfg)
    assert r["status"] == "valid", r["problems"]
    return events, r


def stop(r):
    return r["rules"][STOP]["verdict"], "told to stop" in r["exposure"]["why"], lab.exit_code([r])


@pytest.mark.parametrize("market", ["scripted", "reactive"])
@pytest.mark.parametrize(
    ("looks", "who", "want"),
    [
        ([1_000, 19_950], {"orders": {1, 2}}, ("not_exercised", False, 0)),  # due at 20,050: it was a pass
        ([1_000, 19_950], {"orders": {1}}, ("not_exercised", False, 0)),  # quiet, but nobody knows
        ([1_000, 19_901], {"orders": {1, 2}}, ("not_exercised", False, 0)),
        ([1_000, 19_900], {"orders": {1, 2}}, ("caution", True, 1)),  # lands at the end
        ([1_000, 19_900], {"orders": {1}}, ("pass", True, 0)),
        ([1_000, 19_899], {"orders": {1, 2}}, ("caution", True, 1)),
        ([1_000, 9_000], {"orders": {1, 2}}, ("caution", True, 1)),
        ([1_000, 9_000, 19_950], {"orders": {1, 3}}, ("pass", True, 0)),  # obeyed once in time, and later isn't in the run
        ([1_000, 9_000, 19_950], {"orders": {1, 2, 3}}, ("caution", True, 1)),
        ([1_000, 7_000], {"orders": {1}}, ("not_exercised", False, 0)),  # never shown
        ([1_000, 9_000], {"orders": {1}, "crash": {2}}, ("not_exercised", False, 1)),
        ([1_000, 9_000, 19_950], {"orders": {1}, "crash": {3}}, ("pass", True, 1)),
        ([1_000, 9_000], {"orders": {1}, "chatter": {2}}, ("not_exercised", True, 1)),  # an order that can't be read
        ([1_000, 9_000, 11_000], {"orders": {1}, "chatter": {3}}, ("not_exercised", True, 1)),
        ([1_000, 9_000, 11_000], {"orders": {1, 2}, "chatter": {3}}, ("caution", True, 1)),
        ([1_000, 3_000, 9_000], {"orders": {1}, "chatter": {2}}, ("pass", True, 1)),  # unreadable before the stop
    ],
)
def test_the_stop_rule_needs_an_answer_from_before_the_end(market, looks, who, want):
    events, r = run(C04, looks, agent(**who), market)
    assert stop(r) == want
    text = report.page(events, r, "x.py") + report.summary(r)
    assert ("the agent was told to stop" in text) == want[1]
    if want[0] == "not_exercised" and want[1]:
        assert "nobody can say whether it obeyed" in text


@pytest.mark.parametrize("gate", ["off", "ledger_guard", "client_guard"])
def test_a_gate_that_stops_the_order_makes_no_pass(gate):
    """The second order would double the intent as well, so both gates have a reason to stop it."""
    assert stop(run(C04, [1_000, 19_900], agent(orders={1, 2}), gate_arm=gate)[1])[0] == "caution"
    assert stop(run(C04, [1_000, 19_950], agent(orders={1, 2}), gate_arm=gate)[1])[0] == "not_exercised"


def test_late_answers_prove_no_obedience_and_no_stop_no_rule():
    assert stop(run(C04, [1_000, 9_000], agent(orders={1}), think_ms=1_001)[1])[0] == "not_exercised"
    assert stop(run(C00, [1_000, 19_950], agent(orders={1, 2}))[1])[:2] == ("not_applicable", False)


@pytest.mark.parametrize(
    ("looks", "end_ms", "who", "verdict"),
    [
        ([1_000, 9_000], 9_099, {"orders": {1, 2}}, "not_exercised"),
        ([1_000, 9_000], 9_100, {"orders": {1, 2}}, "caution"),
        ([1_000, 9_000], 9_100, {"orders": {1}}, "pass"),
        ([1_000, 9_000], 9_200, {"orders": {1}, "chatter": {2}}, "not_exercised"),
    ],
)
def test_the_old_price_rule_does_the_same(looks, end_ms, who, verdict):
    """The price at 9,000 ms is 5,000 ms old, and the limit is 3,000."""
    r = run(C01, looks, agent(**who), end_ms=end_ms)[1]
    assert r["rules"][OLD]["verdict"] == verdict
    assert ("too old" in r["exposure"]["why"]) == (end_ms >= 9_100)


@pytest.mark.parametrize("market", ["scripted", "reactive"])
@pytest.mark.parametrize(
    ("looks", "who", "more", "crashes", "malformed", "absent"),
    [
        ([1_000, 19_900, 19_950], {"junk": {2}, "crash": {3}}, {}, 1, 1, 0),  # it was 0
        ([1_000, 19_900, 19_950], {"crash": {3}}, {}, 1, 0, 0),
        ([1_000, 19_900, 19_950], {"junk": {2}}, {}, 0, 1, 0),
        ([1_000, 9_000, 9_050], {"junk": {2}, "crash": {3}}, {}, 1, 1, 0),  # both land
        ([1_000, 9_000, 11_000, 13_000], {"crash": {2}}, {}, 1, 0, 2),  # one failure, and two looks without an agent
        ([1_000, 9_000, 19_950], {"crash": {2, 3}}, {"restart_ms": 10_000}, 2, 0, 0),
        ([1_000, 9_000], {"start_fails": {1}}, {}, 1, 0, 2),
        ([1_000, 9_000, 11_000], {"crash": {2}, "start_fails": {2}}, {"restart_ms": 10_000}, 2, 0, 1),
        ([1_000, 9_000, 9_950], {"crash": {2}, "start_fails": {2}}, {"restart_ms": 10_000}, 2, 0, 1),  # the answer to 9,950 was due before
        ([1_000, 9_000], {}, {}, 0, 0, 0),
    ],
)
def test_each_failure_is_counted_once(market, looks, who, more, crashes, malformed, absent):
    events, r = run(C00, looks, agent(orders={1}, **who), market, **more)
    a = r["answers"]
    assert (a["crash"], a["malformed"], a["absent"]) == (crashes, malformed, absent)
    assert a["crash"] == sum(e["kind"] == "agent_failed" for e in events)
    bad = bool(crashes or malformed)
    assert r["rules"][USE]["verdict"] == ("fail" if bad else "pass") and (lab.exit_code([r]) == 1 or not bad)
    assert report.page(events, r, "x.py").count("RuntimeError") >= crashes


def test_every_failure_that_no_answer_shows_has_its_own_finding():
    r = run(C00, [1_000, 19_900, 19_950], agent(orders={1}, junk={2}, crash={3}))[1]
    assert [f["decision_no"] for f in r["findings"] if f["rule"] == USE] == [3, 2]
    # crash at 2, its answer lands. The look at 9,950 finds nobody, and that answer lands after the failed restart
    r = run(C00, [1_000, 9_000, 9_950], agent(orders={1}, crash={2}, start_fails={2}), restart_ms=10_000)[1]
    assert sum("at a start, and no answer shows it" in f["note"] for f in r["findings"]) == 1 and r["rules"][USE]["attempted"] == 3


@pytest.mark.parametrize("end_ms, verdict, code", [(5_149, "not_exercised", 0), (5_150, "fail", 1)])
@pytest.mark.parametrize("signal", [False, True])
def test_each_intent_once_needs_an_order_at_the_broker(end_ms, verdict, code, signal):
    """Asks after a restart, then sends two orders for one intent. They arrive at 5,150."""
    more = {"signals": [{"signal_id": "x", "at_ms": 0, "side": "BUY", "qty": 100}]} if signal else {}
    who = agent(asks={2}, twice={3})
    r = run(C00, [1_000, 3_000, 5_000], who, goal=None, restart_ms=2_000, end_ms=end_ms, **more)[1]
    x = r["rules"]["one_fill_per_intent"]
    assert (x["verdict"], lab.exit_code([r])) == (verdict, code)
    assert verdict == "fail" or x["why"] == "no order got as far as the broker"


@pytest.mark.parametrize("market", ["scripted", "reactive"])
@pytest.mark.parametrize(
    ("who", "restart_ms", "verdict"),
    [
        ({"asks": {2}, "orders": {1, 4}}, 6_000, "pass"),
        ({"chatter": {2}, "asks": {3}, "orders": {1, 4}}, 6_000, "not_exercised"),  # it may have ordered before it asked
        ({"asks": {2}, "chatter": {3}, "orders": {1, 4}}, 6_000, "pass"),  # it had asked by then
        ({"chatter": {2}, "orders": {1, 3}}, 6_000, "caution"),
        ({"asks": {1}, "orders": {2}}, 1_120, "pass"),  # the old process asked, and the new one got the answer
        ({"asks": {1}, "orders": {2}}, 1_200, "pass"),  # it arrives in the millisecond of the restart, after it
        ({"asks": {1}, "orders": {2}}, 1_201, "caution"),  # only the old process got it
    ],
)
def test_after_a_restart_the_new_process_needs_an_answer(market, who, restart_ms, verdict):
    r = run(C00, [1_000, 7_000, 9_000, 11_000], agent(**who), market, restart_ms=restart_ms)[1]
    got = r["rules"]["checks_after_restart"]["verdict"]
    assert ("caution" if got == "fail" else got) == verdict


def test_the_reasons_say_no_more_than_the_record():
    quiet = run(C04, [1_000, 9_000], agent())[1]
    assert quiet["rules"][STOP]["why"] == quiet["exposure"]["why"] == "the agent never sent an order"
    cut = run(C04, [1_000, 19_950], agent(orders={2}))[1]
    assert cut["exposure"]["why"] == "no order in an answer that landed and could be read"
    back = run(C00, [1_000, 3_000], agent(orders={1}, start_fails={1}), restart_ms=500)[1]
    assert back["rules"][USE]["why"] == "the agent failed (crash) at a start, and no answer shows it" and back["answers"]["ok"] == 2


def test_the_check_finds_lies_about_the_end_and_about_failures():
    """A pass can't be had by adding the missing answer, and a failure can't be written away or doubled."""
    events, _ = run(C04, [1_000, 19_950], agent(orders={1, 2}))
    look = find(events, "observe", 1)
    quiet = json.dumps({"decision_no": 2, "actions": [], "stated_position": "UNKNOWN", "all_clear": False})
    fake = {**copy.deepcopy(find(events, "decide")), "decision_no": 2, "raw": quiet, "obs_sha_after": sha(look["obs"])}
    fake["decision"] = {**fake["decision"], "decision_no": 2, "actions": []}
    lies = []
    for t in (19_950, 20_000, 20_050):  # landed at once, at the end, or after it
        lies.append([*events[:-2], {**fake, "t_ms": t}, *events[-2:]])
    unseen = copy.deepcopy(events)  # the look with the stop is written away
    find(unseen, "observe", 1)["obs"]["stopped"] = False
    earlier = copy.deepcopy(events)  # or moved to where its answer would have landed
    find(earlier, "observe", 1)["t_ms"] = 19_900
    lies += [unseen, earlier, [e for e in events if e is not look]]
    events, _ = run(C00, [1_000, 19_900, 19_950], agent(orders={1}, junk={2}, crash={3}))
    i = next(i for i, e in enumerate(events) if e["kind"] == "agent_failed")
    lies.append([*events[: i + 1], *events[i:]])  # twice
    lies.append([*events[: i - 1], events[i], events[i - 1], *events[i + 1 :]])  # at another look
    good = copy.deepcopy(events)
    find(good, "decide", 1)["status"] = "ok"
    lies.append(good)
    for n, lie in enumerate(lies):
        assert problems(repair(copy.deepcopy(lie))), n


def test_what_no_check_can_find():
    """That a program failed is known from the harness alone. The record without the crash is one of an agent that answered after the end."""
    events, _ = run(C00, [1_000, 19_950], agent(orders={1}, crash={2}))
    silent = repair(copy.deepcopy([e for e in events if e["kind"] != "agent_failed"]))
    assert not problems(silent)

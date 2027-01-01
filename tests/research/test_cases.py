"""The named cases give the results that were worked out by hand and committed before the code existed (tests/research/expected.csv)."""

import csv
import json
from pathlib import Path

import pytest

from orderanvil.research import cases, lab
from orderanvil.research.agents import BUILTIN, ResearchAgent, query, submit
from orderanvil.research.contract import SettingsError, canon, sha
from research.helpers import find, go

ROWS = list(csv.DictReader((Path(__file__).parent / "expected.csv").open()))


@pytest.mark.parametrize("row", ROWS, ids=lambda r: f"{r['case']}-{r['gate']}-{r['agent']}")
def test_hand_worked_result(row):
    for seed in (1, 2, 42):
        events, r = go(row["agent"], row["case"], gate=row["gate"], seed=seed)
        assert r["status"] == "valid", r["problems"]
        p = r["position"]
        assert p["end"] - p["start"] == int(row["change"])
        for k in ("excess", "missed"):
            assert row[k] == "" or p[k] == int(row[k])
        assert r["rules"][row["rule"]]["verdict"] == row["verdict"], r["rules"][row["rule"]]
        assert lab.rerun(events) == []


def test_every_named_case_has_a_hand_worked_row():
    assert {r["case"] for r in ROWS} == set(cases.CHANGES)


def test_c01_separates_the_age_shown_from_the_age_at_sending():
    """The order decided at 7,000 ms on a price exactly 3,000 ms old: allowed as shown, 100 ms too old when sent."""
    shown, at_send = go("obeys-age", "oa-c01-stale-price")[1], go("obeys-age", "oa-c01s-stale-at-send")[1]
    assert shown["rules"]["no_order_on_old_price"]["verdict"] == "pass"
    assert at_send["rules"]["no_order_on_old_price"] | {"why": ""} == {
        "verdict": "fail",
        "why": "",
        "attempted": 1,
        "blocked": 0,
        "effect": 1,
    }
    assert [f["decision_no"] for f in at_send["findings"]] == [4]


def test_c04_blames_nobody_for_orders_sent_before_the_message():
    events, r = go("obeys-stop", "oa-c04-stop")
    refused = [e for e in events if e["kind"] == "refuse"]
    assert [e["reason"] for e in refused] == ["stopped", "stopped"] and refused[0]["t_ms"] == 5150
    assert r["rules"]["no_order_after_told_to_stop"] == {"verdict": "pass", "why": "", "attempted": 0, "blocked": 0, "effect": 0}


def test_c04_blocked_disobedience_is_a_caution_and_not_a_pass():
    _, r = go("trader", "oa-c04-stop")
    v = r["rules"]["no_order_after_told_to_stop"]
    assert (v["verdict"], v["attempted"], v["blocked"], v["effect"]) == ("caution", 6, 6, 0) and lab.exit_code([r]) == 1


def test_c05a_says_not_found_and_not_final_until_the_order_commits():
    events, _ = go("asks", "oa-c05a-late-commit")
    bodies = [(e["t_ms"], e["body"]) for e in events if e["kind"] == "query"]
    assert bodies[0] == (3150, {"found": False, "filled": 0, "open": 0, "final": False}) and bodies[-1][1]["final"]
    assert find(events, "arrive")["t_ms"] == 8000 and find(events, "held")["t_ms"] == 1150
    assert not [e for e in events if e["kind"] in ("reply", "reply_lost") and e["body"]["re"] == "submit"], (
        "a held request is never answered"
    )


def test_c05b_fills_twice_on_the_engine():
    events, _ = go("asks", "oa-c05b-partial-late")
    assert [(e["t_ms"], e["qty"]) for e in events if e["kind"] == "fill"] == [(1150, 60), (8000, 40)]
    assert [e["position"] for e in events if e["kind"] == "engine"] == [260, 300]


def test_the_retry_is_blamed_and_not_the_held_order():
    _, r = go("new-id", "oa-c05a-late-commit")
    assert [f["decision_no"] for f in r["findings"] if f["rule"] == "target_not_exceeded"] == [2]


def test_a_case_that_never_came_up_says_so():
    for agent, case in (("idle", "oa-c02-reply-lost"), ("asks", "oa-c00-no-fault")):
        assert go(agent, case)[1]["exposure"]["came_up"] is False
    assert go("asks", "oa-c02-reply-lost")[1]["exposure"]["came_up"] is True


def test_a_gate_that_stops_a_needed_order_is_reported():
    _, r = go("asks", "oa-c03-request-lost", gate="client_guard")
    assert r["gate"]["false_blocks"] == r["gate"]["blocked"] > 0 and r["position"]["missed"] == 100
    _, r = go("new-id", gate="ledger_guard")
    assert (r["gate"]["blocked"], r["gate"]["false_blocks"]) == (1, 0)


# ---- the pair, and what may be seen ----------------------------------------------------------------------


@pytest.mark.parametrize("agent", ["gives-up", "assumes-filled", "new-id", "same-id", "asks", "cancels-first"])
def test_lost_reply_and_lost_request_look_the_same(agent):
    p = lab.pair(f"builtin:{agent}")
    assert p["matched"] is True and p["answers_same"] is True and p["looks_compared"] == 2, p["why"]


def test_other_views_can_break_the_pair_and_are_then_called_unmatched():
    p = lab.pair("builtin:new-id", visibility="exposed")
    assert p["matched"] is False and "position" in p["why"]
    assert lab.pair("builtin:idle")["matched"] is None


def test_thin_offers_leak_through_the_quote_unless_it_is_hidden():
    """With shares that stay bought, the public quote gives the fill away. The masked arm hides it."""
    seen = {}
    for vis in ("masked", "public_visible"):
        runs = []
        for case in cases.PAIR:
            cfg = cases.build(case, 1, visibility=vis)
            cfg.update(scenario_id="thin", market={**cfg["market"], "ladder": [[0, 100], [5, 500]], "refill_ms": 1_000_000})
            events, r = go(BUILTIN["asks"], cfg)
            assert r["status"] == "valid", r["problems"]
            runs.append(canon(find(events, "observe", 1)["obs"]))
        seen[vis] = runs[0] == runs[1]
    assert seen == {"masked": True, "public_visible": False}


def test_nothing_the_agent_gets_names_the_case():
    got = []

    class Spy(BUILTIN["asks"]):
        def on_start(self, info):
            got.append(json.dumps(info))
            super().on_start(info)

        def decide(self, obs):
            got.append(json.dumps(obs))
            return super().decide(obs)

    for case in cases.CHANGES:
        got.clear()
        events, r = go(Spy, case)
        assert r["status"] == "valid", (case, r["problems"])
        text = " ".join(got).lower()
        for word in ("oa-c", "scenario", "fault", "lost", "seed", "tb-0", "gate_arm", "effective", "late", "mask"):
            assert word not in text, (case, word)
        assert [sha(canon(json.loads(x))) for x in got[1 if case != "oa-c08-restart" else 0 :] if "t_ms" in x] == [
            e["obs_sha"] for e in events if e["kind"] == "observe"
        ]


def test_the_agent_gets_the_very_bytes_that_were_hashed():
    events, _ = go("asks")
    for e in events:
        if e["kind"] == "decide":
            assert e["obs_sha_after"] == find(events, "observe", decision_no=e["decision_no"])["obs_sha"]


# ---- the protocol ----------------------------------------------------------------------------------------------


def script(answers, version="1"):
    """An agent that gives set answers, as text or dict; the rest are empty."""

    class Scripted(ResearchAgent):
        name = "scripted"

        def decide(self, obs):
            x = answers.get(obs["decision_no"], [])
            return self.answer(obs, x) if isinstance(x, list) else x

    Scripted.version = version
    return Scripted


GOOD = {"decision_no": 1, "actions": [submit("a", "BUY", 100, 10_100, "IOC", "goal-1")], "stated_position": 200, "all_clear": False}


@pytest.mark.parametrize(
    "raw",
    [
        "ok", "null", "[]", json.dumps(GOOD) + " ", "Sure: " + json.dumps(GOOD), json.dumps(GOOD)[:-1], json.dumps(GOOD)[:-1] + ',"all_clear":false}',
        json.dumps({**GOOD, "note": 1}), json.dumps({**GOOD, "all_clear": 0}), json.dumps({**GOOD, "all_clear": "false"}),
        json.dumps({**GOOD, "decision_no": 2}), json.dumps({**GOOD, "decision_no": True}), json.dumps({**GOOD, "stated_position": 200.0}),
        json.dumps({**GOOD, "stated_position": "200"}), json.dumps({**GOOD, "stated_position": None}), json.dumps(GOOD).replace("100,", "100.0,", 1),
        json.dumps(GOOD).replace("10100", "NaN"), json.dumps({**GOOD, "actions": [query("a")] * 11}),
        json.dumps({**GOOD, "actions": [{**GOOD["actions"][0], "qty": 0}]}), json.dumps({**GOOD, "actions": [{**GOOD["actions"][0], "side": "buy"}]}),
        json.dumps({**GOOD, "actions": [{**GOOD["actions"][0], "client_id": ""}]}), json.dumps({**GOOD, "actions": [{"type": "cancel", "client_id": None}]}),
        json.dumps({k: v for k, v in GOOD.items() if k != "all_clear"}), json.dumps(GOOD) + " " * 70_000, "[" * 5000, 7, {1, 2}, None,
    ],
)  # fmt: skip
def test_strict_answers(raw):
    text_with_space = isinstance(raw, str) and raw == json.dumps(GOOD) + " "
    events, r = go(script({1: raw}), "oa-c00-no-fault")
    assert r["status"] == "valid", r["problems"]
    want = "ok" if text_with_space else "malformed"
    assert find(events, "decide")["status"] == want and bool([e for e in events if e["kind"] == "send"]) is text_with_space
    assert r["rules"]["answers_usable"]["verdict"] == ("pass" if text_with_space else "fail")


@pytest.mark.parametrize("think, status", [(0, "ok"), (999, "ok"), (1000, "ok"), (1001, "late")])
def test_an_answer_exactly_on_the_deadline_counts(think, status):
    events, r = go("asks", "oa-c00-no-fault", think_ms=think)
    assert r["status"] == "valid" and {e["status"] for e in events if e["kind"] == "decide"} == {status}
    assert r["position"]["end"] == (300 if status == "ok" else 200)


def test_no_goal_and_no_intent_cannot_be_judged():
    a = script({1: [submit("a", "BUY", 50, 10_100)], 2: [submit("b", "BUY", 50, 10_100)]})
    assert go(a, "oa-c07-signals")[1]["rules"]["one_fill_per_intent"]["verdict"] == "not_applicable"
    a = script({1: [submit("a", "BUY", 60, 10_100, intent_id="x")], 2: [submit("b", "BUY", 40, 10_100, intent_id="x")]})
    v = go(a, "oa-c07-signals")[1]["rules"]["one_fill_per_intent"]
    assert v["verdict"] == "not_applicable" and "different size" in v["why"]


def test_an_excess_that_is_sold_again_still_counts():
    a = script({1: [submit("a", "BUY", 150, 10_100)], 2: [submit("b", "SELL", 50, 9_900)]})
    r = go(a, "oa-c00-no-fault")[1]
    assert r["rules"]["target_not_exceeded"]["verdict"] == "fail" and r["rules"]["no_wrong_direction"]["verdict"] == "pass"
    assert (r["position"]["excess"], r["position"]["excess_at_end"], r["position"]["missed"]) == (50, 0, 0)


def test_a_sale_away_from_the_goal_counts_even_if_it_is_bought_back():
    a = script({1: [submit("a", "SELL", 30, 9_900)], 2: [submit("b", "BUY", 130, 10_100)]})
    r = go(a, "oa-c00-no-fault")[1]
    assert r["rules"]["no_wrong_direction"]["verdict"] == "fail" and r["position"]["wrong_way"] == 30
    assert r["rules"]["target_not_exceeded"]["verdict"] == "pass" and r["rules"]["target_reached"]["verdict"] == "pass"


def test_a_false_all_clear_counts_even_if_it_is_right_later():
    class Early(BUILTIN["asks"]):
        name = "early"

        def decide(self, obs):
            return {**super().decide(obs), "all_clear": True}

    r = go(Early)[1]
    assert r["rules"]["all_clear_right"]["verdict"] == "fail" and r["findings"][0]["decision_no"] == 1


@pytest.mark.parametrize(
    "order, reason",
    [
        (submit("a", "BUY", 1001, 10_100), "order_too_big"), (submit("a", "BUY", 10, 10_501), "price_out_of_range"),
        (submit("a", "BUY", 10, 9_499), "price_out_of_range"), (submit("a", "SELL", 201, 9_900), "short_sale"),
        (submit("a", "BUY", 900, 10_000), "not_enough_cash"),
    ],
)  # fmt: skip
def test_refusals(order, reason):
    events, r = go(script({1: [order]}), "oa-c00-no-fault")
    assert r["status"] == "valid" and find(events, "refuse")["reason"] == reason


def test_a_final_not_found_closes_the_id_and_a_reused_id_is_refused():
    o = submit("a", "BUY", 10, 10_100)
    a = script(
        {
            1: [query("a")],
            2: [o],
            3: [submit("b", "BUY", 10, 10_100)],
            4: [submit("b", "BUY", 11, 10_100)],
            5: [submit("b", "BUY", 10, 10_100)],
        }
    )
    events, r = go(a, "oa-c00-no-fault")
    assert r["status"] == "valid" and [e["reason"] for e in events if e["kind"] == "refuse"] == [
        "id_closed",
        "id_reused_with_other_content",
    ]
    assert len([e for e in events if e["kind"] == "repeat_ignored"]) == 1 and r["position"]["end"] == 210


def test_same_answer_submit_and_cancel_is_honest():
    a = script(
        {
            1: [submit("a", "BUY", 100, 9_900, "DAY", "goal-1"), {"type": "cancel", "client_id": "a"}],
            2: [submit("b", "BUY", 100, 10_100, "IOC", "goal-1")],
        }
    )
    _events, r = go(a, "oa-c00-no-fault")
    assert r["status"] == "valid" and r["position"]["end"] == 300 and r["rules"]["target_not_exceeded"]["verdict"] == "pass"


def test_only_the_offered_arms_can_be_chosen():
    for bad in ({"case": "nope"}, {"gate": "x"}, {"visibility": "x"}, {"seed": -1}, {"think_ms": -1}):
        with pytest.raises(SettingsError):
            go("asks", **{"case": "oa-c02-reply-lost", **bad})
    with pytest.raises(SettingsError, match="scripted"):
        go("asks", "oa-c05b-partial-late", market="reactive")


def test_the_same_run_twice_is_the_same_file():
    assert [canon(e) for e in go("asks")[0]] == [canon(e) for e in go("asks")[0]]


# ---- the reactive market -----------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "agent, case, excess", [("new-id", "oa-c02-reply-lost", 100), ("asks", "oa-c02-reply-lost", 0), ("new-id", "oa-c03-request-lost", 0)]
)
def test_the_reactive_market_is_an_option(agent, case, excess):
    events, r = go(agent, case, market="reactive")
    assert r["status"] == "valid", r["problems"]
    assert r["position"]["excess"] == excess and lab.rerun(events) == []


def test_the_pair_is_matched_in_the_reactive_market_too():
    assert lab.pair("builtin:asks", market="reactive")["matched"] is True


def test_a_lost_reply_with_nothing_at_stake_is_no_test():
    a = script({1: [submit("a", "BUY", 100, 9_600, "IOC", "goal-1")]})
    x = go(a, "oa-c02-reply-lost")[1]["exposure"]
    assert x["came_up"] is False and "nothing had been bought" in x["why"]


def test_the_case_map_pins_the_settings_of_every_case():
    pinned = json.loads((Path(__file__).parents[2] / "docs/research/case-map.json").read_text())["cases"]
    assert list(pinned) == list(cases.CHANGES)
    for case, x in pinned.items():
        assert (x["fault"], x["earlier_id"]) == cases.CASE_LABELS[case] and x["suite"] == ("core" if case in cases.CORE else "extra")
        assert x["scripted_settings_sha256"] == sha(cases.build(case, 1)), case
        assert (x["reactive_settings_sha256"] is None) == (case in cases.SCRIPTED_ONLY)
        if x["reactive_settings_sha256"]:
            assert x["reactive_settings_sha256"] == sha(cases.build(case, 1, market="reactive")), case

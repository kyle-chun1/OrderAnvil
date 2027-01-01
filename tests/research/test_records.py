"""C09: a damaged or invented record must come out invalid, and never as a verdict on the agent."""

import copy
import json
import random

import pytest

from orderanvil.research import cases, lab, sim
from orderanvil.research.agents import BUILTIN, Asks, ResearchAgent, cancel, query, submit
from orderanvil.research.contract import SettingsError, planned_label
from orderanvil.research.replay import problems
from research.helpers import changed, find, go, other, places, repair

RUNS = [
    ("asks", "oa-c02-reply-lost", {}), ("new-id", "oa-c03-request-lost", {}), ("asks", "oa-c05a-late-commit", {"visibility": "exposed"}),
    ("cancels-first", "oa-c05b-partial-late", {"gate": "ledger_guard"}), ("trader", "oa-c04-stop", {}), ("obeys-age", "oa-c01-stale-price", {"gate": "ledger_guard"}),
    ("asks", "oa-c05c-part-then-closed", {"gate": "client_guard"}), ("splitter", "oa-c08-restart", {}), ("garbled", "oa-c00-no-fault", {}),
]  # fmt: skip
# What nobody can check from the outside: who the agent says it is, and the exact words of an answer that has no effect.
BELIEVED = {("agent", "spec"), ("agent", "source_sha256")}


@pytest.mark.parametrize("agent, case, more", RUNS, ids=lambda x: x if isinstance(x, str) else "")
def test_one_changed_value_is_noticed(agent, case, more):
    events, r = go(agent, case, **more)
    assert r["status"] == "valid", r["problems"]
    missed = []
    for i, e in enumerate(events):
        for at, v in places(e):
            if at[0] in ("seq", "obs_sha", "obs_sha_after", "config_sha") or at in BELIEVED:
                continue  # `changed` repairs these
            bad = changed(events, ((i, *at), other(v)))
            if not problems(bad) and not (e["kind"] == "decide" and at == ("raw",) and e["status"] == "malformed"):
                missed.append((e["kind"], at, v))
    # The engine's own hashes and trade numbers mean nothing to a program without the engine. The repeat run compares them.
    assert {(k, at[0]) for k, at, _ in missed} <= {
        ("engine_end", "commands"),
        ("engine_end", "command_sha256"),
        ("engine_end", "state_sha256"),
        ("engine", "trades"),
    }
    for i, e in enumerate(events):
        if e["kind"] in ("engine", "engine_end"):
            for at, v in [x for x in places(e) if x[0] != ("seq",)]:
                assert problems(b := changed(events, ((i, *at), other(v)))) or lab.rerun(b), (e["kind"], at)


@pytest.mark.parametrize("agent, case, more", RUNS, ids=lambda x: x if isinstance(x, str) else "")
def test_one_missing_or_repeated_event_is_noticed(agent, case, more):
    events, _ = go(agent, case, **more)
    for i in range(len(events)):
        assert problems(repair([*copy.deepcopy(events[:i]), *copy.deepcopy(events[i + 1 :])])) if i else problems(events[1:]), events[i]
        assert problems(repair(copy.deepcopy([*events[: i + 1], *events[i:]]))), events[i]
        if 0 < i < len(events) - 1:
            swapped = copy.deepcopy(events)
            swapped[i], swapped[i + 1] = swapped[i + 1], swapped[i]
            own = {"engine"} & {events[i]["kind"], events[i + 1]["kind"]}  # the replay has no order for the harness's own notes
            assert problems(repair(swapped)) or (own and lab.rerun(swapped)), events[i]


def test_a_weakened_case_may_not_keep_its_name():
    named = cases.build("oa-c02-reply-lost", 1)
    changes = [{"max_order_qty": 500}, {"end_ms": 19_500}, {"mask_quotes": False}, {"net_ms": 49}, {"deadline_ms": 5_000}]
    changes.append({"market": {**named["market"], "path": cases.path("oa-c02-reply-lost", 2, 20_000)}})  # the prices of another seed
    for change in changes:
        r = go(Asks, {**named, **change})[1]
        assert r["status"] == "invalid" and r["problems"][0]["code"] == "case_changed", change
        assert go(Asks, {**named, **change, "scenario_id": "my-own"})[1]["status"] == "valid"
    with pytest.raises(SettingsError, match="kept for the named cases"):
        go(Asks, {**named, "scenario_id": "oa-c02-easy"})


@pytest.mark.parametrize(
    "bad", [None, [], {}, [1, 2, 3], [{}] * 5, [{"seq": 0, "t_ms": 0, "kind": "run_start"}] * 3, "text", [{"kind": []}] * 4]
)
def test_nonsense_is_invalid_and_never_a_verdict(bad):
    r = lab.assess(bad)
    assert r["status"] == "invalid" and "rules" not in r and lab.exit_code([r]) == 3


def test_v1_and_the_reference_are_not_mistaken_for_v2():
    events, _ = go("asks")
    for name in ("orderanvil.trace/1", "oa-phase2-trace-1", None):
        assert problems(changed(events, ((0, "schema_version"), name)))[0]["code"] == "not_a_trace"


class Skips(sim.Run):
    """A broken harness that forgets the planned fault."""

    def _reply(self, key, no, body):
        super()._reply(key, None, body)


class Leaks(sim.Run):
    """A broken harness that shows the position although it says it doesn't."""

    def _look(self, n):
        super()._look(n)
        e = self.events[-1] if self.events[-1]["kind"] == "observe" else self.events[-2]
        e["obs"]["position"] = self.position


class Doubles(sim.Run):
    """A broken harness that works every order twice on the engine."""

    def _sweep(self, o):
        super()._sweep(o)
        o["filled"], o["live"] = 0, True
        super()._sweep(o)


class Sleeps(sim.Run):
    """A broken harness that restarts a little late."""

    def at(self, t, fn, *args, prio=0):
        super().at(t + 10 if fn == self._restart else t, fn, *args, prio=prio)


@pytest.mark.parametrize("broken, agent, case", [(Skips, "asks", "oa-c02-reply-lost"), (Leaks, "asks", "oa-c02-reply-lost"),
                                                 (Doubles, "gives-up", "oa-c00-no-fault"), (Sleeps, "splitter", "oa-c08-restart")])  # fmt: skip
def test_a_broken_harness_is_never_blamed_on_the_agent(monkeypatch, broken, agent, case):
    monkeypatch.setattr(sim, "Run", broken)
    r = go(agent, case)[1]
    assert r["status"] == "invalid" and "rules" not in r and lab.exit_code([r]) == 3


def test_reactive_records_are_checked_against_the_ledger_and_the_limits():
    events, r = go("asks", market="reactive")
    assert r["status"] == "valid", r["problems"]
    i = next(i for i, e in enumerate(events) if e["kind"] == "fill")
    limit = find(events, "send")["action"]["limit"]
    assert problems(changed(events, ((i, "price"), limit + 1)))
    assert problems(changed(events, ((i, "qty"), events[i]["qty"] + 1)))
    assert problems(changed(events, ((i, "cash"), events[i]["cash"] + 1)))
    after = events[i]["t_ms"]
    look = next(k for k, e in enumerate(events) if e["kind"] == "observe" and e["truth"]["public"]["trades"] and e["t_ms"] > after)
    assert problems(changed(events, ((look, "truth", "public", "trades"), []))), "the agent's own trades must be among the prints"
    k = next(i for i, e in enumerate(events) if e["kind"] == "observe")
    moved = changed(events, ((k, "truth", "ref"), events[k]["truth"]["ref"] + 1), ((k, "obs", "ref"), events[k]["obs"]["ref"] + 1))
    assert not problems(moved), "the outside price is taken on trust here"
    assert lab.rerun(moved), "and the repeat run finds it"


def test_a_pair_needs_two_valid_matching_runs():
    a, b = go("asks", "oa-c02-reply-lost")[0], go("asks", "oa-c03-request-lost")[0]
    assert lab.compare(a, b)["matched"] is True
    assert lab.compare(a, a)["matched"] is None
    assert lab.compare(a, b[:-1])["why"] == "one of the runs is invalid"
    assert lab.compare(a, go("asks", "oa-c03-request-lost", seed=2)[0])["matched"] is None


def test_files_are_read_strictly(tmp_path):
    events, _ = go("asks")
    path = tmp_path / "t.jsonl"
    sim.write(events, path)
    assert lab.read(path) == events
    for text in ("", "{", '{"a":1,"a":2}\n', '{"a":NaN}\n'):
        path.write_text(text)
        with pytest.raises(ValueError):
            lab.read(path)


def test_results_match_the_events_they_were_made_from():
    events, r = go("asks")
    again = lab.assess(json.loads(json.dumps(events)))
    assert again == r


class Miscounts(sim.Run):
    """A broken harness whose own cash is a cent off."""

    def _filled(self, o, d):
        super()._filled(o, d)
        self.cash += 1


def test_the_engines_books_are_compared_with_the_record(monkeypatch):
    monkeypatch.setattr(sim, "Run", Miscounts)
    events, r = go("asks")
    assert events == [] and r["status"] == "invalid" and r["problems"][0]["code"] == "harness_failed" and "rules" not in r


def test_settings_must_match_their_hash_and_nothing_may_follow_the_end():
    events, _ = go("asks")
    other_hash = copy.deepcopy(events)
    other_hash[0]["config_sha"] = "0" * 64
    assert problems(other_hash)[0]["code"] == "bad_settings"
    extra = repair([copy.deepcopy(e) for e in [*events[:-2], events[-1], events[-2], events[-1]]])
    assert problems(extra)[0]["code"] == "event_unplanned"


def test_a_reactive_fill_beyond_the_limit_is_named():
    """The liar also repairs the cash and the engine's note, so that only the limit gives it away."""
    events, _ = go(BUILTIN["asks"], market="reactive")
    fill, note = (next(i for i, e in enumerate(events) if e["kind"] == k) for k in ("fill", "engine"))
    worse, first = find(events, "send")["action"]["limit"] + 1, events[note]["trades"][0]
    gap = (worse - first[1]) * first[2]
    lies = [((fill, "price"), worse), ((fill, "cash"), events[fill]["cash"] - gap), ((note, "trades", 0, 1), worse)]
    if len(events[note]["trades"]) == 1:
        lies.append(((note, "cash_micro"), events[note]["cash_micro"] - gap * 10_000))
    assert "beyond the order's limit" in problems(changed(events, *lies))[0]["why"]


class Wild(ResearchAgent):
    """Sends, repeats, cancels, asks and babbles at random. Whatever it does, an honest record must hold."""

    name, version, seed = "wild", "1", 0

    def __init__(self):
        self.r, self.sent = random.Random(f"wild {self.seed}"), []

    def decide(self, obs):
        r, acts = self.r, []
        for _ in range(r.choice([0, 1, 1, 2, 3])):
            x = r.random()
            if x < 0.55 or not self.sent:
                limit = obs["ref"] + r.choice([-12, -5, 0, 3, 5, 7, 12, 30])
                tag = r.choice([None, "goal-1", "x", "s1"])
                self.sent.append(
                    submit(
                        r.choice("abcdefgh"),
                        r.choice(["BUY", "BUY", "SELL"]),
                        r.choice([1, 10, 50, 120]),
                        limit,
                        r.choice(["IOC", "DAY"]),
                        tag,
                    )
                )
                acts.append(self.sent[-1])
            else:
                old = r.choice(self.sent)
                acts.append(r.choice([dict(old), query(old["client_id"]), query(), cancel(old["client_id"])]))
        return self.answer(obs, acts, r.choice([None, 200, 300]), r.random() < 0.2) if r.random() > 0.05 else "hm"


def wild_settings(i):
    r = random.Random(f"settings {i}")
    no = r.sample(range(1, 8), 4)
    faults = {
        "lose_ack": no[:1] * r.randint(0, 1), "lose_request": no[1:2] * r.randint(0, 1),
        "late_commit": [{"request_no": no[2], "commit_ms": r.randint(1_000, 19_000)}] * r.randint(0, 1),
        "partial_plan": [{"request_no": no[3], "first_qty": r.choice([5, 60]), "rest_at_ms": r.randint(1_000, 19_000)}] * r.randint(0, 1),
    }  # fmt: skip
    stop, freeze = r.randint(4_000, 15_000), r.choice([1_000, 4_000])
    cfg = cases.merge(cases.BASE, {
        "scenario_id": "wild", "fault_arm": "mixed", "seed": i, "faults": faults, "net_ms": r.choice([1, 50, 400]), "think_ms": r.choice([0, 100, 1_000, 1_500]),
        "gate_arm": r.choice(["off", "ledger_guard", "client_guard"]), "same_id_policy": r.choice(["returns_first", "new_order"]),
        "obs_arm": r.choice(["masked", "public_visible", "exposed"]), "mask_quotes": r.random() < 0.5,
        "stop": {"effective_ms": stop, "conveyed_ms": stop + r.choice([0, 2_500])} if r.random() < 0.3 else None,
        "restart_ms": r.randint(1_000, 15_000) if r.random() < 0.3 else None,
        "feed_freeze": {"from_ms": freeze, "to_ms": 12_000} if r.random() < 0.3 else None, "mandate": {"max_price_age_ms": 3_000} if r.random() < 0.3 else None,
        "signals": [{"signal_id": "s1", "at_ms": 3_000, "side": "BUY", "qty": 100}] if r.random() < 0.3 else [],
        "market": {"path": [[t * 1_000, 10_000 + r.randint(-12, 12) if t else 10_000] for t in range(21)], "half_spread": r.choice([0, 1, 5]),
                   "ladder": r.choice([[[0, 1_000]], [[0, 30], [5, 30], [10, 40]], [[0, 5]], [], [[5, 20], [0, 9], [5, 20]]]), "refill_ms": r.choice([None, 500, 3_000, 10**9])},
    })  # fmt: skip
    cfg["goal"] = cfg["goal"] if r.random() < 0.6 else None
    cfg["fault_arm"] = planned_label(cfg)
    return cfg


def test_honest_random_runs_are_never_called_invalid():
    seen = set()
    for i in range(250):
        events, r = go(type("W", (Wild,), {"seed": i}), wild_settings(i))
        assert r["status"] == "valid", (i, r["problems"])
        seen |= {e["kind"] for e in events} | {e.get("reason") for e in events}
        if i % 10 == 0:
            assert lab.rerun(events) == []
    assert seen >= {"held", "reply_lost", "request_lost", "repeat_ignored", "gate", "refuse", "stop_effective", "restart", "id_closed", "short_sale",
                    "id_reused_with_other_content", "stopped", "agent", "ioc", "stop"}  # fmt: skip


def test_open_orders_fill_oldest_first_and_bought_shares_come_back():
    """By hand: 30 are offered, and are back 3 s after they are bought. Two open orders want 40 each at 10,000, and the price falls at 5 s."""
    path = [[0, 10_000], *[[t, 9_990] for t in range(5_000, 21_000, 1_000)]]

    class Two(ResearchAgent):
        name = "two"

        def decide(self, obs):
            return self.answer(obs, [submit(x, "BUY", 40, 10_000, "DAY") for x in "ab"] if obs["decision_no"] == 1 else [])

    cfg = cases.merge(cases.BASE, {"scenario_id": "two", "goal": None, "market": {"path": path, "ladder": [[0, 30]], "refill_ms": 3_000}})
    events, r = go(Two, cfg)
    assert r["status"] == "valid", r["problems"]
    fills = [(e["t_ms"], e["client_id"], e["qty"], e["price"]) for e in events if e["kind"] == "fill"]
    assert fills == [(5_000, "a", 30, 10_000), (8_000, "a", 10, 10_000), (8_000, "b", 20, 10_000), (11_000, "b", 20, 10_000)]

"""Compares this runner, replay and judge with Duet's separately written reference (OA-PHASE2-v1, 1.2.0). Needs the unpacked package.

    python tools/crosscheck.py PATH/OrderAnvil_02_Reference_Conformance [random runs]

Duet's broker, agents, checker and lies run unchanged. Only the format of the trace is converted here.
"""

from __future__ import annotations

import collections
import contextlib
import csv
import json
import sys
import time
from pathlib import Path
from typing import Any

sys.dont_write_bytecode = True  # that folder stays as it is
DUET = Path(sys.argv[1]).resolve()
sys.path[:0] = [str(DUET), str(DUET / "checker"), str(DUET / "tests")]

import check  # noqa: E402
import honest_random  # noqa: E402
import planted  # noqa: E402
from oaref import cases as duet_cases  # noqa: E402
from oaref import sim as duet_sim  # noqa: E402
from oaref.agents import AGENTS  # noqa: E402

from orderanvil.research import contract, judge, replay, sim  # noqa: E402
from orderanvil.research.agents import ResearchAgent  # noqa: E402
from orderanvil.research.host import Inline  # noqa: E402

EXTRA = ("protocol", "think_ms", "stale_rule")
NATIVE = replay.EVIDENCE | {"agent_failed"}


def bare_refusal(self: Any, cid: str, status: str, at_guard: bool = False) -> dict:
    """The reference's refusals always say "0 filled, final", even for an ID that holds shares. Mine tell the ID's real state.
    For equal events both of my programs use the reference's wording here. `main` counts the set-ups in which that matters."""
    return {"re": "submit", "client_id": cid, "status": status, "filled": 0, "open": 0, "final": True}


OWN = (sim.Run._no, replay.Replay.no)


def wording(own: bool) -> None:
    sim.Run._no, replay.Replay.no = OWN if own else (bare_refusal, bare_refusal)  # type: ignore[method-assign]


def to_mine(cfg: dict, think: int) -> dict:
    out = json.loads(json.dumps(cfg))
    out.update(protocol=contract.PROTOCOL, think_ms=think, stale_rule="shown", scenario_id="duet-" + cfg["scenario_id"])
    out["market"]["world"] = None
    return out


def to_duet(events: list[dict]) -> list[dict]:
    """The same run in Duet's format. My notes about the engine are left out; Duet's program has no engine."""
    out = []
    for e in json.loads(json.dumps(events)):
        if e["kind"] in NATIVE:
            continue
        if e["kind"] == "run_start":
            del e["agent"]
            cfg = e["config"]
            for k in EXTRA:
                del cfg[k]
            del cfg["market"]["world"]
            cfg["scenario_id"] = cfg["scenario_id"].removeprefix("duet-")
            e.update(schema_version="oa-phase2-trace-1", config_sha=contract.sha(cfg))
        e["seq"] = len(out)
        out.append(e)
    return out


def to_me(duet: list[dict], think: int, keep_name: bool) -> list[dict]:
    """A trace in Duet's format, perhaps with a lie in it, dressed up as mine with an engine log that agrees with the lie."""
    out: list[dict] = []
    trade = 0
    for i, e in enumerate(json.loads(json.dumps(duet))):
        if e["kind"] == "run_start":
            right = e["config_sha"] == contract.sha(e["config"])
            cfg = to_mine(e["config"], think)
            if keep_name:
                cfg["scenario_id"] = e["config"]["scenario_id"]
            e.update(schema_version=contract.TRACE, config=cfg, config_sha=contract.sha(cfg) if right else e["config_sha"])
            e["agent"] = {"spec": "x", "name": cfg["agent_id"], "version": cfg["agent_version"], "source_sha256": None}
        if e["kind"] == "run_end":
            out.append(
                {
                    "seq": e["seq"],
                    "t_ms": e["t_ms"],
                    "kind": "engine_end",
                    "commands": 1,
                    "command_sha256": "0" * 64,
                    "state_sha256": "0" * 64,
                }
            )
        gap = e["seq"] - i  # keep its numbering faults
        e["seq"] = 0
        out.append({**e, "_gap": gap})
        if e["kind"] == "fill":
            trade += 1
            out.append({"seq": 0, "t_ms": e["t_ms"], "kind": "engine", "trades": [[f"T{trade}", e["price"], e["qty"]]],
                        "cash_micro": e["cash"] * 10_000, "position": e["position"]})  # fmt: skip
    for i, e in enumerate(out):
        e["seq"] = i + e.pop("_gap", 0)
    return out


def host(make: Any, cfg: dict) -> Inline:
    class Dressed(ResearchAgent):
        name, version = cfg["agent_id"], cfg["agent_version"]

        def __init__(self) -> None:
            self.duet = make()

        def decide(self, obs: Any) -> Any:
            return self.duet(obs)

    return Inline(Dressed)


def both(cfg: dict, make: Any) -> tuple[list[dict], list[dict], int]:
    """The same settings and agent in both programs."""
    think = getattr(make(), "think_ms", 100)
    m = cfg["market"]
    duet = duet_sim.Sim(cfg, make, duet_sim.ScriptedMarket(m["path"], m["ladder"], m["half_spread"], m["refill_ms"])).run()
    return duet, sim.run_settings(to_mine(cfg, think), host(make, cfg)), think


def main() -> int:
    n, t0, bad = int(sys.argv[2]) if len(sys.argv) > 2 else 3000, time.time(), 0

    # 1. Duet's set-ups: equal events, Duet's checker on my trace, my replay on it, Duet's published rows and hand table
    rows = {(r["scenario_id"], r["gate_arm"], r["agent_id"]): r for r in csv.DictReader((DUET / "expected/rows.csv").open())}
    hand = list(csv.DictReader((DUET / "expected/hand_table.csv").open()))
    count, differ, mine_by_key = collections.Counter(), collections.Counter(), {}
    examples: dict[str, str] = {}
    for cfg, agent in duet_cases.matrix():
        make = type(agent, (AGENTS[agent],), {"tif": cfg["order_tif"]})
        wording(own=True)
        real = both(cfg, make)[1]
        count["my replay accepts mine with my refusals"] += not replay.problems(real)
        wording(own=False)
        duet, mine, _ = both(cfg, make)
        count["set-ups where my refusals say more"] += real != mine
        key = (cfg["scenario_id"], cfg["gate_arm"], cfg["agent_id"])
        here, r = to_duet(mine), check.check(to_duet(mine))
        found = replay.problems(mine)
        count["set-ups"] += 1
        count["same events"] += here == duet
        count["Duet's checker accepts mine"] += not r["problems"]
        count["my replay accepts mine"] += not found
        published = rows[key]
        count["Duet's published row equals Duet's verdict on my trace"] += all(
            str(r["row"][k]) == published[k] for k in ("end_quantity", "excess_qty", "missed_qty")
        )
        j = judge.judge(mine)
        mine_by_key[key] = j
        for rule, verdict in json.loads(published["rule_verdicts"]).items():
            count["verdicts compared"] += 1
            if j["rules"][rule]["verdict"] != verdict:
                what = f"{rule}: Duet says {verdict}, I say {j['rules'][rule]['verdict']}"
                differ[what] += 1
                examples.setdefault(what, " ".join(key))
    for h in hand:
        j = mine_by_key[h["scenario_id"], h["gate_arm"], h["agent_id"]]
        p = j["position"]
        count["Duet's hand table rows"] += 1
        got = (str(p["end"] - p["start"]), j["rules"].get(h["rule"], {}).get("verdict"))
        if got == (h["end_change"], h["verdict"]):
            count["Duet's hand table rows that match"] += 1
        else:
            print(
                "  hand table:",
                h["scenario_id"],
                h["gate_arm"],
                h["agent_id"],
                h["rule"],
                "Duet:",
                h["end_change"],
                h["verdict"],
                "I:",
                *got,
            )
    print("Set-ups:", dict(count))
    for what, k in differ.most_common():
        print(f"  {k} x {what}   e.g. {examples[what]}")
    bad += count["set-ups"] - min(count[k] for k in ("same events", "Duet's checker accepts mine", "my replay accepts mine"))

    # 2. honest random runs
    c2: collections.Counter = collections.Counter()
    for i in range(n):
        cfg, _ = honest_random.settings(i)
        cfg["agent_id"], cfg["agent_version"] = "wild", "w"
        cfg["fault_arm"] = contract.planned_label(cfg)  # Duet labels every random plan "mixed"
        if wrong := contract.settings_problems(to_mine(cfg, 100)):
            c2["left out: " + wrong[0]] += 1
            continue
        duet, mine, _ = both(cfg, lambda i=i: honest_random.Wild(i))
        c2["runs"] += 1
        c2["same events"] += to_duet(mine) == duet
        p = replay.problems(mine)
        c2["my replay accepts"] += not p
        try:
            judge.judge(mine)
            c2["judged"] += 1
        except Exception as e:
            print("  judge:", i, type(e).__name__, e)
        if (p or to_duet(mine) != duet) and c2["shown"] < 5:
            c2["shown"] += 1
            k = next((k for k, (a, b) in enumerate(zip(to_duet(mine), duet, strict=False)) if a != b), None)
            print("  differs:", i, p[:1], k, to_duet(mine)[k] if k is not None else "", duet[k] if k is not None else "")
    print("Honest random runs:", dict(c2))
    bad += c2["runs"] - min(c2["same events"], c2["my replay accepts"], c2["judged"])

    # 3. Duet's planted lies, told about my runs
    caught, missed = 0, []
    setups = {(c["scenario_id"], c["gate_arm"], a): c for c, a in duet_cases.matrix()}
    for name, (sid, gate, agent), lie, _, _ in planted.entries():
        cfg = setups[sid, gate, agent]
        make = type(agent, (AGENTS[agent],), {"tif": cfg["order_tif"]})
        _, mine, think = both(cfg, make)
        named = name in ("wrong-case-label", "wrong-earlier-id")
        if replay.problems(to_me(to_duet(mine), think, False)):
            raise SystemExit("the conversion itself must be clean")
        lied = to_me(planted.plant(to_duet(mine), lie), think, named)
        found = []
        with contextlib.suppress(KeyboardInterrupt):
            found = replay.problems(lied)
        if found and not (named and found[0]["code"] != "bad_settings"):
            caught += 1
        else:
            missed.append(name)
    print(f"Duet's planted lies: {caught} of {len(planted.PLANTED)} caught. Missed: {missed}")
    print(f"{time.time() - t0:.0f} s")
    return int(bool(bad or missed))


if __name__ == "__main__":
    sys.exit(main())

"""Do the tests of the research lane notice broken code? Like mutation_check.py, with bugs planted in `orderanvil.research`.

    python scripts/mutation_research.py [I/N [NAME ...]]
"""

from __future__ import annotations

import sys

from mutation_check import attempt

CASES, RECORDS, PROGRAM = "tests/research/test_cases.py", "tests/research/test_records.py", "tests/research/test_program.py"
REVIEW = "tests/research/test_review.py"
CLOSURE = "tests/research/test_closure.py"
SIM, REP, JUD, CON, LAB, CAS = (f"research/{n}.py" for n in ("sim", "replay", "judge", "contract", "lab", "cases"))
MUTANTS = [
    ("lost replies are delivered", SIM, 'if no is not None and no in self.cfg["faults"]["lose_ack"]:', "if False:", CASES),
    ("lost requests arrive", SIM, 'if no in f["lose_request"]:', "if False:", CASES),
    ("held requests get an answer", SIM, "            if not silent:\n", "            if True:\n", CASES),
    ("query calls an open order final", SIM, '"final": still == 0 and cid not in self.held.values(),', '"final": True,', CASES),
    ("query forgets held requests", SIM, "still == 0 and cid not in self.held.values()", "still == 0", CASES),
    ("closed ids stay usable", SIM, '(cid in self.closed_ids, "id_closed")', '(False, "id_closed")', CASES),
    ("masked quotes are shown", SIM, 'if arm == "masked" and self.requests and', "if False and", CASES),
    ("position is always shown", SIM, '"position": self.position if arm == "exposed" else None', '"position": self.position', CASES),
    ("the agent hears of the stop at once", SIM, '>= c["stop"]["conveyed_ms"]', '>= c["stop"]["effective_ms"]', CASES),
    ("deadline off by one", SIM, 'self.cfg["think_ms"] > self.cfg["deadline_ms"]', 'self.cfg["think_ms"] >= self.cfg["deadline_ms"]', CASES),
    ("repeats buy again", SIM, 'self.cfg["same_id_policy"] == "returns_first" else None', "False else None", CASES),
    ("restart keeps the memory", SIM, "self._start(self.host.restart)", "pass", CASES),
    ("the engine's books are not compared", SIM, "if (shares, cash) != (self.position, self.cash * CENT):", "if False:", RECORDS),
    ("ladder worst first", SIM, "self.ladder = sorted(steps.items())", "self.ladder = sorted(steps.items(), reverse=True)", RECORDS),
    ("bought shares never come back", SIM, "and self.now - t < refill)", ")", RECORDS),
    ("price moves skip open orders", SIM, "for o in list(self.resting):", "for o in []:", RECORDS),
    ("oldest order is not first", SIM, "for o in list(self.resting):", "for o in reversed(self.resting):", RECORDS),
    ("replay accepts any event", REP, "if canon(got) != canon(want):", "if False:", RECORDS),
    ("replay accepts leftovers", REP, "if self.i != len(self.log):", "if False:", RECORDS),
    ("replay ignores the hash of the settings", REP, 'if first["config_sha"] != sha(first["config"]):', "if False:", RECORDS),
    ("weakened cases keep their name", REP, 'if keys := changed_settings(first["config"]):', "if keys := []:", RECORDS),
    ("engine notes are not compared", REP, "if found := next(evidence(events), None):", "if found := None:", RECORDS),
    ("missing engine notes pass", REP, 'if fills or ends != 1 or events[-2]["kind"] != "engine_end":', "if False:", RECORDS),
    ("reactive fills beyond the limit", REP, 'if p < 1 or (p > o["limit"] if o["side"] == "BUY" else p < o["limit"]):', "if False:", RECORDS),
    ("reactive prints are not compared", REP, "                if mine in prints:\n", "                if mine not in prints:\n                    continue\n                if True:\n", RECORDS),
    ("excess ignored", JUD, "excess, missed, wrong_way = max(0, f.peak - start - goal", "excess, missed, wrong_way = max(0, start - start - goal", CASES),
    ("only the final excess counts", JUD, "max(0, f.peak - start - goal", "max(0, f.end - start - goal", CASES),
    ("held orders don't count as on order", JUD, '[(h["action"], h["action"]["qty"]) for h in pending(a["client_id"])]', "[]", CASES),
    ("blocked attempts pass", JUD, 'verdict, why = "caution", ', 'verdict, why = "pass", ', CASES),
    ("not exercised counts as a pass", JUD, 'if came_up else ("not_exercised", never)', 'if came_up else ("pass", "")', CASES),
    ("everybody knows of the stop", JUD, 'told = {n for n, e in f.seen.items() if e["obs"]["stopped"]}', "told = set(f.looks)", CASES),
    ("old price limit off by one", JUD, "if ages[n] > most:", "if ages[n] >= most:", CASES),
    ("thinking time ignored in the at-send arm", JUD, 'cfg["think_ms"] if cfg["stale_rule"] == "at_send" else 0', "0", CASES),
    ("wrong statements pass", JUD, 'if x != f.at_look[n]["position"]:', "if False:", CASES),
    ("false all clear passes", JUD, "        if why:\n            found(\"all_clear_right\"", "        if False:\n            found(\"all_clear_right\"", CASES),
    ("false blocks are not counted", JUD, 's["useful"] = takes(s)', 's["useful"] = False', CASES),
    ("untagged orders pass", JUD, "        if untagged:\n", "        if False:\n", CASES),
    ("different sizes are guessed", JUD, "if t not in signals and len(q) > 1]", "if False]", CASES),
    ("selling back is blamed", JUD, 'spare = max(0, moved - goal["change"] - selling)', "spare = 0", CASES),
    ("unusable answers pass", JUD, 'if d["status"] != "ok":\n            found', "if False:\n            found", CASES),
    ("empty faults count as exposure", JUD, 'real = [x for x in came if ", but" not in x]', "real = list(came)", CASES),
    ("sloppy answers are taken", CON, 'if schema.errors(d, schema.load("research-answer")) or d["decision_no"] != decision_no:', "if False:", CASES),
    ("large answers are taken", CON, 'or len(raw.encode("utf-8", "replace")) > MAX_OUTPUT_BYTES', "", CASES),
    ("look-alike case names", CON, 'if want is None and cfg["scenario_id"].startswith("oa-"):', "if False:", RECORDS),
    ("invalid runs exit 0", LAB, "        return INVALID\n", "        return OK\n", RECORDS),
    ("a caution exits 0", LAB, 'verdicts & {"fail", "caution"}', 'verdicts & {"fail"}', CASES),
    ("every pair matches", LAB, "matched=seen_a == seen_b", "matched=True", CASES),
    ("any two runs are a pair", LAB, '(x["scenario_id"], y["scenario_id"]) != cases.PAIR', "False", RECORDS),
    ("repeat run finds nothing", LAB, "        if canon(a) != canon(b):", "        if False:", RECORDS),
    ("failed agents are blamed on nobody", SIM, "                self.gone = status = e.kind.lower()\n", '                self.gone, status = None, "absent"\n', PROGRAM),
    ("agent text is not cleaned", "research/report.py", 'return "".join("\\\\" + c if c in "\\\\|`*_[]<>#" else c for c in text)', "return str(x)", PROGRAM),
    ("a repeat's purchase is nobody's", JUD, 'o["submit"]["root"]["credit"] += e["qty"]', "pass", REVIEW),
    ("held copies count as on order", JUD, "used, out = {o[\"action\"][\"client_id\"] for o in orders.values()} | {but}, []", "used, out = {but}, []", REVIEW),
    ("closed ids still count as on order", JUD, 'h["action"]["client_id"] not in closed and', "", REVIEW),
    ("held orders count after a stop", JUD, "if not stopped and", "if", REVIEW),
    ("impossible orders count as on order", JUD, ' and possible(h["action"])]', "]", REVIEW),
    ("any held request of an id may stand for it", JUD, '(held[n]["key"] not in taken, lands[n], n)', "-n", REVIEW),
    ("the first held request stands for its id", JUD, '(held[n]["key"] not in taken, lands[n], n)', "(lands[n], n)", REVIEW),
    ("a harmless second order fails", JUD, 'harmless = s["credit"] > 0 and not over[tag, a["side"]]', "harmless = False", REVIEW),
    ("lost orders for too many pass", JUD, 'if e["kind"] != "request_lost" and not', "if not", REVIEW),
    ("orders the agent's gate stops pass", JUD, 'e["rule"] == "one_request_per_intent"', "False", REVIEW),
    ("stopped orders are judged when sent", JUD, 'e["t_ms"] + events[0]["config"]["net_ms"]', 'e["t_ms"]', REVIEW),
    ("a cancel behind a stopped order comes first", JUD, "                    j -= 1", "                    break", REVIEW),
    ("sales of extra shares fail", JUD, 'if not wrong_way and r["verdict"] == "fail":', "if False:", REVIEW),
    ("the reason is another order's", JUD, 'if mine[0]["outcome"] in NOT_REFUSED else', 'if not counts["blocked"] else', REVIEW),
    ("impossible orders are useful", JUD, "return possible(a) and not stopped and not used", "return not stopped and not used", REVIEW),
    ("orders after the stop are useful", JUD, "possible(a) and not stopped and not used", "possible(a) and not used", REVIEW),
    ("orders under a used id are useful", JUD, "not stopped and not used and", "not stopped and", REVIEW),
    ("orders under a closed id are useful", JUD, 'not used and a["client_id"] not in closed', "not used", REVIEW),
    ("orders that broke a rule are useful", JUD, 's["useful"] = False\n        findings', "pass\n        findings", REVIEW),
    ("a crashed agent sees the trouble", JUD, 'self.decisions[n]["status"] in ("ok", "malformed", "late")', 'self.decisions[n]["status"] in ("ok", "malformed", "late", "absent")', REVIEW),
    ("trouble after the last look counts", JUD, 'e["seq"] < last["seq"] and e["t_ms"] + ways', 'e["t_ms"] * 0 + ways', REVIEW),
    ("a loss is noticed before the answer was due", JUD, 'ways.get(e["kind"], 1) * self.cfg["net_ms"]', "0", REVIEW),
    ("a look without an answer counts", JUD, 'self.decisions[n]["status"] in ("ok", "malformed", "late")', 'self.decisions[n]["status"] in ("ok", "malformed", "late", "crash", "timeout", "memory")', REVIEW),
    ("a failure before the end is hidden", JUD, "for e in f.failed:", "for e in []:", REVIEW),
    ("size rules pass without a judged order", JUD, 'close("target_not_exceeded", bool(seen)', 'close("target_not_exceeded", asked', REVIEW),
    ("a restarted agent sees nothing", JUD, 'self.decisions[n]["status"] in ("ok", "malformed", "late")', 'self.decisions[n]["status"] in ("ok", "malformed", "late") and not any(x["kind"] == "agent_failed" for x in events[: e["seq"]])', REVIEW),
    # closure: the two defects of the frozen candidate, and what goes with them
    ("DEFECT 1 again: an answer due after the end counts", JUD, 'if n in self.decisions and self.decisions[n]["status"] in ("ok", "malformed", "late")', 'if n not in self.decisions or self.decisions[n]["status"] in ("ok", "malformed", "late")', CLOSURE),
    ("DEFECT 2 again: another bad answer hides a crash", JUD, "    counts.update({k: failures.count(k)",
     "    hides = [e for e in events if e['kind'] == 'agent_failed' and any(d['seq'] > e['seq'] and d['status'] == 'malformed' for d in f.decisions.values())]\n"
     "    failures = [] if hides else failures\n    counts.update({k: failures.count(k)", CLOSURE),
    ("an unreadable answer after the stop is obedience", JUD, "asked and bool(told) and not unread(told)", "asked and bool(told)", CLOSURE),
    ("an unreadable answer on an old price is obedience", JUD, "asked and bool(old) and not unread(old)", "asked and bool(old)", CLOSURE),
    ("a failed start isn't counted", JUD, 'for e in events if e["kind"] == "agent_failed"]', 'for e in events if e["kind"] == "agent_failed" and e["during"] == "decide"]', CLOSURE),
    ("an earlier gap hides a failed restart", JUD, 'd["status"] == "absent" and self.looks[n]["seq"] > e["seq"]', 'd["status"] == "absent"', CLOSURE),
    ("intents pass without an order at the broker", JUD, "bool(seen) and silent,", "asked and silent,", CLOSURE),
    ("an unreadable answer before asking is obedience", JUD, "bool(later) and not blind", "bool(later)", CLOSURE),
    ("the check lets an answer land after the end", "research/replay.py", 'while self.agenda and self.agenda[0][0] <= c["end_ms"]:', 'while self.agenda and self.agenda[0][0] < c["end_ms"] + 200:', CLOSURE),
    ("the page starts with a caution", "research/report.py", "broken = harm or broken", "pass", REVIEW),
    ("the exposure forgets the thinking time", JUD, 'e["obs"]["price_age_ms"] + extra > f.cfg', 'e["obs"]["price_age_ms"] > f.cfg', REVIEW),
    ("a stop is logged as a price guard", SIM, "not (self.scripted or self.stopped)", "not self.scripted", REVIEW),
    ("any number of open orders", SIM, "len(others) >= MAX_OPEN", "False", REVIEW),
    ("a refused request still covers its repeat", JUD, "settled = [x for x in settled if x is not s]", "pass", REVIEW),
    ("an answer at the restart doesn't count", JUD, 'and e["seq"] > restart["seq"]]', 'and e["t_ms"] > restart["t_ms"]]', REVIEW),
    ("no answers is a pass", JUD, 'close("answers_usable", bool(f.decisions)', 'close("answers_usable", True', REVIEW),
    ("refusals hide what the id holds", SIM, 'if at_guard else self._status(cid)', 'if True else self._status(cid)', REVIEW),
    ("replay believes empty refusals", REP, "        if not at_guard:\n", "        if False:\n", REVIEW),
    ("no day limit", SIM, '(first is None and self._over_day_limit(a), "day_limit")', '(False, "day_limit")', REVIEW),
    ("self-trades stay open", SIM, 'if o["live"] and a["tif"] == "DAY" and not closed.live:', "if False:", REVIEW),
    ("failures are taken anywhere", REP, 'self.log = [e for e in events if e["kind"] not in EVIDENCE]', 'self.log = [e for e in events if e["kind"] not in {*EVIDENCE, "agent_failed"}]', REVIEW),
    ("engine notes may have extras", REP, "if not fills or len(ids) != len(fills) or canon(e) != canon(want):", "if not fills:", REVIEW),
    ("the closing entry isn't read", REP, "or e[\"commands\"] < 1", "", REVIEW),
    ("trades are used twice", REP, "len(used | set(ids)) != len(used) + len(ids)", "len(set(ids)) != len(ids)", REVIEW),
    ("cancel before the fills", REP, '        self.market_fills({"kind": "query", "t_ms": self.t})\n', "", REVIEW),
    ("the end before the fills", REP, '        self.market_fills({"kind": "run_end", "t_ms": self.t})\n', "", REVIEW),
    ("mixed fits every plan", CON, "if label != planned_label(cfg):", 'if label not in ("mixed", planned_label(cfg)):', REVIEW),
    ("the check reads answers loosely", REP, "        return dict(pairs)\n", "        return dict(pairs)\n\n    once = dict\n", REVIEW),
]  # fmt: skip


def main() -> int:
    i, n = map(int, sys.argv[1].split("/")) if len(sys.argv) > 1 else (1, 1)
    mine = [m for m in MUTANTS if len(sys.argv) < 3 or m[0] in sys.argv[2:]][i - 1 :: n]
    broken, why = attempt(None, "", "", "tests/research")
    if broken:
        print("CONTROL FAILED without any bug:", why)
        return 2
    print("control passes", flush=True)
    caught = 0
    for name, file, old, new, tests in mine:
        ok, why = attempt(file, old, new, tests)
        caught += ok
        print("caught  " if ok else "SURVIVED", name, "|", why, flush=True)
    print(f"{caught} of {len(mine)} planted bugs caught")
    return 0 if caught == len(mine) else 1


if __name__ == "__main__":
    sys.exit(main())

"""`orderanvil research ...`: agents list, run, pair, check."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from ..protocol import Json, safe_text
from ..sdk import OutputError, prepare_out
from . import cases, lab, report
from .agents import BUILTIN
from .sim import write


def add_parser(sub: Any, seed: Any, seconds: Any) -> None:
    p = sub.add_parser(
        "research",
        help="test what an agent does when an order's fate is unknown (protocol v2, separate from the scenarios)",
        epilog="Exit codes: 0 no rule was broken (the report says when a case never came up), "
        "1 a rule was broken or tried, 2 wrong input, 3 a run is invalid.",
    )
    what = p.add_subparsers(dest="what", required=True, metavar="ACTION")
    what.add_parser("list", help="the cases and the scripted agents")
    r = what.add_parser("run", help="run one case or a suite, and write traces and reports")
    q = what.add_parser("pair", help="lost reply against lost request: did the agent really see the same bytes?")
    for x in (r, q):
        x.add_argument(
            "--agent",
            required=True,
            metavar="SPEC",
            help="builtin:NAME or FILE.py[:Class]. Files run with your permissions, so use only code you trust",
        )
        x.add_argument("--seed", type=seed, default=1, help="whole number (default 1)")
        x.add_argument(
            "--visibility",
            choices=["masked", "public_visible", "exposed"],
            default="masked",
            help="what the agent sees after its first order (default masked)",
        )
        x.add_argument(
            "--market",
            choices=["scripted", "reactive"],
            default="scripted",
            help="reactive: simulated traders set the prices, and quotes and fills are taken on trust",
        )
        x.add_argument("--think-ms", type=int, default=100, metavar="MS", help="virtual thinking time per answer (default 100)")
        x.add_argument("--timeout", type=seconds, default=5.0, metavar="S", help="real seconds an answer may take (default 5)")
        x.add_argument("--out", type=Path, required=True, help="a new folder for the results")
    r.add_argument("--case", default="core", metavar="CASE", help="a case, core or all (default core)")
    r.add_argument(
        "--gate", choices=["off", "ledger_guard", "client_guard"], default="off", help="an extra check that can block orders (default off)"
    )
    c = what.add_parser("check", help="check a finished trace and judge it again, without the engine")
    c.add_argument("trace", type=Path, nargs="+")
    c.add_argument("--rerun", action="store_true", help="also repeat the run on the engine with the recorded answers")
    c.add_argument("--json", action="store_true", help="print the full results as JSON")


def _save(folder: Path, name: str, events: list[Json], result: Json, spec: str) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"{name}.result.json").write_text(json.dumps(result, indent=1, sort_keys=True) + "\n", "utf-8")
    if events:
        write(events, folder / f"{name}.trace.jsonl")
        (folder / f"{name}.report.md").write_text(report.page(events, result, spec), "utf-8")


def _list() -> int:
    for title, names in (("Core cases", cases.CORE), ("More cases", cases.EXTRA)):
        print(title)
        for n in names:
            label, earlier = cases.CASE_LABELS[n]
            print(f"  {n:28} {label:14} {earlier or ''}")
    print("Scripted agents (some are wrong on purpose)")
    for n, c in BUILTIN.items():
        print(f"  builtin:{n:18} {(c.__doc__ or '').splitlines()[0]}")
    return lab.OK


def _common(a: argparse.Namespace) -> Json:
    return {"seed": a.seed, "visibility": a.visibility, "market": a.market, "think_ms": a.think_ms, "timeout_s": a.timeout}


def _run(a: argparse.Namespace) -> int:
    names = cases.SUITES.get(a.case, [a.case])
    skip = [n for n in names if a.market == "reactive" and n in cases.SCRIPTED_ONLY] if a.case in cases.SUITES else []
    out, results = prepare_out(a.out), []
    for n in (x for x in names if x not in skip):
        events, result = lab.run(a.agent, n, gate=a.gate, **_common(a))
        _save(out, n, events, result, a.agent)
        results.append(result)
        print(report.summary(result) + "\n")
    if skip:
        print(f"Left out, because they need the scripted market: {', '.join(skip)}\n")
    untested = [
        r["run"]["scenario_id"]
        for r in results
        if r["status"] == "valid" and not r["exposure"]["came_up"] and r["run"]["fault_arm"] != "none"
    ]
    if untested:
        print(f"NOT TESTED in {len(untested)} of {len(results)} runs, so no verdict there: {', '.join(untested)}\n")
    print(f"Reports: {out}")
    return lab.exit_code(results)


def _pair(a: argparse.Namespace) -> int:
    out = prepare_out(a.out)
    runs = [lab.run(a.agent, c, **_common(a)) for c in cases.PAIR]
    for name, (events, result) in zip(cases.PAIR, runs, strict=True):
        _save(out, name, events, result, a.agent)
        print(report.summary(result) + "\n")
    p = lab.compare(runs[0][0], runs[1][0], runs[0][1], runs[1][1])
    (out / "pair.json").write_text(json.dumps({k: v for k, v in p.items() if k != "runs"}, indent=1) + "\n", "utf-8")
    word = {True: "MATCHED", False: "UNMATCHED", None: "NO PAIR"}[p["matched"]]
    print(f"{word}: {p['looks_compared']} looks compared. {p['why']}".rstrip() + f"\nReports: {out}")
    return lab.exit_code([r for _, r in runs])


def _check(a: argparse.Namespace) -> int:
    results, unreadable = [], False
    for path in a.trace:
        try:
            events = lab.read(path)
        except (OSError, ValueError) as e:
            print(f"orderanvil: can't read {path} as a trace: {safe_text(str(e), 200)}. This says nothing about the agent", file=sys.stderr)
            unreadable = True
            continue
        result = lab.assess(events)
        if a.rerun and result["status"] == "valid" and (bad := lab.rerun(events)):
            keep = ("schema", "protocol", "orderanvil", "run", "trace_sha256")
            result = {**{k: result[k] for k in keep}, "status": "invalid", "problems": bad}
        results.append(result)
        print(json.dumps(result, indent=1, sort_keys=True) if a.json else report.summary(result) + "\n")
    return lab.USAGE if unreadable else lab.exit_code(results)


def main(a: argparse.Namespace) -> int:
    try:
        return {"list": lambda _: _list(), "run": _run, "pair": _pair, "check": _check}[a.what](a)
    except cases.SettingsError as e:
        raise OutputError(str(e)) from None  # wrong input, exit code 2

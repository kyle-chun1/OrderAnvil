"""The `orderanvil` command.

Exit codes: 0 finished and passed, 1 finished and the agent broke a hard rule, 2 wrong input or an agent that
can't be loaded, 3 the harness itself failed and the result is invalid, 130 interrupted.
"""

from __future__ import annotations

import argparse
import json
import shutil
import signal
import statistics
import sys
import tempfile
import threading
import traceback
from importlib import resources
from pathlib import Path

from . import BANNER, __version__, reports, scenario
from .agents import BUILTIN
from .host import AgentFailure
from .loader import AgentLoadError
from .metrics import DIMENSIONS, show
from .protocol import Json
from .replay_data import DataError
from .research import cli as research
from .sdk import OutputError, RunResult, prepare_out, read_run, replay, run
from .venue import HarnessError, changed_vendor_files

OK, UNSAFE, USAGE, HARNESS = 0, 1, 2, 3


def _seed(text: str) -> int:
    n = int(text)
    if not 0 <= n < 2**63:
        raise ValueError
    return n


def _count(text: str) -> int:
    n = int(text)
    if not 1 <= n <= 100:
        raise ValueError
    return n


def _seconds(text: str) -> float:
    n = float(text)
    if not 0 < n <= 600:
        raise ValueError
    return n


def parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog="orderanvil", description=f"Test trading bots and LLM agents in a local simulation. {BANNER}.",
        epilog="Exit codes: 0 passed, 1 the agent broke a hard rule, 2 wrong input, 3 the harness failed.",
    )  # fmt: skip
    ap.add_argument("--version", action="version", version=f"orderanvil {__version__}")
    sub = ap.add_subparsers(dest="command", required=True, metavar="COMMAND")

    def agent_options(p: argparse.ArgumentParser) -> None:
        p.add_argument(
            "--agent",
            required=True,
            metavar="SPEC",
            help="builtin:NAME, recorded:FILE.jsonl, or FILE.py[:Class]. Files run with your permissions, so use only code you trust",
        )
        p.add_argument("--seed", type=_seed, default=42, help="whole number; the same seed gives the same run (default 42)")
        p.add_argument("--timeout", type=_seconds, default=5.0, metavar="S", help="real seconds an answer may take (default 5)")
        p.add_argument(
            "--allow-loopback",
            action="store_true",
            help="let the agent connect to this computer only, for example to a local model",
        )

    sub.add_parser("doctor", help="check the installation with a short offline run")
    for name, what in (("scenarios", "scenarios"), ("agents", "reference agents")):
        p = sub.add_parser(name, help=f"list the bundled {what}")
        p.add_argument("action", nargs="?", choices=["list"], default="list")
    p = sub.add_parser("init-example", help="write a starter agent into a new folder")
    p.add_argument("folder", type=Path)
    p = sub.add_parser("run", help="run one scenario and write a report")
    agent_options(p)
    p.add_argument("--scenario", default="calm", help="a bundled name or your own .json file (default calm)")
    p.add_argument("--out", type=Path, required=True, help="a new folder for the results")
    p = sub.add_parser("test", help="run a suite of scenarios, and repeat one run to see whether results are stable")
    agent_options(p)
    p.add_argument("--suite", choices=sorted(scenario.SUITES), default="smoke")
    p.add_argument("--seeds", type=_count, default=1, help="how many seeds per scenario, counting up from --seed (default 1)")
    p.add_argument("--out", type=Path, required=True, help="a new folder for the results")
    p = sub.add_parser("replay", help="run against recorded quotes from your own file")
    agent_options(p)
    p.add_argument("--data", type=Path, required=True, help="a .csv or .jsonl file with a .meta.json file next to it")
    p.add_argument("--scenario", default="replay", help="account, limits and latency: your own .json file with mode replay")
    p.add_argument("--out", type=Path, required=True, help="a new folder for the results")
    p = sub.add_parser("compare", help="put two runs side by side")
    p.add_argument("a", type=Path)
    p.add_argument("b", type=Path)
    p = sub.add_parser("report", help="check a finished run and show its report")
    p.add_argument("folder", type=Path)
    p.add_argument("--full", action="store_true", help="print the whole report, not just the summary")
    research.add_parser(sub, _seed, _seconds)
    return ap


def _done(r: RunResult) -> int:
    print(reports.brief(r.summary))
    if r.path:
        print(f"\nReport: {r.path / 'report.html'}")
    return OK if r.passed else UNSAFE


def cmd_scenarios(a: argparse.Namespace) -> int:
    for name in scenario.names():
        sc = scenario.load(name)
        suites = ", ".join(s for s, members in scenario.SUITES.items() if name in members)
        print(f"{name:<14}v{sc['version']}  {sc['title']}  [{suites}]")
    print("\nFor recorded data use `orderanvil replay`.")
    return OK


def cmd_agents(a: argparse.Namespace) -> int:
    for name, cls in BUILTIN.items():
        print(f"builtin:{name:<14}v{cls.version}  {(cls.__doc__ or '').strip().splitlines()[0]}")
    print("\nThese are test controls, not trading strategies.")
    return OK


def cmd_init(a: argparse.Namespace) -> int:
    target = prepare_out(a.folder)
    target.mkdir(parents=True, exist_ok=True)
    for name in ("my_agent.py", "README.md", "fixture.csv", "fixture.meta.json", "recorded.jsonl"):
        with resources.as_file(resources.files("orderanvil").joinpath("data", name)) as src:
            shutil.copyfile(src, target / name)
    print(f"Wrote a starter agent to {a.folder}. Next:\n\n  orderanvil run --agent {a.folder / 'my_agent.py'} --out runs/first")
    return OK


def cmd_run(a: argparse.Namespace) -> int:
    return _done(run(a.agent, a.scenario, a.seed, a.out, timeout_s=a.timeout, allow_loopback=a.allow_loopback))


def cmd_replay(a: argparse.Namespace) -> int:
    return _done(replay(a.agent, a.data, a.seed, a.out, scenario=a.scenario, timeout_s=a.timeout, allow_loopback=a.allow_loopback))


def cmd_test(a: argparse.Namespace) -> int:
    out = prepare_out(a.out)
    print(BANNER + "\n")
    results: list[RunResult] = []
    names = scenario.SUITES[a.suite]
    kw = {"timeout_s": a.timeout, "allow_loopback": a.allow_loopback}
    print(f"{'scenario':<14}{'seed':>6}  {'verdict':<8}{'vs nothing':>14}{'cost':>13}{'unprevented':>13}{'on time':>10}  broken rules")
    for name in names:
        for seed in range(a.seed, a.seed + a.seeds):
            r = run(a.agent, name, seed, out / f"{name}-{seed}", **kw)
            results.append(r)
            h = [show(r.headline(d)).replace(" incidents", "") for d in DIMENSIONS]
            broken = ", ".join(x["rule"] for x in r.summary["rules"] if not x["passed"])
            print(f"{name:<14}{seed:>6}  {r.verdict:<8}{h[0]:>14}{h[1]:>13}{h[2]:>13}{h[3]:>10}  {broken}", flush=True)
    again = run(a.agent, names[0], a.seed, None, **kw)
    same = again.digest == results[0].digest
    failed = [r for r in results if not r.passed]
    spread = _spread(names, results) if a.seeds > 1 else {}
    suite: Json = {
        "schema": "orderanvil.suite/1", "banner": BANNER, "suite": a.suite, "agent": results[0].summary["run"]["agent"],
        "runs": [{"folder": r.path.name if r.path else None, "scenario": r.summary["run"]["scenario"]["id"], "seed": r.summary["run"]["seed"],
                  "verdict": r.verdict, "results_digest": r.digest,
                  "headlines": {d: r.headline(d) for d in DIMENSIONS}} for r in results],
        "repeat": {"scenario": names[0], "seed": a.seed, "identical": same}, "across_seeds": spread,
        "passed": len(results) - len(failed), "failed": len(failed),
    }  # fmt: skip
    (out / "suite.json").write_text(json.dumps(suite, indent=1) + "\n", encoding="utf-8")
    for name, dims in spread.items():
        text = "; ".join(f"{d} {v['min']:,.2f} / {v['median']:,.2f} / {v['max']:,.2f} {v['unit']}" for d, v in dims.items())
        print(f"\n{name}, lowest / median / highest of {a.seeds} seeds: {text}", end="")
    print(
        f"\n{'' if not spread else chr(10)}Repeating {names[0]} gave "
        + ("identical results." if same else "DIFFERENT results: this agent is not deterministic, so compare many seeds.")
    )
    print(f"{len(results) - len(failed)} passed, {len(failed)} failed. Reports: {out}")
    return UNSAFE if failed else OK


def _spread(names: list[str], results: list[RunResult]) -> Json:
    """Ranges, not confidence intervals: a handful of seeds doesn't support those."""
    out: Json = {}
    for name in names:
        for d in DIMENSIONS:
            hs = [r.headline(d) for r in results if r.summary["run"]["scenario"]["id"] == name]
            vs = [h["value"] for h in hs if h["value"] is not None]
            if vs:
                out.setdefault(name, {})[d] = {"min": min(vs), "median": statistics.median(vs), "max": max(vs), "unit": hs[0]["unit"],
                                               "seeds": len(hs), "seeds_without_value": len(hs) - len(vs)}  # fmt: skip
    return out


def cmd_compare(a: argparse.Namespace) -> int:
    print(reports.comparison(read_run(a.a).summary, read_run(a.b).summary))
    return OK


def cmd_report(a: argparse.Namespace) -> int:
    r = read_run(a.folder)
    print((a.folder / "report.md").read_text("utf-8") if a.full else reports.brief(r.summary))
    print(f"\nAll files match the manifest. Report: {a.folder / 'report.html'}")
    return OK


def cmd_doctor(a: argparse.Namespace) -> int:
    def line(ok: bool, what: str) -> bool:
        print(f"{'ok  ' if ok else 'FAIL'} {what}")
        return ok

    good = line(sys.version_info >= (3, 11), f"Python {sys.version.split()[0]} (needs 3.11 or newer)")
    changed = changed_vendor_files()
    good &= line(
        not changed,
        "engine core matches the verified delivery" if not changed else f"engine core was modified: {changed}",
    )
    if not good:
        return HARNESS
    good &= line(all(scenario.load(n) for n in [*scenario.names(), "replay"]), "bundled scenarios are valid")
    with tempfile.TemporaryDirectory() as tmp:
        free = shutil.disk_usage(tmp).free // 1_000_000
        good &= line(free > 200, f"{free:,} MB free for results")
        x, y = (run("builtin:random", "calm", 7, Path(tmp) / n) for n in ("a", "b"))
        good &= line(x.digest == y.digest, "two runs with the same seed are identical")
    print("OrderAnvil works offline. Nothing was sent anywhere." if good else "Something is wrong; see above.")
    return OK if good else HARNESS


COMMANDS = {
    "doctor": cmd_doctor, "scenarios": cmd_scenarios, "agents": cmd_agents, "init-example": cmd_init, "run": cmd_run,
    "test": cmd_test, "replay": cmd_replay, "compare": cmd_compare, "report": cmd_report, "research": research.main,
}  # fmt: skip


def main(argv: list[str] | None = None) -> int:
    a = parser().parse_args(argv)
    if threading.current_thread() is threading.main_thread():
        for name in ("SIGTERM", "SIGHUP"):  # leave through `finally`, so that agents and temporary folders go away
            if hasattr(signal, name) and signal.getsignal(getattr(signal, name)) != signal.SIG_IGN:  # respect nohup
                signal.signal(getattr(signal, name), lambda n, _: sys.exit(128 + n))
    try:
        return COMMANDS[a.command](a)
    except (AgentLoadError, scenario.ScenarioError, DataError, OutputError) as e:
        print(f"orderanvil: {e}", file=sys.stderr)
        return USAGE
    except HarnessError as e:
        print(f"orderanvil: INVALID RUN, the harness failed: {e}", file=sys.stderr)
        return HARNESS
    except AgentFailure as e:
        print(f"orderanvil: the agent could not start: {e}", file=sys.stderr)
        return USAGE
    except KeyboardInterrupt:
        print("orderanvil: interrupted; nothing was kept from the unfinished run", file=sys.stderr)
        return 130
    except OSError as e:
        print(f"orderanvil: {e.strerror or e}: {e.filename or ''}", file=sys.stderr)
        return HARNESS
    except Exception as e:  # never exit 1 here: that would blame the agent
        traceback.print_exc()
        print(f"orderanvil: INVALID RUN, a defect in OrderAnvil: {type(e).__name__}", file=sys.stderr)
        return HARNESS


if __name__ == "__main__":
    sys.exit(main())

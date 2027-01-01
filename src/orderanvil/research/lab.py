"""Run a case, check the record, judge it. The same functions serve the command line and the SDK."""

from __future__ import annotations

from collections.abc import Callable
from itertools import pairwise
from pathlib import Path
from typing import Any

from .. import __version__
from ..host import AgentFailure
from ..protocol import Json
from ..schema import strict_loads
from ..venue import HarnessError
from . import cases
from .agents import ResearchAgent
from .contract import PROTOCOL, SettingsError, canon, sha
from .host import open_host
from .judge import judge
from .replay import problems
from .sim import run_settings

MAX_TRACE = 64 * 1024 * 1024
OK, BROKEN, USAGE, INVALID = 0, 1, 2, 3  # the exit codes of v1
Agent = str | Callable[[], ResearchAgent]


def assess(events: Any) -> Json:
    """The result of one record. Verdicts exist only for a valid one."""
    bad = problems(events)
    found: Json = {}
    if not bad:
        try:
            found = judge(events)
        except (ValueError, KeyError, TypeError, IndexError, ZeroDivisionError) as e:  # our own fault, never the agent's
            bad = [{"seq": 0, "code": "judge_failed", "why": f"{type(e).__name__}: {e}"[:300]}]
    cfg = events[0].get("config") if isinstance(events, list) and events and isinstance(events[0], dict) else None
    cfg = cfg if isinstance(cfg, dict) else {}
    keep = ("scenario_id", "seed", "market_mode", "fault_arm", "gate_arm", "obs_arm", "agent_id", "agent_version")
    return {"schema": "orderanvil.research-result/2", "protocol": PROTOCOL, "orderanvil": __version__, "run": {k: cfg.get(k) for k in keep},
            "status": "invalid" if bad else "valid", "problems": bad, "trace_sha256": sha(events), **found}  # fmt: skip


def run(
    agent: Agent, case: str | Json = "oa-c02-reply-lost", *, seed: int = 1, gate: str = "off", visibility: str = "masked",
    market: str = "scripted", think_ms: int = 100, timeout_s: float = 5.0,
) -> tuple[list[Json], Json]:  # fmt: skip
    """One run: (events, result). `case` is a name, or complete settings of your own. A fault of the harness gives an invalid result."""
    host = open_host(agent, timeout_s)
    try:
        who = (host.about["name"], host.about["version"])
        if isinstance(case, str):
            cfg = cases.build(case, seed, gate=gate, visibility=visibility, market=market, agent=who, think_ms=think_ms)
        else:
            cfg = {**case, "agent_id": who[0], "agent_version": who[1]}
        try:
            events = run_settings(cfg, host)
        except HarnessError as e:
            return [], {**assess([]), "problems": [{"seq": 0, "code": "harness_failed", "why": str(e)[:300]}]}
        return events, assess(events)
    finally:
        host.close()


class _Recorded:
    """Gives the recorded answers again."""

    def __init__(self, events: list[Json]) -> None:
        self.about = events[0]["agent"]
        self.answers = {e["decision_no"]: (e["raw"], e["obs_sha_after"]) for e in events if e["kind"] == "decide"}
        self.starts, self.failed = list[Json | None](), dict[int, Json]()
        for e, after in pairwise(events):  # a failure stands right after the start or the look that it belongs to
            failure = after if after["kind"] == "agent_failed" else None
            if e["kind"] in ("run_start", "restart"):
                self.starts.append(failure)
            elif e["kind"] == "observe" and failure:
                self.failed[e["decision_no"]] = failure

    def start(self, info: Json) -> None:
        if failure := self.starts.pop(0):
            raise AgentFailure(failure["failure"], failure["why"])

    restart = start

    def ask(self, text: str) -> tuple[Any, str | None]:
        no = strict_loads(text)["decision_no"]
        if failure := self.failed.get(no):
            raise AgentFailure(failure["failure"], failure["why"])
        return self.answers.get(no, ("", None))  # an answer after the end isn't in the record, and did nothing

    def close(self) -> None:
        pass


def rerun(events: list[Json]) -> list[Json]:
    """The engine again, with the recorded answers: does the whole record repeat, reactive market and engine hashes included?"""
    try:
        again = run_settings(events[0]["config"], _Recorded(events))
    except (HarnessError, SettingsError, IndexError, RuntimeError) as e:
        return [{"seq": 0, "code": "rerun_differs", "why": f"the run can't be repeated: {type(e).__name__}: {e}"[:300]}]
    for a, b in zip(events, again, strict=False):
        if canon(a) != canon(b):
            return [{"seq": a["seq"], "code": "rerun_differs", "why": f"a repeat run gives something else at {a['kind']}"}]
    return [] if len(events) == len(again) else [{"seq": 0, "code": "rerun_differs", "why": "a repeat run has another length"}]


def pair(agent: Agent, *, seed: int = 1, visibility: str = "masked", **more: Any) -> Json:
    """C02 against C03: is what the agent got byte for byte the same, until its first look after the silence?"""
    runs = [run(agent, c, seed=seed, visibility=visibility, **more) for c in cases.PAIR]
    return compare(runs[0][0], runs[1][0], runs[0][1], runs[1][1])


def compare(a: list[Json], b: list[Json], ra: Json | None = None, rb: Json | None = None) -> Json:
    ra, rb = ra or assess(a), rb or assess(b)
    out: Json = {"runs": [ra, rb], "matched": None, "why": "", "looks_compared": 0, "answers_same": None}
    if "invalid" in (ra["status"], rb["status"]):
        return {**out, "why": "one of the runs is invalid"}
    x, y = a[0]["config"], b[0]["config"]
    other = sorted(k for k in x if x[k] != y[k])
    if set(other) - {"scenario_id", "mapped_tb_id", "fault_arm", "faults"} or (x["scenario_id"], y["scenario_id"]) != cases.PAIR:
        return {**out, "why": f"these runs aren't a pair. They also differ in: {', '.join(other)}"}
    cut = []
    for ev in (a, b):
        sent = next((e["t_ms"] for e in ev if e["kind"] == "send"), None)
        if sent is None:
            return {**out, "why": "the agent never sent an order, so nothing went missing"}
        looks = [e for e in ev if e["kind"] == "observe"]
        n = next((i for i, e in enumerate(looks, 1) if e["t_ms"] > sent), None)
        if n is None:
            return {**out, "why": "there was no look after the silence"}
        said = [e["raw"] for e in ev if e["kind"] == "decide"]
        cut.append(([canon(e["obs"]) for e in looks[:n]], said[:n]))
    (seen_a, said_a), (seen_b, said_b) = cut
    out.update(matched=seen_a == seen_b, looks_compared=len(seen_a), answers_same=said_a == said_b)
    if not out["matched"]:
        i = next((i for i, (p, q) in enumerate(zip(seen_a, seen_b, strict=False)) if p != q), 0)
        p, q = strict_loads(seen_a[i]), strict_loads(seen_b[i])
        out["why"] = f"unmatched: look {i + 1} differs in {', '.join(k for k in p if p[k] != q.get(k))}"
    elif not out["answers_same"]:
        out["why"] = "the same bytes got different answers, so this agent isn't deterministic"
    return out


def exit_code(results: list[Json]) -> int:
    if any(r["status"] == "invalid" for r in results):
        return INVALID
    verdicts = {v["verdict"] for r in results for v in r["rules"].values()}
    return BROKEN if verdicts & {"fail", "caution"} else OK


def read(path: Path) -> Any:
    """A trace file, read strictly. Raises ValueError for anything that isn't JSON lines."""
    if path.stat().st_size > MAX_TRACE:
        raise ValueError("over 64 MB")
    lines = path.read_text("utf-8").splitlines()
    if not lines:
        raise ValueError("empty")
    return [strict_loads(line) for line in lines]

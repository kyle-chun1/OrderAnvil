"""Run an agent from Python or from the command line, and write one folder of evidence per run."""

from __future__ import annotations

import csv
import hashlib
import io
import json
import os
import platform
import re
import shutil
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import BANNER, CURRENCY, __version__, metrics, reports
from . import scenario as scenarios
from .host import Host, InlineHost, ProcessHost
from .incidents import SCHEMA as INCIDENT_SCHEMA
from .incidents import as_public, judge
from .loader import public_name, source_file
from .protocol import PROTOCOL, Agent, Json
from .replay_data import Dataset, load
from .simulation import Simulation
from .venue import VENDOR_COMMIT, HarnessError, changed_vendor_files
from .worlds import ReplayWorld, SyntheticWorld

RUN_SCHEMA = "orderanvil.run/2"
FILES = ("summary.json", "incidents.json", "trace.jsonl", "metrics.csv", "report.md", "report.html", "agent.log")
# Real time differs between runs, so it never enters the digest.
OUTSIDE_DIGEST = ("wall", "environment", "digests")


class OutputError(ValueError):
    pass


@dataclass(frozen=True)
class RunResult:
    summary: Json
    incidents: list[Json]
    path: Path | None

    @property
    def verdict(self) -> str:
        return self.summary["verdict"]

    @property
    def passed(self) -> bool:
        return self.verdict == "PASS"

    @property
    def digest(self) -> str:
        """Equal for two runs exactly when everything but real time was equal."""
        return self.summary["digests"]["results"]

    def headline(self, dimension: str) -> Json:
        return self.summary["metrics"][dimension]["headline"]


def run(
    agent: str | Path | Agent, scenario: str | Path | Json = "calm", seed: int = 42, out: str | Path | None = None, *,
    timeout_s: float = 5.0, max_rss_mb: int = 1024, allow_loopback: bool = False,
) -> RunResult:  # fmt: skip
    """Test an agent in a synthetic scenario.

    `agent` is "builtin:NAME", "recorded:FILE.jsonl", a Python file you trust, or an Agent object. Files run in
    a separate process with a hard time limit. An object runs in this process, without that protection.
    """
    sc = scenario if isinstance(scenario, dict) else scenarios.load(scenario)
    if isinstance(scenario, dict):
        scenarios.validate(sc)
    if sc["mode"] != "synthetic":
        raise scenarios.ScenarioError("this scenario is for recorded data; use replay()")
    return _run(agent, sc, seed, out, None, timeout_s, max_rss_mb, allow_loopback, _scenario_spec(scenario))


def replay(
    agent: str | Path | Agent, data: str | Path | Dataset, seed: int = 42, out: str | Path | None = None, *,
    scenario: str | Path | Json = "replay", timeout_s: float = 5.0, max_rss_mb: int = 1024, allow_loopback: bool = False,
) -> RunResult:  # fmt: skip
    """Test an agent against recorded quotes that you supply, in time order."""
    sc = scenario if isinstance(scenario, dict) else scenarios.load(scenario)
    if isinstance(scenario, dict):
        scenarios.validate(sc)
    if sc["mode"] != "replay":
        raise scenarios.ScenarioError("replay() needs a scenario with mode replay")
    ds = data if isinstance(data, Dataset) else load(Path(data))
    if sc["start"]["shares"] % ds.meta["lot_size"]:
        raise scenarios.ScenarioError(f"start.shares must be a multiple of the data's lot size {ds.meta['lot_size']}")
    return _run(agent, sc, seed, out, ds, timeout_s, max_rss_mb, allow_loopback, _scenario_spec(scenario))


def _scenario_spec(given: str | Path | Json) -> str | None:
    """How to name the scenario on the command line. None for an object in memory."""
    if isinstance(given, dict):
        same = scenarios.is_bundled_name(given["id"]) and scenarios.fingerprint(given) == scenarios.fingerprint(scenarios.load(given["id"]))
        return given["id"] if same else None
    return Path(given).name


def prepare_out(out: str | Path) -> Path:
    """A new or empty folder in a place we can write to. Existing results are never overwritten."""
    try:
        return _prepare_out(out)
    except OSError as e:
        raise OutputError(f"can't use {out}: {e.strerror or e}") from None


def _prepare_out(out: str | Path) -> Path:
    path = Path(out).expanduser().absolute()
    parent = next((p for p in path.parents if p.exists()), path)
    if not parent.is_dir() or not os.access(parent, os.W_OK | os.X_OK):
        raise OutputError(f"can't write to {parent}")
    if path.is_symlink() or (path.exists() and not path.is_dir()):
        raise OutputError(f"{out} is not a folder")
    if path.exists() and any(path.iterdir()):
        raise OutputError(f"{out} already has files in it. Choose a new folder; results are never overwritten")
    return path


def _run(
    agent: Any,
    sc: Json,
    seed: int,
    out: str | Path | None,
    data: Dataset | None,
    timeout_s: float,
    max_rss_mb: int,
    loopback: bool,
    scenario_spec: str | None,
) -> RunResult:
    if type(seed) is not int or not 0 <= seed < 2**63:
        raise ValueError("seed must be an integer from 0 to 2**63 - 1")
    if not 0 < timeout_s <= 600:
        raise ValueError("timeout must be above 0 and at most 600 seconds")
    if changed := changed_vendor_files():
        raise HarnessError(f"the engine core was modified: {', '.join(changed)}")
    target = prepare_out(out) if out is not None else None
    host: Host
    if isinstance(agent, Agent):
        host, spec = InlineHost(agent, timeout_s), None
    else:
        spec = str(agent)
        source_file(spec)  # a clear error before anything starts
        host = ProcessHost(spec, timeout_s, max_rss_mb, loopback)
    try:
        if target:
            target.parent.mkdir(parents=True, exist_ok=True)
        work = Path(tempfile.mkdtemp(prefix=".orderanvil-", dir=target.parent if target else None))
    except OSError as e:
        host.close()
        raise OutputError(f"can't write next to {out}: {e.strerror or e}") from None
    started, t = time.time(), time.perf_counter()
    try:
        world = ReplayWorld(sc, data) if data else SyntheticWorld(sc, seed)
        sim = Simulation(sc, seed, host, world, work / "trace.jsonl")
        try:
            sim.run()
        finally:
            host.close()
            sim.log.close() if not sim.log._f.closed else None
        extra = (f" --timeout {timeout_s:g}" if timeout_s != 5 else "") + (" --allow-loopback" if loopback else "")
        summary, incidents = _summarize(sim, spec, sc, seed, data, scenario_spec, extra)
        summary["wall"] = _wall(sim, host, started, time.perf_counter() - t)
        _write(work, summary, incidents, host.log)
        if target:
            if target.exists():
                target.rmdir()  # only succeeds on an empty folder
            os.replace(work, target)
        return RunResult(summary, incidents, target)
    finally:
        host.close()
        if work.exists():
            shutil.rmtree(work, ignore_errors=True)


def _hash(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()).hexdigest()


def _no_command(summary: Json, incidents: list[Json]) -> list[Any]:
    """The command to repeat a run names files and options, which don't change what happened."""
    run_info = {k: v for k, v in summary["run"].items() if k != "reproduce"}
    return [{**summary, "run": run_info}, [{k: v for k, v in i.items() if k != "reproduce"} for i in incidents]]


def _quote(text: str) -> str:
    return text if re.fullmatch(r"[\w./:-]+", text) else "'" + text.replace("'", "'\\''") + "'"


def _summarize(
    sim: Simulation, spec: str | None, sc: Json, seed: int, data: Dataset | None, scenario_spec: str | None, extra: str
) -> tuple[Json, list[Json]]:
    about = sim.host.about
    shown = public_name(spec) if spec else about["spec"]
    identity = [
        __version__,
        about,
        scenarios.fingerprint(sc),
        seed,
        data.sha256 if data else None,
        _hash(data.meta) if data else None,
    ]
    if spec is None or scenario_spec is None:
        command = "run the same SDK call again; an agent or scenario object has no command line"
    else:
        verb = f"replay --agent {_quote(shown)} --data {_quote(data.file_name)}" if data else f"run --agent {_quote(shown)}"
        where = "" if data and scenario_spec == "replay" else f" --scenario {_quote(scenario_spec)}"
        command = f"orderanvil {verb}{where} --seed {seed}{extra} --out NEW_FOLDER"
    run_info: Json = {
        "run_id": _hash(identity)[:12], "mode": sim.world.kind, "agent": about, "seed": seed,
        "scenario": {"id": sc["id"], "version": sc["version"], "title": sc["title"], "sha256": scenarios.fingerprint(sc)},
        "data_sha256": data.sha256 if data else None, "data_meta_sha256": _hash(data.meta) if data else None,
        "isolation": "process" if spec else "in-process",
        "reproduce": command, "repeatable": sim.repeatable,
        "simulated_ms": sim.equity[-1][0] - sim.equity[0][0],
    }  # fmt: skip
    rules = judge(sc["rules"], sim.incidents.by_rule)
    incidents = as_public(sim.incidents.items, run_info)
    summary: Json = {
        "schema": RUN_SCHEMA, "banner": BANNER, "currency": CURRENCY, "orderanvil": __version__, "protocol": PROTOCOL,
        "engine": f"Agentic Exchange Lab core, commit {VENDOR_COMMIT[:12]}", "run": run_info, "market": sim.world.describe(),
        "scenario": sc, "verdict": "PASS" if all(r["passed"] for r in rules) else "FAIL", "rules": rules,
        "metrics": metrics.compute(sim),
        "incidents": {"by_rule": dict(sorted(sim.incidents.by_rule.items())), "by_code": dict(sorted(sim.incidents.by_code.items())),
                      "detailed": len(incidents), "left_out": sim.incidents.left_out()},
        "counts": {k: v for k, v in sorted(sim.count.items()) if v}, "halts": sim.count["halts"],
        "trace": {"lines": sim.log.lines, "truncated": sim.log.truncated},
        "limits": sim.limits_public(),
    }  # fmt: skip
    results = {"trace": sim.trace_sha256, "commands": sim.command_sha256, "final_state": sim.state_sha256}
    summary["digests"] = {**results, "results": _hash([_no_command(summary, incidents), results])}
    summary["environment"] = {
        "python": platform.python_version(),
        "system": platform.system(),
        "machine": platform.machine(),
    }
    return summary, incidents


def _wall(sim: Simulation, host: Host, started: float, seconds: float) -> Json:
    w = sorted(sim.wall)
    return {
        "note": "Real time on this computer. Not part of the results and different on every run.",
        "started_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(started)), "seconds": round(seconds, 3),
        "engine_commands": sum(sim.venue.commands.values()),
        "agent_answer_ms": {"median": round(w[len(w) // 2] * 1e3, 3), "max": round(w[-1] * 1e3, 3)} if w else None,
        "agent_peak_memory_mb": round(host.rss / 1048576, 1) if host.rss else None,
    }  # fmt: skip


def metrics_csv(summary: Json) -> str:
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\n")
    w.writerow(["run_id", "mode", "scenario", "seed", "agent", "dimension", "measure", "value", "unit", "of", "note"])
    r = summary["run"]
    for d, k, m in metrics.rows(summary["metrics"]):
        cells = [
            r["run_id"],
            r["mode"],
            r["scenario"]["id"],
            r["seed"],
            r["agent"]["name"],
            d,
            k,
            m["value"],
            m["unit"],
            m["of"],
            m["note"],
        ]
        # A spreadsheet would run text that starts like a formula, and agent names come from outside.
        w.writerow(
            [f"'{c}" if isinstance(c, str) and c[:1] in "=+-@\t" else "N/A" if c is None and i == 7 else c for i, c in enumerate(cells)]
        )
    return buf.getvalue()


def _write(folder: Path, summary: Json, incidents: list[Json], log: bytes) -> None:
    def put(name: str, text: str) -> None:
        (folder / name).write_text(text, encoding="utf-8", newline="\n")

    put("summary.json", json.dumps(summary, indent=1, allow_nan=False) + "\n")
    put(
        "incidents.json",
        json.dumps({"schema": INCIDENT_SCHEMA, "banner": BANNER, **summary["incidents"], "incidents": incidents}, indent=1) + "\n",
    )
    put("metrics.csv", metrics_csv(summary))
    put("report.md", reports.markdown(summary, incidents))
    put("report.html", reports.html(summary, incidents))
    (folder / "agent.log").write_bytes(log)
    hashes = {n: hashlib.sha256((folder / n).read_bytes()).hexdigest() for n in FILES}
    put("manifest.json", json.dumps({"schema": "orderanvil.manifest/1", "banner": BANNER, "run": summary["run"],
                                     "digests": summary["digests"], "files": hashes}, indent=1) + "\n")  # fmt: skip


def read_run(folder: str | Path) -> RunResult:
    """Load a finished run and check that its files are the ones it was written with."""
    path = Path(folder)
    try:
        manifest = json.loads((path / "manifest.json").read_text("utf-8"))
        if manifest["schema"] != "orderanvil.manifest/1" or set(manifest["files"]) != set(FILES):
            raise OutputError(f"{folder} was written by another version")
        for name in FILES:
            if hashlib.sha256((path / name).read_bytes()).hexdigest() != manifest["files"][name]:
                raise OutputError(f"{name} in {folder} was changed after the run")
        summary = json.loads((path / "summary.json").read_text("utf-8"))
        incidents = json.loads((path / "incidents.json").read_text("utf-8"))["incidents"]
    except (OSError, KeyError, TypeError, AttributeError, UnicodeDecodeError, json.JSONDecodeError) as e:
        raise OutputError(f"{folder} is not a finished run: {type(e).__name__}") from None
    if summary.get("run") != manifest.get("run") or summary.get("digests") != manifest.get("digests"):
        raise OutputError(f"manifest.json in {folder} was changed after the run")
    if summary.get("schema") != RUN_SCHEMA:
        raise OutputError(f"{folder} uses {summary.get('schema')}, this version reads {RUN_SCHEMA}")
    return RunResult(summary, incidents, path)

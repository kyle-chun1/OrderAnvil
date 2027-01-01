"""Agents and data that tests can script."""

from __future__ import annotations

import json
from pathlib import Path

import orderanvil
from orderanvil import Agent, scenario
from orderanvil.replay_data import COLUMNS

FIXTURE = Path(orderanvil.__file__).parent / "data" / "fixture.csv"


class Script(Agent):
    """Returns plan[n] for observation n, or plan as a function of the observation. Keeps what it saw."""

    name, version = "script", "1"

    def __init__(self, plan):
        self.plan, self.seen, self.infos = plan, [], []

    def on_start(self, info):
        self.infos.append(info)

    def decide(self, obs):
        self.seen.append(obs)
        return self.plan(obs) if callable(self.plan) else self.plan.get(obs.number, [])


def changed(name="calm", **kw):
    """A bundled scenario with some fields replaced; dicts are merged."""
    sc = scenario.load(name)
    for k, v in kw.items():
        sc[k] = {**sc[k], **v} if isinstance(v, dict) and isinstance(sc.get(k), dict) else v
    return sc


QUIET = {
    "population": {"provider": 0, "investor": 0, "noise": 0},
    "symbols": [{"symbol": "LAB-A", "ref_ticks": 10_000, "lot": 1, "vol_bps": 0}],
}


def write_data(folder: Path, rows, name="data.csv", **meta) -> Path:
    path = folder / name
    if name.endswith(".csv"):
        path.write_text("\n".join([",".join(COLUMNS), *rows]) + "\n")
    else:
        path.write_text("\n".join(json.dumps(r) for r in rows) + "\n")
    base = json.loads(FIXTURE.with_suffix(".meta.json").read_text())
    path.with_suffix(".meta.json").write_text(json.dumps({**base, **meta}))
    return path


def codes(r):
    return r.summary["incidents"]["by_code"]

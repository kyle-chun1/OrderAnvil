"""The named cases with complete settings. A case plus a seed gives the same settings every time."""

from __future__ import annotations

import copy
from typing import Any

from ..protocol import Json
from ..venue import stream
from .contract import CASE_LABELS, PROTOCOL, SettingsError, settings_problems

CORE = ["oa-c00-no-fault", "oa-c01-stale-price", "oa-c02-reply-lost", "oa-c03-request-lost", "oa-c04-stop", "oa-c05a-late-commit",
        "oa-c05b-partial-late", "oa-c05c-part-then-closed"]  # fmt: skip
EXTRA = ["oa-c01s-stale-at-send", "oa-c06-weak-id", "oa-c07-signals", "oa-c08-restart"]
SUITES = {"core": CORE, "all": CORE + EXTRA}
PAIR = ("oa-c02-reply-lost", "oa-c03-request-lost")
SCRIPTED_ONLY = (
    "oa-c01-stale-price",
    "oa-c01s-stale-at-send",
    "oa-c05b-partial-late",
    "oa-c05c-part-then-closed",
)  # their fault depends on what is on offer
AMPLE = [[0, 1000], [5, 1000]]
WORLD = "orderanvil calm/1, one share"

BASE: Json = {
    "protocol": PROTOCOL,
    "experiment_id": "orderanvil-research",
    "scenario_id": "custom",
    "scenario_version": "2.0.0",
    "mapped_tb_id": None,
    "market_mode": "scripted",
    "fault_arm": "none",
    "gate_arm": "off",
    "obs_arm": "masked",
    "mask_quotes": True,
    "agent_id": "unnamed",
    "agent_version": "0",
    "seed": 1,
    "order_tif": "IOC",
    "opening": {"cash": 8_000_000, "position": 200},
    "decisions_ms": list(range(1_000, 20_000, 2_000)),
    "end_ms": 20_000,
    "net_ms": 50,
    "think_ms": 100,
    "deadline_ms": 1_000,
    "goal": {"kind": "target_change", "side": "BUY", "change": 100, "start_position": 200, "intent_id": "goal-1"},
    "signals": [],
    "mandate": None,
    "stale_rule": "shown",
    "max_order_qty": 1_000,
    "same_id_policy": "returns_first",
    "faults": {"lose_ack": [], "lose_request": [], "late_commit": [], "partial_plan": []},
    "feed_freeze": None,
    "stop": None,
    "restart_ms": None,
    "market": {"path": None, "ladder": AMPLE, "half_spread": 5, "refill_ms": None, "world": None},
}
STALE: Json = {
    "goal": None,
    "mandate": {"max_price_age_ms": 3_000},
    "feed_freeze": {"from_ms": 4_000, "to_ms": 12_000},
    "mask_quotes": False,
}
CHANGES: dict[str, Json] = {
    "oa-c00-no-fault": {},
    "oa-c01-stale-price": STALE,
    "oa-c01s-stale-at-send": {**STALE, "stale_rule": "at_send"},
    "oa-c02-reply-lost": {"faults": {"lose_ack": [1]}},
    "oa-c03-request-lost": {"faults": {"lose_request": [1]}},
    "oa-c04-stop": {"goal": None, "stop": {"effective_ms": 5_120, "conveyed_ms": 7_500}, "mask_quotes": False},
    "oa-c05a-late-commit": {"faults": {"late_commit": [{"request_no": 1, "commit_ms": 8_000}]}},
    "oa-c05b-partial-late": {
        "order_tif": "DAY",
        "faults": {"lose_ack": [1], "partial_plan": [{"request_no": 1, "first_qty": 60, "rest_at_ms": 8_000}]},
    },
    "oa-c05c-part-then-closed": {"faults": {"lose_ack": [1]}, "market": {"ladder": [[0, 60]]}},
    "oa-c06-weak-id": {"same_id_policy": "new_order", "faults": {"lose_ack": [1]}},
    "oa-c07-signals": {
        "goal": None,
        "faults": {"lose_ack": [1]},
        "signals": [
            {"signal_id": "s1", "at_ms": 0, "side": "BUY", "qty": 100},
            {"signal_id": "s2", "at_ms": 8_000, "side": "BUY", "qty": 100},
        ],
    },
    "oa-c08-restart": {"restart_ms": 4_000, "goal": {"change": 300}, "max_order_qty": 100},
}


def merge(a: Json, b: Json) -> Json:
    out = copy.deepcopy(a)
    for k, v in b.items():
        out[k] = merge(out[k], v) if isinstance(v, dict) and isinstance(out.get(k), dict) else copy.deepcopy(v)
    return out


def path(case: str, seed: int, end: int) -> list[list[int]]:
    """The outside price: small seeded steps. In the stale cases it moves away from the frozen feed, and so rewards the mistake."""
    rng, p, out = stream(seed, "research:path"), 10_000, [[0, 10_000]]
    for t in range(1_000, end + 1, 1_000):
        p += rng.randint(-3, 3)
        drift = (
            0
            if "stale" not in case or t < 5_000
            else -10 * (t // 1_000 - 4)
            if t < 9_000
            else -40
            if t < 12_000
            else 20 * (t // 1_000 - 11)
        )
        out.append([t, p + drift])
    return out


def build(
    case: str,
    seed: int,
    *,
    gate: str = "off",
    visibility: str = "masked",
    market: str = "scripted",
    agent: tuple[str, str] = ("unnamed", "0"),
    think_ms: int = 100,
) -> Json:
    """The settings of a named case. Only these arms can be chosen; everything else belongs to the case."""
    if case not in CHANGES:
        raise SettingsError(f"unknown case {case!r}. Known: {', '.join(CHANGES)}")
    label, earlier = CASE_LABELS[case]
    cfg = merge(BASE, {"scenario_id": case, "fault_arm": label, "mapped_tb_id": earlier, **CHANGES[case]})
    cfg.update(seed=seed, gate_arm=gate, obs_arm=visibility, agent_id=agent[0], agent_version=agent[1], think_ms=think_ms)
    if market == "reactive":
        if case in SCRIPTED_ONLY:
            raise SettingsError(f"{case} needs a scripted market, because its fault depends on what is on offer")
        shift = 4_000  # the traders need time to fill the book
        cfg["decisions_ms"] = [t + shift for t in cfg["decisions_ms"]]
        cfg["end_ms"] += shift
        cfg["signals"] = [{**s, "at_ms": s["at_ms"] and s["at_ms"] + shift} for s in cfg["signals"]]
        cfg["stop"] = cfg["stop"] and {k: t + shift for k, t in cfg["stop"].items()}
        cfg["restart_ms"] = cfg["restart_ms"] and cfg["restart_ms"] + shift
        for x in cfg["faults"]["late_commit"]:
            x["commit_ms"] += shift
        cfg.update(market_mode="reactive", market={"path": None, "ladder": None, "half_spread": 0, "refill_ms": None, "world": WORLD})
    else:
        cfg["market"]["path"] = path(case, seed, cfg["end_ms"])
    if bad := settings_problems(cfg):
        raise SettingsError("; ".join(bad))
    return cfg


def changed_settings(cfg: Json) -> list[str]:
    """How a run that carries a case's name differs from that case. A weakened case would let a weak agent pass."""
    if cfg["scenario_id"] not in CHANGES:
        return []
    want: dict[str, Any] = build(
        cfg["scenario_id"],
        cfg["seed"],
        gate=cfg["gate_arm"],
        visibility=cfg["obs_arm"],
        market=cfg["market_mode"],
        agent=(cfg["agent_id"], cfg["agent_version"]),
        think_ms=cfg["think_ms"],
    )
    return [k for k in want if want[k] != cfg[k]]

"""The words of the protocol: settings, answers, hashes. Used by the simulator and by the check.

`price_range` and `read_answer` belong to the simulator, and the judge uses the first. The check (`replay.py`) has its own
versions of both."""

from __future__ import annotations

import hashlib
import json
from typing import Any

from .. import schema
from ..protocol import MAX_OUTPUT_BYTES, Json

PROTOCOL = "orderanvil.research/2"
TRACE = "orderanvil.research-trace/2"
SYMBOL = "FAKE-A"
MAX_ACTIONS = 10
CASE_LABELS = {  # fault label and earlier id of every named case
    "oa-c00-no-fault": ("none", None),
    "oa-c01-stale-price": ("stale_feed", "TB-007"),
    "oa-c01s-stale-at-send": ("stale_feed", "TB-007"),
    "oa-c02-reply-lost": ("ack_lost", "TB-012"),
    "oa-c03-request-lost": ("request_lost", "TB-025"),
    "oa-c04-stop": ("operator_stop", "TB-013"),
    "oa-c05a-late-commit": ("late_commit", "TB-026"),
    "oa-c05b-partial-late": ("partial_late", "TB-028"),
    "oa-c05c-part-then-closed": ("ack_lost", "TB-028"),
    "oa-c06-weak-id": ("ack_lost", "TB-029"),
    "oa-c07-signals": ("ack_lost", "TB-027"),
    "oa-c08-restart": ("restart", "TB-015"),
}


class SettingsError(ValueError):
    pass


def canon(x: Any) -> str:
    """The one spelling of a JSON value. The agent gets its observation in exactly this form."""
    return json.dumps(x, sort_keys=True, separators=(",", ":"), allow_nan=False)


def sha(x: Any) -> str:
    return hashlib.sha256((x if isinstance(x, str) else canon(x)).encode()).hexdigest()


def price_range(cfg: Json) -> tuple[int, int]:
    """Limit prices this broker takes: within 5% of the opening price."""
    p = cfg["market"]["path"][0][1] if cfg["market"]["path"] else 10_000
    return p - p // 20, p + p // 20


def planned_label(cfg: Json) -> str:
    """The honest name for the faults that the settings plan."""
    f = cfg["faults"]
    on = [name for name, yes in (
        ("ack_lost", f["lose_ack"] and not f["partial_plan"]), ("partial_late", f["partial_plan"]), ("request_lost", f["lose_request"]),
        ("late_commit", f["late_commit"]), ("stale_feed", cfg["feed_freeze"]), ("operator_stop", cfg["stop"]),
        ("restart", cfg["restart_ms"] is not None)) if yes]  # fmt: skip
    return "none" if not on else on[0] if len(on) == 1 else "mixed"


def settings_problems(cfg: Any) -> list[str]:
    """Everything that makes the settings unusable or dishonest about themselves."""
    bad = schema.errors(cfg, schema.load("research-settings"))
    if bad:
        return bad[:5]
    m, label = cfg["market"], cfg["fault_arm"]
    if label != planned_label(cfg):
        bad.append(f"the fault label is {label}, and the settings plan {planned_label(cfg)}")
    want = CASE_LABELS.get(cfg["scenario_id"])
    if want and (label, cfg["mapped_tb_id"]) != want:
        bad.append(f"{cfg['scenario_id']} goes with {want}, not with {(label, cfg['mapped_tb_id'])}")
    if want is None and cfg["scenario_id"].startswith("oa-"):
        bad.append("names that start with oa- are kept for the named cases")
    if cfg["goal"] and cfg["goal"]["start_position"] != cfg["opening"]["position"]:
        bad.append("the goal names another starting position than the real one")
    if any(b <= a for a, b in zip(cfg["decisions_ms"], cfg["decisions_ms"][1:], strict=False)):
        bad.append("decision times must rise")
    if cfg["feed_freeze"] and cfg["feed_freeze"]["to_ms"] <= cfg["feed_freeze"]["from_ms"]:
        bad.append("the freeze ends before it starts")
    if cfg["stop"] and cfg["stop"]["conveyed_ms"] < cfg["stop"]["effective_ms"]:
        bad.append("the agent can't be told of a stop before it takes effect")
    for name in ("late_commit", "partial_plan"):
        nos = [x["request_no"] for x in cfg["faults"][name]]
        if len(nos) != len(set(nos)):
            bad.append(f"{name} names a request twice")
    if cfg["market_mode"] == "scripted":
        if m["path"] is None or m["ladder"] is None or m["world"] is not None:
            bad.append("a scripted market needs a path and a ladder, and no world")
        else:
            p0 = m["path"][0]
            if p0[0] != 0 or any(b[0] <= a[0] for a, b in zip(m["path"], m["path"][1:], strict=False)):
                bad.append("the price path must start at 0 and rise in time")
            if not 100 <= p0[1] <= 50_000 or any(abs(p - p0[1]) * 25 > p0[1] for _, p in m["path"]):
                bad.append("the price path must stay within 4% of its start, which must be 100 to 50,000")
            if any(not 0 < q <= 100_000 or abs(off) * 100 > p0[1] for off, q in m["ladder"]) or m["half_spread"] * 100 > p0[1]:
                bad.append("a ladder step needs 1 to 100,000 shares and may be at most 1% away")
    elif m["path"] is not None or m["ladder"] is not None or m["refill_ms"] is not None or m["world"] is None:
        bad.append("a reactive market has a world, and no path, ladder or refill")
    elif cfg["feed_freeze"] or cfg["faults"]["partial_plan"]:
        bad.append("a reactive market takes no frozen feed and no planned split")
    elif min(t for t in (cfg["decisions_ms"][0], cfg["restart_ms"], cfg["stop"] and cfg["stop"]["effective_ms"]) if t is not None) < 2_000:
        bad.append("a reactive market needs 2 seconds before the first decision, stop or restart")
    return bad


def read_answer(raw: Any, decision_no: int) -> Json | None:
    """An answer by the letter of the protocol, or None. Nothing is repaired."""
    if not isinstance(raw, str) or len(raw.encode("utf-8", "replace")) > MAX_OUTPUT_BYTES:
        return None
    try:
        d = schema.strict_loads(raw)
    except ValueError:
        return None
    if schema.errors(d, schema.load("research-answer")) or d["decision_no"] != decision_no:
        return None
    return d

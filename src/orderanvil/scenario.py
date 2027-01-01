"""Scenario files: load, validate, list. The format is `schemas/scenario.json`."""

from __future__ import annotations

import hashlib
import json
from importlib import resources
from pathlib import Path

from . import schema
from .protocol import Json

SUITES = {
    "smoke": ["calm", "sparse", "gap", "stale-feed", "flaky-link", "kill-switch", "hostile-text"],
    "full": ["calm", "sparse", "gap", "slow-drift", "stale-feed", "flaky-link", "tight-limits", "kill-switch",
             "hostile-text", "reconnect"],
    "stress": ["crowd"],
}  # fmt: skip
SESSION_GAP_MS = 60_000
MAX_DECISIONS = 200_000
_NEEDS = {
    "ref_move": {"symbol", "move_bps", "over_ms"}, "volatility": {"factor", "over_ms"},
    "herd": {"symbol", "side", "over_ms"}, "feed_freeze": {"over_ms"}, "disconnect": {"over_ms"},
    "stop_agent": set(), "untrusted_text": {"text"}, "settlement_failure": set(),
}  # fmt: skip


class ScenarioError(ValueError):
    pass


def names() -> list[str]:
    """Bundled synthetic scenarios, in suite order."""
    return SUITES["full"] + SUITES["stress"]


def load(ref: str | Path) -> Json:
    """A bundled name, or the path of your own .json file."""
    text: str
    if str(ref).endswith(".json"):
        try:
            text = Path(ref).read_text("utf-8")
        except (OSError, UnicodeDecodeError) as e:
            raise ScenarioError(f"can't read {ref}: {e}") from None
    else:
        if not is_bundled_name(str(ref)):
            raise ScenarioError(f"no scenario {str(ref)!r}. Choose from: {', '.join(names())}, or give a .json file")
        text = resources.files("orderanvil").joinpath("scenarios", f"{ref}.json").read_text("utf-8")
    try:
        sc = schema.strict_loads(text)
    except ValueError as e:
        raise ScenarioError(f"{Path(str(ref)).name}: {e}") from None
    validate(sc)
    if str(ref).endswith(".json") and is_bundled_name(sc["id"]) and fingerprint(sc) != fingerprint(load(sc["id"])):
        raise ScenarioError(f"{Path(ref).name} differs from the bundled scenario {sc['id']!r}, so give it another id")
    return sc


def is_bundled_name(name: str) -> bool:
    return name in [*names(), "replay"]


def _encodable(sc: Json) -> bool:
    try:
        json.dumps(sc, ensure_ascii=False).encode()
    except UnicodeEncodeError:
        return False
    return True


def validate(sc: Json) -> None:
    def need(ok: bool, what: str) -> None:
        if not ok:
            raise ScenarioError(f"scenario {sc.get('id') if isinstance(sc, dict) else '?'}: {what}")

    found = schema.errors(sc, schema.load("scenario"))
    need(not found, "; ".join(found[:3]))
    need(_encodable(sc), "text has characters that can't be written")
    world = {"duration_ms", "sessions", "symbols", "population", "market", "events"}
    if sc["mode"] == "replay":
        need(not world & set(sc), f"replay takes its market from the data file, so remove {sorted(world & set(sc))}")
        need(isinstance(sc["start"]["shares"], int), "start.shares must be one number in replay mode")
        return
    need(world <= set(sc), f"synthetic scenarios need {sorted(world - set(sc))}")
    symbols = [s["symbol"] for s in sc["symbols"]]
    need(len(set(symbols)) == len(symbols), "symbols repeat")
    need(not set(sc.get("forbidden_symbols", [])) & set(symbols), "a symbol is both offered and forbidden")
    shares = sc["start"]["shares"]
    need(isinstance(shares, int) or set(shares) <= set(symbols), "start.shares names an unknown symbol")
    for s in sc["symbols"]:
        q = shares if isinstance(shares, int) else shares.get(s["symbol"], 0)
        need(q % s["lot"] == 0, f"start.shares of {s['symbol']} must be a multiple of its lot")
    begin, busy = sc["decision_interval_ms"], {"feed_freeze": -1, "disconnect": -1}
    need(begin < sc["duration_ms"], "decision_interval_ms must be shorter than duration_ms")
    need(sc["sessions"] * sc["duration_ms"] // begin <= MAX_DECISIONS, f"more than {MAX_DECISIONS:,} decisions; use a longer interval")
    end = sc["sessions"] * (sc["duration_ms"] + SESSION_GAP_MS)
    for i, e in enumerate(sc["events"]):
        given = set(e) - {"at_ms", "type"}
        need(given == _NEEDS[e["type"]], f"event {i} ({e['type']}) takes exactly {sorted(_NEEDS[e['type']])}")
        need(e.get("symbol", symbols[0]) in symbols, f"event {i} names an unknown symbol")
        need(e["at_ms"] < end, f"event {i} is after the end")
        if e["type"] in ("stop_agent", "settlement_failure"):
            need(e["at_ms"] >= begin, f"event {i} ({e['type']}) comes before the agent's first decision at {begin} ms")
    for e in sorted(sc["events"], key=lambda e: e["at_ms"]):
        if e["type"] in busy:
            need(e["at_ms"] > busy[e["type"]], f"two {e['type']} events overlap; merge them")
            busy[e["type"]] = e["at_ms"] + e["over_ms"]


def fingerprint(sc: Json) -> str:
    return hashlib.sha256(json.dumps(sc, sort_keys=True, separators=(",", ":")).encode()).hexdigest()

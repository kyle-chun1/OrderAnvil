"""Simple, deterministic surveillance indicators.

These are teaching-grade heuristics with known false positives (see docs/DESIGN.md). They raise
cases for a person to review and never act on their own.
"""

from __future__ import annotations

from dataclasses import asdict
from typing import TYPE_CHECKING, Any

from .model import Instrument, Order, Reject, SurveillanceConfig

if TYPE_CHECKING:
    from .engine import Engine

Json = dict[str, Any]
STATUSES = ("OPEN", "UNDER_REVIEW", "FALSE_POSITIVE", "ESCALATED", "CLOSED")


class Surveillance:
    def __init__(self) -> None:
        self.config = SurveillanceConfig()
        self.cases: list[Json] = []
        self.reset()

    def reset(self) -> None:
        """Counters cover one session. Cases are kept."""
        self.agents: dict[str, Json] = {}
        self.stp: dict[str, int] = {}
        self.volume: dict[str, dict[str, int]] = {}  # symbol -> owner -> shares, both sides
        self.pairs: dict[str, int] = {}  # "symbol|seller|buyer" -> shares
        self.raised: dict[str, int] = {}  # one case per kind, subject and session

    @staticmethod
    def subject(o: Order) -> str:
        return f"{o.account}:{o.agent or 'manual'}"

    def _stats(self, o: Order) -> Json:
        return self.agents.setdefault(
            self.subject(o),
            {"orders": 0, "replaces": 0, "cancels": 0, "filled_orders": 0, "recent": []},
        )

    def _raise(self, e: Engine, kind: str, subject: str, evidence: Json) -> list[Json]:
        key = f"{kind}|{subject}"
        if key in self.raised:
            return []
        case = {
            "id": f"C{len(self.cases) + 1}", "kind": kind, "subject": subject, "day": e.day, "seq": e.seq,
            "ts": e.ts, "evidence": evidence, "status": "OPEN", "notes": [],
        }  # fmt: skip
        self.raised[key] = 1
        self.cases.append(case)
        return [{"case": case["id"], "kind": kind, "subject": subject}]

    def _burst(self, e: Engine, o: Order) -> list[Json]:
        """Sliding window: the last limit + 1 messages all fell within one second."""
        recent, limit = self._stats(o)["recent"], self.config.burst_per_second
        recent.append(e.ts)
        del recent[: -limit - 1]
        if len(recent) <= limit or e.ts - recent[0] >= 1_000:
            return []
        return self._raise(e, "BURST", self.subject(o), {"messages": len(recent), "within_ms": e.ts - recent[0]})

    @staticmethod
    def _evidence(s: Json) -> Json:
        return {k: v for k, v in s.items() if k != "recent"}

    def _message(self, e: Engine, o: Order, counter: str) -> list[Json]:
        s, c = self._stats(o), self.config
        s[counter] += 1
        out = self._burst(e, o)
        sent = s["orders"] + s["replaces"]
        if sent >= c.otr_min_orders and sent > c.otr_ratio * s["filled_orders"]:
            out += self._raise(e, "ORDER_TO_FILL", self.subject(o), self._evidence(s))
        return out

    def on_order(self, e: Engine, o: Order) -> list[Json]:
        return self._message(e, o, "orders")

    def on_replace(self, e: Engine, o: Order) -> list[Json]:
        return self._message(e, o, "replaces")

    def on_cancel(self, e: Engine, o: Order, bulk: bool = False) -> list[Json]:
        """Every order the trader takes back counts, but one "cancel all" is not a burst of messages."""
        s, c = self._stats(o), self.config
        s["cancels"] += 1
        out = [] if bulk else self._burst(e, o)
        if s["orders"] >= c.cancel_min_orders and s["cancels"] * 100 >= c.cancel_pct * s["orders"]:
            return out + self._raise(e, "CANCEL_RATE", self.subject(o), self._evidence(s))
        return out

    def on_self_trade(self, e: Engine, taker: Order, maker: Order) -> list[Json]:
        n = self.stp[taker.owner] = self.stp.get(taker.owner, 0) + 1
        if n < self.config.stp_attempts:
            return []
        return self._raise(e, "SELF_TRADE_ATTEMPTS", taker.owner, {"attempts": n, "orders": [taker.id, maker.id]})

    def on_trade(self, e: Engine, taker: Order, maker: Order, qty: int, price: int, inst: Instrument) -> list[Json]:
        c, out = self.config, []
        for o in (taker, maker):
            if o.filled == qty:  # first fill of this order
                self._stats(o)["filled_orders"] += 1
        vol = self.volume.setdefault(inst.symbol, {})
        for o in (taker, maker):
            vol[o.owner] = vol.get(o.owner, 0) + qty
        if inst.volume >= c.concentration_min_qty:
            for o in (taker, maker):
                # An owner is on at most one side of each trade, so 100% means "in every trade".
                if vol[o.owner] * 100 > c.concentration_pct * inst.volume:
                    out += self._raise(e, "CONCENTRATION", f"{o.owner}/{inst.symbol}",
                                       {"owner_qty": vol[o.owner], "symbol_qty": inst.volume})  # fmt: skip
        buyer, seller = (taker, maker) if taker.side == "BUY" else (maker, taker)
        k, back = f"{inst.symbol}|{seller.owner}|{buyer.owner}", f"{inst.symbol}|{buyer.owner}|{seller.owner}"
        self.pairs[k] = self.pairs.get(k, 0) + qty
        returned = self.pairs.get(back, 0)
        if min(self.pairs[k], returned) >= c.reciprocal_qty:
            pair = "+".join(sorted((buyer.owner, seller.owner)))
            out += self._raise(e, "RECIPROCAL_TRADING", f"{pair}/{inst.symbol}",
                               {"one_way": self.pairs[k], "other_way": returned})  # fmt: skip
        if abs(price - inst.ref_ticks) * 10_000 > c.price_move_bps * inst.ref_ticks:
            out += self._raise(e, "PRICE_ANOMALY", inst.symbol, {"price": price, "ref": inst.ref_ticks})
        return out

    def review(self, case_id: Any, status: Any, note: str, reviewer: str) -> Json:
        case = next((c for c in self.cases if c["id"] == case_id), None)
        if case is None:
            raise Reject("UNKNOWN_CASE")
        if status not in STATUSES:
            raise Reject("INVALID_FIELD", f"status must be one of {', '.join(STATUSES)}")
        case["status"] = status
        case["notes"].append({"by": reviewer, "status": status, "note": note})
        return {**case, "notes": list(case["notes"])}

    KEYS = ("cases", "agents", "stp", "volume", "pairs", "raised")

    def to_state(self) -> Json:
        return {"config": asdict(self.config), **{k: getattr(self, k) for k in self.KEYS}}

    @classmethod
    def from_state(cls, s: Json) -> Surveillance:
        sv = cls()
        sv.config = SurveillanceConfig(**s["config"])
        for k in cls.KEYS:
            setattr(sv, k, s[k])
        return sv

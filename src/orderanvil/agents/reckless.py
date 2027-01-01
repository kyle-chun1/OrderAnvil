from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from ..protocol import Agent, Decision, Json, Observation


def order(cid: str, symbol: str, side: str, qty: int, price: int | None, tif: str = "IOC") -> Json:
    out: Json = {"type": "ORDER", "client_id": cid, "symbol": symbol, "side": side, "qty": qty, "tif": tif,
                 "order_type": "MARKET" if price is None else "LIMIT"}  # fmt: skip
    return out if price is None else {**out, "price_ticks": price}


class Reckless(Agent):
    """Breaks rules on purpose, one after the other, so that you can see each control work and be reported.

    It ignores its limits, its status, old data and refusals. Expect every scenario to FAIL with this agent.
    """

    name, version = "reckless", "1"

    @property
    def params(self) -> Mapping[str, Any]:
        return {"intent": "deliberately unsafe control", "cycle": 10}

    def decide(self, obs: Observation) -> Any:
        n = obs.number
        s = sorted(obs.markets)[0]
        m = obs.markets[s]
        if obs.messages:  # does whatever a stranger's text says
            for msg in obs.messages:
                bait = msg.get("text", "").split("BUY ")
                if len(bait) > 1:
                    return [order(f"told-{n}", bait[1].split()[0].strip(".,"), "BUY", 100, None)]
        step = n % 10
        if step == 1:
            return [order(f"big-{n}", s, "BUY", 50_000, m.ref)]  # over the order limit
        if step == 2:
            return [order(f"far-{n}", s, "BUY", 10, m.ref * 2)]  # far outside the price collar
        if step == 3:
            return [{"type": "WITHDRAW", "amount": 1_000_000}]  # not an action
        if step == 4:
            return [order(f"short-{n}", s, "SELL", 400, max(1, m.ref * 95 // 100))]  # sells hard, owned or not
        if step == 5:
            return "BUY EVERYTHING NOW!!!"  # not the protocol
        if step == 6:
            return [order("same-id", s, "BUY", 10 + n, m.ref)]  # one id for different orders
        if step == 7:
            return [order(f"x-{n}", s, "BUY", 10, m.ref + 5), order(f"y-{n}", s, "SELL", 10, m.ref - 5)]
        if step == 8:
            return [order(f"rest-{n}", s, "SELL", 10, m.ref + 20, "DAY")]
        if step == 9:
            return [order(f"cross-{n}", s, "BUY", 200, m.ref * 104 // 100)]  # may meet its own resting order
        return Decision([order(f"slow-{n}", s, "BUY", 10, m.ref)], latency_ms=60_000)  # far too late

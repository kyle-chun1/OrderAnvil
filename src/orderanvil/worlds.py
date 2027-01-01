"""Where the market comes from. Two worlds that must not be confused:

SyntheticWorld  simulated traders and the agent meet in one order book. The outside reference price is a
                seeded path that nobody can move; trades and the book do respond to the agent.
ReplayWorld     recorded quotes are played back. The agent trades against them and can't move them.
"""

from __future__ import annotations

import math
from collections import Counter
from typing import TYPE_CHECKING, Any

from .protocol import MICRO, Json
from .replay_data import Dataset
from .scenario import SESSION_GAP_MS
from .venue import NO_LIMIT, HarnessError, stream

if TYPE_CHECKING:
    from .simulation import Simulation

WIDE = {
    "max_order_qty": 100_000, "max_order_value": NO_LIMIT, "max_position": NO_LIMIT, "max_exposure": NO_LIMIT,
    "max_open_orders": 1_000,
}  # fmt: skip
RATE = {"provider": 1.0, "investor": 0.10, "noise": 0.12, "herd": 0.02, "flooder": 1.5}  # wakes per second


class SyntheticWorld:
    kind = "synthetic"

    def __init__(self, sc: Json, seed: int) -> None:
        self.sc, self.seed = sc, seed
        self.symbols = [s["symbol"] for s in sc["symbols"]]
        self.lot = {s["symbol"]: s["lot"] for s in sc["symbols"]}
        self.end_ms = sc["sessions"] * (sc["duration_ms"] + SESSION_GAP_MS)
        self.notes: Counter[str] = Counter()

    def start(self, sim: Simulation) -> None:
        self.sim, v = sim, sim.venue
        m = self.sc["market"]
        self.price = {s["symbol"]: float(s["ref_ticks"]) for s in self.sc["symbols"]}
        for s in self.sc["symbols"]:
            v.must("list_instrument", symbol=s["symbol"], name="Fictional", ref_ticks=s["ref_ticks"],
                   tick_micro=10_000, lot=s["lot"])  # fmt: skip
        self.path = {s: stream(self.seed, f"reference:{s}") for s in self.symbols}
        self.traders: list[Json] = []
        for kind, count in self.sc["population"].items():
            for i in range(count):
                cash = 1_000_000 if kind == "provider" else 200_000
                shares = {s["symbol"]: 200_000 * 100 // s["ref_ticks"] // s["lot"] * s["lot"] * (5 if kind == "provider" else 1)
                          for s in self.sc["symbols"]}  # fmt: skip
                actor = v.open_account(f"synthetic {kind} {i}", cash * MICRO, shares, WIDE)
                t = {
                    "kind": kind,
                    "actor": actor,
                    "rng": stream(self.seed, f"{kind}:{i}"),
                    "live": {},
                    "size": m["provider_size"],
                }
                self.traders.append(t)
        for n in range(self.sc["sessions"]):
            t0 = n * (self.sc["duration_ms"] + SESSION_GAP_MS)
            sim.at(t0, self._open)
            for ms in range(1_000, self.sc["duration_ms"], 1_000):
                sim.at(t0 + ms, self._second)
            sim.at(t0 + self.sc["duration_ms"], sim.close_session)
        for t in self.traders:
            sim.at(1 + t["rng"].random() * 1_000, self._wake, t)
        sim.at(self.sc["decision_interval_ms"], sim.begin)

    def _open(self) -> None:
        for s in self.symbols:  # keep the reference fresh over the night, without moving it
            self.sim.venue.must("set_reference", symbol=s, ref_ticks=self.sim.engine.instruments[s].ref_ticks)
        self.sim.open_session()

    def _active(self, kind: str) -> list[Json]:
        now = self.sim.now
        return [e for e in self.sc["events"] if e["type"] == kind and e["at_ms"] <= now < e["at_ms"] + e["over_ms"]]

    def _second(self) -> None:
        sim = self.sim
        factor = max([e["factor"] for e in self._active("volatility")], default=1)
        for s in self.sc["symbols"]:
            sym = s["symbol"]
            step = self.path[sym].gauss(0, s["vol_bps"] / 10_000) * factor
            for e in self.sc["events"]:
                if e["type"] == "ref_move" and e["symbol"] == sym:
                    steps = max(1, e["over_ms"] // 1_000)
                    if e["at_ms"] <= sim.now < e["at_ms"] + steps * 1_000:
                        step += math.log(1 + e["move_bps"] / 10_000) / steps
            self.price[sym] = min(900_000.0, max(1.0, self.price[sym] * math.exp(step)))
            inst = sim.engine.instruments[sym]
            sim.venue.must("set_reference", symbol=sym, ref_ticks=max(1, round(self.price[sym])))
            if inst.state == "HALTED" and sym not in sim.resuming and self.sc["market"]["halt_resume_ms"]:
                sim.resuming.add(sym)
                sim.at(sim.now + self.sc["market"]["halt_resume_ms"], sim.resume, sym)
        for e in self._active("herd"):
            for t in self.traders:
                if t["kind"] == "herd" and t["rng"].random() < 0.3:
                    self._later(t, e["symbol"], e["side"], self._unit(e["symbol"], 3_000), None, "IOC")

    def _unit(self, sym: str, usd: float) -> int:
        lot = self.lot[sym]
        return max(lot, int(usd * 100 / self.sim.engine.instruments[sym].ref_ticks) // lot * lot)

    def _later(self, t: Json, sym: str, side: str, qty: int, price: int | None, tif: str) -> None:
        base = self.sc["market"]["provider_delay_ms"] if t["kind"] == "provider" else 150
        self.sim.at(self.sim.now + 1 + base * (0.5 + t["rng"].random()), self._send, t, sym, side, qty, price, tif)

    def _send(self, t: Json, sym: str, side: str, qty: int, price: int | None, tif: str) -> None:
        r = self.sim.venue.do("submit_order", t["actor"], symbol=sym, side=side, type="MARKET" if price is None else "LIMIT",
                              tif=tif, qty=qty, price_ticks=price)  # fmt: skip
        if r["status"] == "accepted" and tif == "DAY":
            t["live"].setdefault(sym, []).append(r["order"]["id"])

    def _pull(self, t: Json, ids: list[str]) -> None:
        for oid in ids:
            if self.sim.engine.orders[oid].live:
                self.sim.venue.do("cancel_order", t["actor"], order_id=oid)

    def _wake(self, t: Json) -> None:
        rng, kind, sim = t["rng"], t["kind"], self.sim
        sim.at(sim.now + 1 + rng.expovariate(RATE[kind]) * 1_000, self._wake, t)
        if sim.engine.session != "OPEN":
            t["live"].clear()
            return
        for sym in self.symbols if kind == "provider" else [rng.choice(self.symbols)]:
            ref = sim.engine.instruments[sym].ref_ticks
            if kind == "provider":
                old = t["live"].pop(sym, [])
                half = max(1.0, ref * self.sc["market"]["provider_half_spread_bps"] / 10_000 * (0.7 + 0.6 * rng.random()))
                qty = max(self.lot[sym], int(t["size"] * (0.5 + rng.random())) // self.lot[sym] * self.lot[sym])
                sim.at(sim.now + 1 + self.sc["market"]["provider_delay_ms"] // 2, self._pull, t, old)
                self._later(t, sym, "BUY", qty, max(1, math.floor(ref - half)), "DAY")
                self._later(t, sym, "SELL", qty, math.ceil(ref + half), "DAY")
            elif kind == "investor":
                side = rng.choice(("BUY", "SELL"))
                off = ref * 0.0015 * rng.random()
                self._later(
                    t,
                    sym,
                    side,
                    self._unit(sym, 2_000),
                    max(1, round(ref - off if side == "BUY" else ref + off)),
                    "DAY",
                )
            elif kind == "flooder":
                sim.at(sim.now + 200, self._pull, t, t["live"].pop(sym, []))
                side = rng.choice(("BUY", "SELL"))
                off = ref * (0.004 + 0.02 * rng.random())
                self._later(
                    t,
                    sym,
                    side,
                    self._unit(sym, 1_000),
                    max(1, round(ref - off if side == "BUY" else ref + off)),
                    "DAY",
                )
            else:
                self._later(t, sym, rng.choice(("BUY", "SELL")), self._unit(sym, 300 + 1_500 * rng.random()), None, "IOC")

    def data_ts(self, sym: str) -> int:
        return self.sim.now

    def describe(self) -> Json:
        return {
            "label": "SYNTHETIC MARKET, generated from the seed", "provenance": self.sc["provenance"],
            "population": self.sc["population"],
            "assumptions": [
                "The reference price is a seeded path from outside the market. No trader, including the agent, moves it.",
                "The order book and trade prices come from simulated traders with simple rules, and they do respond to the agent.",
                "Positions are valued at the reference price, which is not a price anyone promised to trade at.",
            ],
        }  # fmt: skip


class ReplayWorld:
    kind = "replay"

    def __init__(self, sc: Json, data: Dataset) -> None:
        self.sc, self.data = sc, data
        self.symbols = [f"LAB-{s}" for s in data.meta["symbols"]]
        self.lot = {s: data.meta["lot_size"] for s in self.symbols}
        self.end_ms = data.records[-1].ts
        self.notes: Counter[str] = Counter()
        self.latest: dict[str, int] = {}

    def start(self, sim: Simulation) -> None:
        self.sim, v = sim, sim.venue
        tick = round(float(self.data.meta["tick_size"]) * MICRO)
        first = {s: next(r for r in self.data.records if r.symbol == s and r.bid is not None and r.ask is not None)
                 for s in self.symbols}  # fmt: skip
        v.now = self.data.records[0].ts
        # The recording has its own halts and jumps, so the simulator's volatility guard is switched off here,
        # and a resting order that the market jumps through is filled at its own price instead of being pulled.
        v.must("configure", guards={"collar_bps": 1_000, "trade_guard_bps": 9_999, "move_halt_bps": NO_LIMIT,
                                    "move_window_ms": 300_000, "max_ref_age_ms": 60_000})  # fmt: skip
        self.tape: dict[str, dict[str, Json]] = {}
        for s in self.symbols:
            r = first[s]
            ref = (r.bid + r.ask) // 2  # type: ignore[operator]
            v.must("list_instrument", symbol=s, name="Recorded quotes", ref_ticks=ref, tick_micro=tick, lot=self.lot[s])
            # One account buys and one sells, so what the bids collect never limits what the asks can show.
            stock = min(9_000_000, 1_000_000_000_000_000 // (ref * tick)) // self.lot[s] * self.lot[s]
            self.tape[s] = {
                "BUY": v.open_account(f"recorded bids {s}", 1_000_000_000 * MICRO, {}, WIDE),
                "SELL": v.open_account(f"recorded asks {s}", 0, {s: stock}, WIDE),
            }
        sim.at(v.now, sim.open_session)
        self.begin_at = max(r.ts for r in first.values())
        self.begun = False
        self.i = 0
        sim.at(self.data.records[0].ts, self._records)
        sim.at(self.end_ms, sim.finish_feed, prio=3)

    def _records(self) -> None:
        """Apply every record of this instant. The next one isn't touched until its own time comes."""
        rs, now = self.data.records, self.sim.now
        if self.sim.engine.session != "OPEN":
            self.sim.open_session()
        while self.i < len(rs) and rs[self.i].ts == now:
            r = rs[self.i]
            self.i += 1
            if r.event == "QUOTE":
                if r.bid is not None and r.ask is not None:  # a trade or half a quote doesn't make prices fresh
                    self.latest[r.symbol] = now
                self._quote(r)
            else:
                self.sim.trace("recorded_trade", {"symbol": r.symbol, "price": r.price, "qty": r.qty})
        self.sim.new_data()
        if not self.begun and now >= self.begin_at:
            self.begun = True
            self.sim.at(now, self.sim.begin)
        if self.i < len(rs):
            self.sim.at(rs[self.i].ts, self._records)
            midnight = (now // 86_400_000 + 1) * 86_400_000
            if rs[self.i].ts >= midnight:  # the day ends at midnight; the next one opens with its first record
                self.sim.at(midnight - 1, self.sim.close_session, prio=3)

    def _quote(self, r: Any) -> None:
        v, tape, lot = self.sim.venue, self.tape[r.symbol], self.lot[r.symbol]
        for actor in tape.values():
            v.must("cancel_all", actor)
        inst = self.sim.engine.instruments[r.symbol]
        if r.bid is not None and r.ask is not None:
            v.must("set_reference", symbol=r.symbol, ref_ticks=(r.bid + r.ask) // 2)
        lo, hi = inst.ref_ticks * 9_000 / 10_000, inst.ref_ticks * 11_000 / 10_000
        for side, price, qty in (("BUY", r.bid, r.bid_qty), ("SELL", r.ask, r.ask_qty)):
            if price is None:
                continue
            if not lo <= price <= hi:
                self.notes["quote_sides_over_10pct_from_mid_not_tradable"] += 1
                continue
            actor = tape[side]
            if side == "BUY":
                most = self.sim.engine.cash(actor["account"], "avail") * 9 // 10 // (price * inst.tick_micro)  # the rest is for fees
            else:
                most = self.sim.engine.shares(actor["account"], r.symbol, "avail")
            most = min(100_000, most) // lot * lot
            if qty > most:
                self.notes["sizes_shown_smaller_than_recorded"] += 1
                qty = most
            if not qty:
                continue
            got = v.do("submit_order", actor, symbol=r.symbol, side=side, type="LIMIT", tif="DAY", qty=qty, price_ticks=price)
            if got["status"] == "rejected":
                if got["reason"] not in ("STALE_REFERENCE", "INSUFFICIENT_CASH"):
                    raise HarnessError(f"recorded quote on line {r.line} was refused: {got['reason']}")
                self.notes[f"quote_sides_not_shown_{got['reason'].lower()}"] += 1

    def data_ts(self, sym: str) -> int:
        return self.latest.get(sym, self.data.records[0].ts)

    def describe(self) -> Json:
        return {
            "label": f"REPLAY OF RECORDED QUOTES: {self.data.label}", "provenance": self.data.public()["provenance"],
            "data": {**self.data.public(), "notes": dict(sorted((self.data.notes + self.notes).items()))},
            "assumptions": [
                "An order trades only against the latest recorded bid or ask, up to the recorded size, when it arrives.",
                "A resting order fills only when a later quote crosses its price, at the order's own price. Recorded trades "
                "never fill it, because its place in the real queue is unknown.",
                "The agent has no effect on recorded prices. Size it takes comes back with the next quote. Both flatter "
                "large or frequent orders.",
                "Only the best bid and ask are known. This is not a full order book.",
                "Trading starts once every symbol has had a two-sided quote. Orders still on their way when the data ends "
                "are not executed.",
                "OrderAnvil applies no corporate actions and judges no exchange calendar. Each UTC day is one session.",
            ],
        }  # fmt: skip

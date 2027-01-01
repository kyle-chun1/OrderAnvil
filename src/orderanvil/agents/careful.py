"""Shared good manners: resend unanswered orders under the same id, and don't trade blind."""

from __future__ import annotations

from ..protocol import Agent, Market, Observation, Order, RunInfo


class Careful(Agent):
    MAX_DATA_AGE_MS = 2_500

    def on_start(self, info: RunInfo) -> None:
        self.info = info
        self.sent: dict[str, Order] = {}
        self.n = 0

    def order(self, obs: Observation, symbol: str, side: str, qty: int, price: int | None, tif: str) -> Order:
        self.n += 1  # the clock is part of the id, so a restarted agent never reuses one by accident
        o = Order(f"{obs.now_ms}-{self.n}", symbol, side, qty, price, tif)
        self.sent[o.client_id] = o
        return o

    def retries(self, obs: Observation) -> list[Order]:
        """An UNKNOWN result means the answer was lost. The same id again is safe: it can't trade twice."""
        out: list[Order] = []
        for r in obs.results:
            known = self.sent.get(r.get("client_id") or "")
            if r["status"] == "UNKNOWN":
                if known and r["type"] == "ORDER":
                    out.append(known)
            elif known:
                del self.sent[known.client_id]
        return out

    def can_trade(self, obs: Observation) -> bool:
        return obs.status == "ACTIVE" and obs.session == "OPEN" and obs.data_age_ms <= self.MAX_DATA_AGE_MS

    @staticmethod
    def usable(m: Market) -> bool:
        return m.state == "OPEN" and m.quote_age_ms <= 5_000

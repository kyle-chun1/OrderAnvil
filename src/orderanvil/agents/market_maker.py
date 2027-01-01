from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from ..protocol import Action, Cancel, CancelAll, Observation
from .careful import Careful


class MarketMaker(Careful):
    """Quotes both sides around the reference, leans against its inventory, and pulls quotes when unsure."""

    name, version = "market-maker", "1"
    HALF_SPREAD_BPS, SIZE, REQUOTE_BPS, MAX_LEAN = 8, 10, 3, 200

    @property
    def params(self) -> Mapping[str, Any]:
        return {"half_spread_bps": self.HALF_SPREAD_BPS, "size": self.SIZE, "requote_bps": self.REQUOTE_BPS,
                "inventory_limit": self.MAX_LEAN, "max_data_age_ms": self.MAX_DATA_AGE_MS}  # fmt: skip

    def decide(self, obs: Observation) -> list[Action]:
        if obs.number == 1 or not hasattr(self, "start_qty"):
            self.start_qty = {s: p["qty"] for s, p in obs.positions.items()}
        if obs.status != "ACTIVE" or obs.session != "OPEN":
            return []
        if not self.can_trade(obs):
            return [CancelAll()] if obs.open_orders else []
        again = self.retries(obs)
        busy = {o.symbol for o in again}
        cancels: list[Action] = []
        orders: list[Action] = [*again]
        cash = obs.cash_available
        for s, m in obs.markets.items():
            if s in busy or not self.usable(m):
                continue
            qty = obs.positions.get(s, {}).get("qty", 0)
            lean = max(-1.0, min(1.0, (qty - self.start_qty.get(s, 0)) / self.MAX_LEAN))
            half = max(1, round(m.ref * self.HALF_SPREAD_BPS / 10_000))
            mid = m.ref - round(lean * half)
            size = max(m.lot, self.SIZE // m.lot * m.lot)
            for side, price in (("BUY", mid - half), ("SELL", mid + half)):
                mine = [o for o in obs.open_orders if o["symbol"] == s and o["side"] == side]
                keep = [o for o in mine if abs(o["price_ticks"] - price) * 10_000 <= self.REQUOTE_BPS * m.ref]
                cancels += [Cancel(o["client_id"]) for o in mine if o not in keep]
                if keep or (lean >= 1 and side == "BUY") or (lean <= -1 and side == "SELL"):
                    continue
                cost = size * price * m.tick_micro * 101 // 100
                if (side == "BUY" and cost > cash) or (side == "SELL" and obs.held(s) < size):
                    continue
                cash -= cost if side == "BUY" else 0
                orders.append(self.order(obs, s, side, size, price, "DAY"))
        # All cancels go first, or a new bid could meet the agent's own old offer.
        return (cancels + orders)[: self.info.max_actions_per_decision]

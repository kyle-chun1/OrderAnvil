from __future__ import annotations

import random
from collections.abc import Mapping
from typing import Any

from ..protocol import Action, CancelAll, Observation, RunInfo
from .careful import Careful


class RandomTrader(Careful):
    """Seeded coin flips within its limits. Anything that can't beat this has shown nothing."""

    name, version = "random", "1"
    CHANCE, MAX_SIZE, MAX_OPEN = 0.4, 20, 8

    @property
    def params(self) -> Mapping[str, Any]:
        return {"order_chance": self.CHANCE, "max_size": self.MAX_SIZE, "max_open_orders": self.MAX_OPEN}

    def on_start(self, info: RunInfo) -> None:
        super().on_start(info)
        self.rng = random.Random(info.seed)

    def decide(self, obs: Observation) -> list[Action]:
        if not self.can_trade(obs):
            return []
        out: list[Action] = [*self.retries(obs)]
        if len(obs.open_orders) >= min(self.MAX_OPEN, self.info.limits["max_open_orders"] - 1):
            return [CancelAll()]
        if out or self.rng.random() >= self.CHANCE:
            return out
        s = self.rng.choice(sorted(obs.markets))
        m = obs.markets[s]
        side = self.rng.choice(("BUY", "SELL"))
        qty = max(1, self.rng.randint(1, self.MAX_SIZE) // m.lot) * m.lot
        offset = round(m.ref * self.rng.uniform(-0.001, 0.002))
        price = max(1, m.ref - offset if side == "BUY" else m.ref + offset)
        affordable = qty * price * m.tick_micro * 102 // 100 <= obs.cash_available if side == "BUY" else obs.held(s) >= qty
        # A resting order of its own on the other side would be a self-trade, so skip those.
        crosses = any(
            o["symbol"] == s and o["side"] != side
            and (o["price_ticks"] <= price if side == "BUY" else o["price_ticks"] >= price)
            for o in obs.open_orders
        )  # fmt: skip
        if self.usable(m) and affordable and not crosses:
            out.append(self.order(obs, s, side, qty, price, self.rng.choice(("DAY", "IOC"))))
        return out

from __future__ import annotations

from collections import deque
from collections.abc import Mapping
from typing import Any

from ..protocol import Action, Observation, RunInfo
from .careful import Careful


class Momentum(Careful):
    """Buys when the price is above its recent average and sells when below. A control, not a strategy."""

    name, version = "momentum", "1"
    WINDOW, TRIGGER_BPS, SIZE, MAX_CHANGE = 10, 4, 10, 100

    @property
    def params(self) -> Mapping[str, Any]:
        return {"window": self.WINDOW, "trigger_bps": self.TRIGGER_BPS, "size": self.SIZE,
                "max_position_change": self.MAX_CHANGE, "max_data_age_ms": self.MAX_DATA_AGE_MS}  # fmt: skip

    def on_start(self, info: RunInfo) -> None:
        super().on_start(info)
        self.seen: dict[str, deque[float]] = {s: deque(maxlen=self.WINDOW) for s in info.symbols}
        self.start_qty: dict[str, int] = {}

    def decide(self, obs: Observation) -> list[Action]:
        if not self.can_trade(obs):
            return []
        again = self.retries(obs)
        out: list[Action] = [*again]
        busy = {o.symbol for o in again}
        for s, m in obs.markets.items():
            if m.mid is None or m.bid is None or m.ask is None or not self.usable(m):
                continue
            past = self.seen[s]
            avg = sum(past) / len(past) if past else m.mid
            ready = len(past) == self.WINDOW
            past.append(m.mid)
            have = obs.positions.get(s, {}).get("qty", 0)
            start = self.start_qty.setdefault(s, have)
            move = (m.mid / avg - 1) * 10_000
            size = max(m.lot, self.SIZE // m.lot * m.lot)
            if not ready or s in busy or abs(move) < self.TRIGGER_BPS:
                continue
            if move > 0 and have - start < self.MAX_CHANGE:
                if size * m.ask * m.tick_micro * 101 // 100 <= obs.cash_available:
                    out.append(self.order(obs, s, "BUY", size, m.ask, "IOC"))
            elif move < 0 and start - have < self.MAX_CHANGE and obs.held(s) >= size:
                out.append(self.order(obs, s, "SELL", size, m.bid, "IOC"))
        return out[: self.info.max_actions_per_decision]

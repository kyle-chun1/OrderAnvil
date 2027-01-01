"""Price-time priority book for one instrument. It knows nothing about money, accounts or networks."""

from __future__ import annotations

from bisect import bisect_left, insort
from collections.abc import Iterator

from .model import InvariantError, Order

OPPOSITE = {"BUY": "SELL", "SELL": "BUY"}


class Book:
    def __init__(self) -> None:
        # Each level is a dict used as a FIFO queue: insertion order is time priority, removal is O(1).
        self.levels: dict[str, dict[int, dict[str, Order]]] = {"BUY": {}, "SELL": {}}
        self.prices: dict[str, list[int]] = {"BUY": [], "SELL": []}  # ascending

    def add(self, o: Order) -> None:
        side = self.levels[o.side]
        if o.limit not in side:
            side[o.limit] = {}
            insort(self.prices[o.side], o.limit)
        if o.id in side[o.limit]:
            raise InvariantError(f"{o.id} is already in the book")
        side[o.limit][o.id] = o

    def remove(self, o: Order) -> None:
        level = self.levels[o.side][o.limit]
        del level[o.id]
        if not level:
            del self.levels[o.side][o.limit]
            ps = self.prices[o.side]
            del ps[bisect_left(ps, o.limit)]

    def best(self, side: str) -> int | None:
        ps = self.prices[side]
        if not ps:
            return None
        return ps[-1] if side == "BUY" else ps[0]

    def front(self, taker_side: str, limit: int) -> Order | None:
        """First resting order that a taker on taker_side with this limit would meet."""
        side = OPPOSITE[taker_side]
        p = self.best(side)
        if p is None or (p > limit if taker_side == "BUY" else p < limit):
            return None
        return next(iter(self.levels[side][p].values()))

    def walk(self, taker_side: str, limit: int) -> Iterator[Order]:
        side = OPPOSITE[taker_side]
        for p in self.prices[side] if taker_side == "BUY" else reversed(self.prices[side]):
            if p > limit if taker_side == "BUY" else p < limit:
                return
            yield from self.levels[side][p].values()

    def level(self, side: str, price: int) -> tuple[int, int]:
        lv = self.levels[side].get(price, {})
        return sum(o.open_qty for o in lv.values()), len(lv)

    def depth(self, side: str, n: int) -> list[list[int]]:
        ps = self.prices[side]
        chosen = ps[::-1][:n] if side == "BUY" else ps[:n]
        return [[p, *self.level(side, p)] for p in chosen]

    def orders(self) -> Iterator[Order]:
        for side, prices in self.prices.items():
            for p in prices:
                yield from self.levels[side][p].values()

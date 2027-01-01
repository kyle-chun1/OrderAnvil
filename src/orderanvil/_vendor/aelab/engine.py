"""The deterministic exchange core.

`Engine.apply(command)` is a pure state transition: no clock, randomness, I/O or floats. The same
commands in the same order always give the same results, events, postings and state hash.
Handlers validate first and raise Reject before changing anything.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Callable
from dataclasses import asdict
from typing import Any

from .book import Book
from .ledger import CLEARING, EXTERNAL, FEES, Ledger, bucket, issuer
from .model import (
    CASH,
    MAX_BALANCE,
    MAX_DEPOSIT,
    MAX_ISSUE,
    MAX_ORDER_QTY,
    MAX_PRICE_TICKS,
    MICRO,
    Account,
    Agent,
    AgentLimits,
    FeeSchedule,
    Guards,
    Instrument,
    InvariantError,
    Limits,
    Obligation,
    Order,
    Reject,
    SurveillanceConfig,
    ceil_div,
    digest,
    next_business_day,
)
from .surveillance import Surveillance

Json = dict[str, Any]


def _int(p: Json, key: str, lo: int, hi: int, reason: str = "INVALID_FIELD") -> int:
    v = p.get(key)
    if type(v) is not int or not lo <= v <= hi:  # `type is` also refuses booleans
        raise Reject(reason, f"{key} must be an integer from {lo} to {hi}")
    return v


def _text(p: Json, key: str, limit: int = 64) -> str:
    v = p.get(key)
    if not isinstance(v, str) or not 1 <= len(v) <= limit or not v.isprintable():
        raise Reject("INVALID_FIELD", f"{key} must be 1 to {limit} printable characters")
    return v


def _id(p: Json, key: str) -> str:
    v = p.get(key)
    return v if isinstance(v, str) else ""


def _confirm(p: Json, expected: str) -> None:
    if p.get("confirm") != expected:
        raise Reject("CONFIRMATION_REQUIRED", f'repeat the target in "confirm": {expected}')


class Engine:
    def __init__(self) -> None:
        self.ledger = Ledger()
        self.seq = 0
        self.ts = 0
        self.day = "2030-01-07"
        self.session = "CLOSED"
        self.halted = False  # global emergency halt
        self.counters: dict[str, int] = {}
        self.owners: dict[str, str] = {}
        self.accounts: dict[str, Account] = {}
        self.agents: dict[str, Agent] = {}
        self.instruments: dict[str, Instrument] = {}
        self.books: dict[str, Book] = {}
        self.orders: dict[str, Order] = {}
        self.orders_by_account: dict[str, list[str]] = {}
        self.open_orders: dict[str, dict[str, None]] = {}  # account -> live order ids, in entry order
        self.obligations: dict[str, Obligation] = {}
        self.unsettled: dict[str, None] = {}
        self.unsettled_of: dict[str, dict[str, None]] = {}  # the same, by account; derived, not state
        self.executions: dict[str, list[Json]] = {}
        self.fundings: dict[str, Json] = {}
        self.infra: dict[str, str] = {}  # "account|period" -> PAID | UNPAID
        self.statements: dict[str, list[Json]] = {}
        self.fees: list[FeeSchedule] = [FeeSchedule(1, "none")]
        self.guards = Guards()
        self.default_limits = Limits()
        self.idem: dict[str, list] = {}
        self.stream_seq: dict[str, int] = {}
        self.sv = Surveillance()
        self._events: list[Json] = []
        self._dirty: dict[tuple[str, str, int], None] = {}

    # ---- entry point -------------------------------------------------------------------------

    def lookup(self, actor_id: str, key: str, ctype: str, payload: Json) -> tuple[str, Json | None]:
        """Idempotency check: NEW, REPLAY with the stored result, or CONFLICT."""
        hit = self.idem.get(f"{actor_id}|{key}")
        if hit is None:
            return "NEW", None
        return ("REPLAY", hit[1]) if hit[0] == digest([ctype, payload]) else ("CONFLICT", None)

    def apply(self, cmd: Json) -> tuple[Json, list[Json], list[list]]:
        """Apply one sequenced command. Returns (result, events, ledger postings)."""
        handler: Callable[[Json, Json], Json] | None = getattr(self, "do_" + cmd["type"], None)
        if handler is None:
            raise InvariantError(f"unknown command {cmd['type']}")
        if cmd["ts"] < self.ts:
            raise InvariantError("time went backwards")
        self.seq += 1
        self.ts = cmd["ts"]
        self._events, self._dirty = [], {}
        actor, payload = cmd["actor"], cmd["payload"]
        try:
            result = {"status": "accepted", **handler(actor, payload)}
        except Reject as r:
            if self.ledger.postings or self._events or self._dirty:
                raise InvariantError(f"reject after effects: {r.reason}") from r
            result = {"status": "rejected", "reason": r.reason, "detail": r.detail}
            if actor.get("account"):
                self._private(actor["account"], "rejected", {"command": cmd["type"], "reason": r.reason})
        result["seq"] = self.seq
        for sym, side, price in self._dirty:
            q, n = self.books[sym].level(side, price)
            self._public("book", {"symbol": sym, "side": side, "price": price, "qty": q, "orders": n})
        if cmd.get("key"):
            self.idem[f"{actor['id']}|{cmd['key']}"] = [digest([cmd["type"], payload]), result]
        return result, self._events, self.ledger.take_postings()

    # ---- small helpers -----------------------------------------------------------------------

    def _next(self, prefix: str) -> str:
        n = self.counters[prefix] = self.counters.get(prefix, 0) + 1
        return f"{prefix}{n}"

    def _emit(self, channel: str, etype: str, data: Json) -> None:
        # Each channel has its own gap-free sequence, so clients can detect loss and learn nothing
        # about how much private activity other channels carry.
        n = self.stream_seq[channel] = self.stream_seq.get(channel, 0) + 1
        self._events.append({"ch": channel, "n": n, "type": etype, "ts": self.ts, "data": data})

    def _public(self, etype: str, data: Json) -> None:
        self._emit("public", etype, data)

    def _private(self, account: str, etype: str, data: Json) -> None:
        self._emit(f"acct:{account}", etype, data)

    def _alerts(self, found: list[Json]) -> None:
        for a in found:
            self._emit("staff", "alert", a)

    def _account(self, aid: Any) -> Account:
        if not isinstance(aid, str) or aid not in self.accounts:
            raise Reject("UNKNOWN_ACCOUNT")
        return self.accounts[aid]

    def _agent(self, gid: Any) -> Agent:
        if not isinstance(gid, str) or gid not in self.agents:
            raise Reject("UNKNOWN_AGENT")
        return self.agents[gid]

    def _instrument(self, sym: Any) -> Instrument:
        if not isinstance(sym, str) or sym not in self.instruments:
            raise Reject("UNKNOWN_SYMBOL")
        return self.instruments[sym]

    def cash(self, account: str, kind: str) -> int:
        return self.ledger.get(bucket(account, CASH, kind))

    def shares(self, account: str, sym: str, kind: str) -> int:
        return self.ledger.get(bucket(account, sym, kind))

    # ---- fees --------------------------------------------------------------------------------

    def _reserve_needed(self, o: Order, remaining: int, price: int, tick: int) -> int:
        """Cash that covers `remaining` more shares at `price`, including the worst-case fee."""
        f = self.fees[o.fee_version - 1]
        notional = remaining * price * tick
        per_share = max(f.maker_per_share, f.taker_per_share) * remaining
        num = max(f.maker_ppm, f.taker_ppm) * notional
        return notional + o.fee_ps + per_share + ceil_div(o.fee_num + num, MICRO) - o.fee_charged

    def _charge(self, o: Order, qty: int, notional: int, maker: bool) -> int:
        """Fee for one fill. Rounding is up, once per order, however many fills the order gets."""
        f = self.fees[o.fee_version - 1]
        o.fee_ps += qty * (f.maker_per_share if maker else f.taker_per_share)
        o.fee_num += notional * (f.maker_ppm if maker else f.taker_ppm)
        total = o.fee_ps + ceil_div(o.fee_num, MICRO)
        fee, o.fee_charged = total - o.fee_charged, total
        return fee

    def estimate(self, sym: str, side: str, qty: int, price: int) -> Json:
        """Pre-order disclosure: the most this order can cost under the current fee schedule."""
        inst = self._instrument(sym)
        f = self.fees[-1]
        notional = qty * price * inst.tick_micro

        def fee(ps: int, ppm: int) -> int:
            return ps * qty + ceil_div(ppm * notional, MICRO)

        return {
            "symbol": sym,
            "side": side,
            "notional_micro": notional,
            "fee_version": f.version,
            "fee_schedule": f.name,
            "maker_fee_micro": fee(f.maker_per_share, f.maker_ppm),
            "taker_fee_micro": fee(f.taker_per_share, f.taker_ppm),
            "rounding": "up to the next micro-dollar, once per order",
        }

    # ---- order entry -------------------------------------------------------------------------

    def _collar(self, inst: Instrument) -> tuple[int, int]:
        b = self.guards.collar_bps
        lo = ceil_div(inst.ref_ticks * (10_000 - b), 10_000)
        hi = inst.ref_ticks * (10_000 + b) // 10_000
        return max(1, lo), min(MAX_PRICE_TICKS, hi)

    def _trading_gate(self, actor: Json, inst: Instrument) -> tuple[Account, Agent | None]:
        """Every reason not to accept new risk, checked before anything else. Fails closed."""
        acct = self._account(actor.get("account"))
        agent = self._agent(actor["agent"]) if actor.get("agent") else None
        if agent and agent.account != acct.id:
            raise Reject("UNKNOWN_AGENT")
        if self.halted:
            raise Reject("GLOBAL_HALT")
        if self.session != "OPEN":
            raise Reject("SESSION_CLOSED")
        if inst.state != "OPEN":
            raise Reject("SYMBOL_HALTED", inst.halt_reason or "")
        if acct.suspended or acct.stopped:
            raise Reject("ACCOUNT_SUSPENDED" if acct.suspended else "ACCOUNT_STOPPED")
        if agent and (agent.suspended or agent.stopped):
            raise Reject("AGENT_SUSPENDED" if agent.suspended else "AGENT_STOPPED")
        if self.ts - inst.ref_ts > self.guards.max_ref_age_ms:
            raise Reject("STALE_REFERENCE", "the synthetic reference price is too old")
        return acct, agent

    def _check_limits(
        self, acct: Account, agent: Agent | None, inst: Instrument, side: str, qty: int, price: int,
        value: int, need: int, have: int, replacing: Order | None = None,
    ) -> None:  # fmt: skip
        """Pre-trade limits. `have` already includes what a replaced order would release."""
        if qty > acct.limits.max_order_qty or (agent and qty > agent.limits.max_order_qty):
            raise Reject("MAX_ORDER_QTY")
        if value > acct.limits.max_order_value or (agent and value > agent.limits.max_order_value):
            raise Reject("MAX_ORDER_VALUE")
        if side == "BUY":
            old_open = replacing.open_qty if replacing else 0
            old_cash = replacing.reserved if replacing else 0
            new_open = qty - (replacing.filled if replacing else 0)
            held = acct.positions.get(inst.symbol, [0, 0])[0]
            if held + acct.open_buy_qty.get(inst.symbol, 0) - old_open + new_open > acct.limits.max_position:
                raise Reject("MAX_POSITION")
            exposure = sum(
                q * self.instruments[s].ref_ticks * self.instruments[s].tick_micro
                for s, (q, _) in acct.positions.items()
            )
            if exposure + self.cash(acct.id, "resv") - old_cash + need > acct.limits.max_exposure:
                raise Reject("MAX_EXPOSURE")
            if agent:
                working = sum(
                    self.orders[i].reserved
                    for i in self.open_orders[acct.id]
                    if self.orders[i].agent == agent.id and self.orders[i].side == "BUY"
                )
                if agent.session_bought + working - old_cash + need > agent.limits.session_buy_budget:
                    raise Reject("AGENT_BUDGET")
        if need > have:
            raise Reject("INSUFFICIENT_CASH" if side == "BUY" else "INSUFFICIENT_SHARES")

    def _guard(self, inst: Instrument, r: Order) -> str:
        """What to do on meeting resting order r: TRADE, PULL it, or HALT the symbol.

        Outside the guard, a price that favors the incoming order can only be a forgotten resting order,
        so that order is pulled. A price against the incoming order means the market itself has moved.
        """
        far = abs(r.limit - inst.ref_ticks) * 10_000 > self.guards.trade_guard_bps * inst.ref_ticks
        if not far:
            return "TRADE"
        return "PULL" if (r.limit > inst.ref_ticks) == (r.side == "BUY") else "HALT"

    def _price_ok(self, inst: Instrument, price: int) -> None:
        lo, hi = self._collar(inst)
        if not lo <= price <= hi:
            raise Reject("PRICE_COLLAR", f"allowed range is {lo} to {hi} ticks")

    def do_submit_order(self, actor: Json, p: Json) -> Json:
        inst = self._instrument(p.get("symbol"))
        side, otype, tif = p.get("side"), p.get("type"), p.get("tif")
        if side not in ("BUY", "SELL") or otype not in ("LIMIT", "MARKET"):
            raise Reject("INVALID_FIELD", "side must be BUY or SELL; type must be LIMIT or MARKET")
        if not isinstance(tif, str) or tif not in (
            ("DAY", "GTC", "IOC", "FOK") if otype == "LIMIT" else ("IOC", "FOK")
        ):
            raise Reject("INVALID_FIELD", "tif must be DAY, GTC, IOC or FOK; MARKET takes only IOC or FOK")
        qty = _int(p, "qty", 1, MAX_ORDER_QTY, "INVALID_QTY")
        if qty % inst.lot:
            raise Reject("INVALID_QTY", f"qty must be a multiple of {inst.lot}")
        if otype == "LIMIT":
            limit = _int(p, "price_ticks", 1, MAX_PRICE_TICKS, "INVALID_PRICE")
        elif p.get("price_ticks") is not None:
            raise Reject("INVALID_PRICE", "MARKET orders take no price_ticks")
        acct, agent = self._trading_gate(actor, inst)
        lo, hi = self._collar(inst)
        if otype == "MARKET":
            limit = hi if side == "BUY" else lo
        else:
            self._price_ok(inst, limit)
        if len(self.open_orders[acct.id]) >= acct.limits.max_open_orders:
            raise Reject("MAX_OPEN_ORDERS")

        n = self.counters.get("O", 0) + 1
        o = Order(
            id=f"O{n}", account=acct.id, agent=agent.id if agent else None, owner=acct.owner,
            symbol=inst.symbol, side=side, type=otype, tif=tif, qty=qty, limit=limit,
            ts=self.ts, prio=self.seq, fee_version=self.fees[-1].version,
        )  # fmt: skip
        value = qty * limit * inst.tick_micro
        if side == "BUY":
            need, have = self._reserve_needed(o, qty, limit, inst.tick_micro), self.cash(acct.id, "avail")
        else:
            need, have = qty, self.shares(acct.id, inst.symbol, "avail")
        self._check_limits(acct, agent, inst, side, qty, limit, value, need, have)

        # Accepted from here on.
        self._next("O")
        self.orders[o.id] = o
        self.orders_by_account[acct.id].append(o.id)
        self._reserve(o, need)
        if side == "BUY":
            acct.open_buy_qty[inst.symbol] = acct.open_buy_qty.get(inst.symbol, 0) + qty
        self.open_orders[acct.id][o.id] = None
        self._alerts(self.sv.on_order(self, o))
        self._private(acct.id, "order_accepted", self.order_view(o))
        if tif == "FOK" and not self._fok_fillable(o, inst):
            self._finish(o, "CANCELED", "FOK_NOT_FILLABLE")
        else:
            self._match(o, inst)
            if o.live and tif in ("IOC", "FOK"):
                self._finish(o, "CANCELED", "IOC_REMAINDER")
            elif o.live:
                self._rest(o)
        return {"order": self.order_view(o)}

    def do_replace_order(self, actor: Json, p: Json) -> Json:
        """Change total quantity and/or price.

        A pure size decrease keeps queue priority. Any price change or size increase loses it: the
        order is taken out and re-enters as a new arrival, so it may trade immediately.
        """
        o = self._own_live_order(actor, p)
        inst = self.instruments[o.symbol]
        acct, _ = self._trading_gate(actor, inst)
        agent = self.agents[o.agent] if o.agent else None
        qty = _int(p, "qty", 1, MAX_ORDER_QTY, "INVALID_QTY") if p.get("qty") is not None else o.qty
        price = o.limit
        if p.get("price_ticks") is not None:
            price = _int(p, "price_ticks", 1, MAX_PRICE_TICKS, "INVALID_PRICE")
        if qty == o.qty and price == o.limit:
            raise Reject("NO_CHANGE")
        if qty % inst.lot or qty <= o.filled:
            raise Reject("INVALID_QTY", f"qty is the new total: a multiple of {inst.lot}, above {o.filled}")
        keeps_priority = price == o.limit and qty < o.qty
        value = qty * price * inst.tick_micro
        left = qty - o.filled
        if o.side == "BUY":
            need, have = self._reserve_needed(o, left, price, inst.tick_micro), self.cash(acct.id, "avail")
        else:
            need, have = left, self.shares(acct.id, o.symbol, "avail")
        if not keeps_priority:  # a pure decrease only lowers risk, so no limit may stand in its way
            self._price_ok(inst, price)
            self._check_limits(acct, agent, inst, o.side, qty, price, value, need, have + o.reserved, o)

        self._dirty[(o.symbol, o.side, o.limit)] = None
        if not keeps_priority:
            self.books[o.symbol].remove(o)
        if o.side == "BUY":
            acct.open_buy_qty[o.symbol] += left - o.open_qty
        self._reserve(o, need)
        o.qty, o.limit = qty, price
        self._alerts(self.sv.on_replace(self, o))
        self._private(acct.id, "order_replaced", self.order_view(o))
        if not keeps_priority:
            o.prio = self.seq
            self._match(o, inst)
            if o.live:
                self._rest(o)
        return {"order": self.order_view(o), "kept_priority": keeps_priority}

    def do_cancel_order(self, actor: Json, p: Json) -> Json:
        """Cancels always work: during halts, outside the session, and for suspended accounts."""
        o = self._own_live_order(actor, p)
        self._finish(o, "CANCELED", "USER_CANCEL")
        self._alerts(self.sv.on_cancel(self, o))
        return {"order": self.order_view(o)}

    def do_cancel_all(self, actor: Json, p: Json) -> Json:
        acct = self._account(actor.get("account"))
        return {"canceled": self._cancel_open(acct.id, actor.get("agent"), "USER_CANCEL")}

    def _own_live_order(self, actor: Json, p: Json) -> Order:
        o = self.orders.get(_id(p, "order_id"))
        # The same answer for "not yours" and "does not exist", so ids reveal nothing.
        if o is None or o.account != actor.get("account") or actor.get("agent") not in (None, o.agent):
            raise Reject("UNKNOWN_ORDER")
        if not o.live:
            raise Reject("ORDER_NOT_OPEN", o.status)
        return o

    # ---- matching ----------------------------------------------------------------------------

    def _fok_fillable(self, o: Order, inst: Instrument) -> bool:
        need = o.qty
        for r in self.books[o.symbol].walk(o.side, o.limit):
            step = self._guard(inst, r)
            if step == "PULL":
                continue
            if r.owner == o.owner:
                self._alerts(self.sv.on_self_trade(self, o, r))
                return False
            if step == "HALT":
                return False
            need -= r.open_qty
            if need <= 0:
                return True
        return False

    def _match(self, o: Order, inst: Instrument) -> None:
        book = self.books[o.symbol]
        while o.open_qty:
            r = book.front(o.side, o.limit)
            if r is None:
                return
            step = self._guard(inst, r)
            if step == "PULL":
                self._finish(r, "CANCELED", "TRADE_GUARD")
                continue
            if r.owner == o.owner:
                # Self-trade prevention: cancel the newest. The resting order keeps its place.
                self._alerts(self.sv.on_self_trade(self, o, r))
                self._finish(o, "CANCELED", "SELF_TRADE_PREVENTED")
                return
            if step == "HALT":
                # Canceling the remainder means a halted book can never be left crossed.
                self._halt(inst, "VOLATILITY_GUARD")
                self._finish(o, "CANCELED", "VOLATILITY_GUARD")
                return
            self._fill(o, r, min(o.open_qty, r.open_qty), inst)

    def _fill(self, taker: Order, maker: Order, qty: int, inst: Instrument) -> None:
        price = maker.limit  # trades print at the resting order's price
        notional = qty * price * inst.tick_micro
        tid = self._next("T")
        taker_fee = self._charge(taker, qty, notional, maker=False)
        maker_fee = self._charge(maker, qty, notional, maker=True)
        buy, sell = (taker, maker) if taker.side == "BUY" else (maker, taker)
        buy_fee, sell_fee = (taker_fee, maker_fee) if taker.side == "BUY" else (maker_fee, taker_fee)
        for o in (taker, maker):
            o.filled += qty

        # Trade date: both sides stay locked in `pend` until settlement.
        mv, L = self.ledger.move, bucket
        mv(L(buy.account, CASH, "resv"), L(buy.account, CASH, "pend"), notional + buy_fee, "trade", tid)
        buy.reserved -= notional + buy_fee
        self._reserve(buy, self._reserve_needed(buy, buy.open_qty, buy.limit, inst.tick_micro) if buy.open_qty else 0)
        mv(L(sell.account, inst.symbol, "resv"), L(sell.account, inst.symbol, "pend"), qty, "trade", tid)
        sell.reserved -= qty

        ob = Obligation(
            id=tid, symbol=inst.symbol, qty=qty, price=price, notional=notional, buyer=buy.account,
            seller=sell.account, buy_fee=buy_fee, sell_fee=sell_fee, trade_date=self.day,
            settle_date=next_business_day(self.day), taker_side=taker.side, ts=self.ts,
        )  # fmt: skip
        self.obligations[tid] = ob
        self._track(ob)

        # Trade-date positions with weighted average cost; buy fees are part of cost.
        ba, sa = self.accounts[buy.account], self.accounts[sell.account]
        ba.open_buy_qty[inst.symbol] -= qty
        pos = ba.positions.setdefault(inst.symbol, [0, 0])
        pos[0] += qty
        pos[1] += notional + buy_fee
        spos = sa.positions[inst.symbol]
        out = spos[1] * qty // spos[0]
        spos[0] -= qty
        spos[1] -= out
        if not spos[0]:
            del sa.positions[inst.symbol]
        sa.realized += notional - sell_fee - out
        ba.trade_fees += buy_fee
        sa.trade_fees += sell_fee
        if buy.agent:
            self.agents[buy.agent].session_bought += notional + buy_fee

        inst.last_ticks = price
        inst.volume += qty
        self._public("trade", {"id": tid, "symbol": inst.symbol, "price": price, "qty": qty, "taker_side": taker.side})
        for o, fee, role in ((taker, taker_fee, "TAKER"), (maker, maker_fee, "MAKER")):
            o.status = "PARTIALLY_FILLED" if o.open_qty else "FILLED"
            ex = {
                "trade_id": tid, "order_id": o.id, "agent": o.agent, "symbol": inst.symbol, "side": o.side,
                "price": price, "qty": qty, "notional_micro": notional, "fee_micro": fee,
                "fee_version": o.fee_version, "liquidity": role, "trade_date": ob.trade_date,
                "settle_date": ob.settle_date, "ts": self.ts,
            }  # fmt: skip
            self.executions[o.account].append(ex)
            self._private(o.account, "fill", ex)
            if not o.open_qty:
                self._close(o)
        self._dirty[(maker.symbol, maker.side, maker.limit)] = None
        if not maker.open_qty:
            self.books[maker.symbol].remove(maker)
        self._alerts(self.sv.on_trade(self, taker, maker, qty, price, inst))

    def _track(self, ob: Obligation) -> None:
        self.unsettled[ob.id] = None
        for a in (ob.buyer, ob.seller):
            self.unsettled_of.setdefault(a, {})[ob.id] = None

    def _reserve(self, o: Order, target: int) -> None:
        """Move value between avail and resv until the order holds exactly `target`."""
        asset = CASH if o.side == "BUY" else o.symbol
        avail, resv = bucket(o.account, asset, "avail"), bucket(o.account, asset, "resv")
        delta = target - o.reserved
        if delta > 0:
            self.ledger.move(avail, resv, delta, "reserve", o.id)
        elif delta < 0:
            self.ledger.move(resv, avail, -delta, "release", o.id)
        o.reserved = target

    def _rest(self, o: Order) -> None:
        self.books[o.symbol].add(o)
        self._dirty[(o.symbol, o.side, o.limit)] = None

    def _close(self, o: Order) -> None:
        self.open_orders[o.account].pop(o.id, None)

    def _finish(self, o: Order, status: str, reason: str) -> None:
        """End a live order, resting or not, and give back everything it still holds."""
        level = self.books[o.symbol].levels[o.side].get(o.limit, {})
        if o.id in level:
            self.books[o.symbol].remove(o)
            self._dirty[(o.symbol, o.side, o.limit)] = None
        if o.side == "BUY":
            self.accounts[o.account].open_buy_qty[o.symbol] -= o.open_qty
        o.status, o.reason = status, reason
        self._close(o)
        self._reserve(o, 0)
        self._private(o.account, "order_closed", self.order_view(o))

    def _cancel_open(self, account: str, agent: str | None, reason: str) -> int:
        ids = [i for i in self.open_orders[account] if agent is None or self.orders[i].agent == agent]
        for i in ids:
            self._finish(self.orders[i], "CANCELED", reason)
            if reason in ("USER_CANCEL", "STOPPED"):  # an operator's suspension is not the trader's doing
                self._alerts(self.sv.on_cancel(self, self.orders[i], bulk=True))
        return len(ids)

    # ---- controls ----------------------------------------------------------------------------

    def _halt(self, inst: Instrument, reason: str) -> None:
        inst.state, inst.halt_reason = "HALTED", reason
        self._public("halt", {"symbol": inst.symbol, "reason": reason})

    def do_halt(self, actor: Json, p: Json) -> Json:
        """Halt one symbol, or everything with symbol ALL. Resting orders stay and can be canceled."""
        sym = p.get("symbol")
        inst = None if sym == "ALL" else self._instrument(sym)
        _confirm(p, "ALL" if inst is None else inst.symbol)
        note = _text(p, "reason", 200)
        if inst is None:
            self.halted = True
            self._public("halt", {"symbol": "ALL", "reason": "OPERATOR"})
        else:
            self._halt(inst, "OPERATOR")
        return {"symbol": sym, "note": note}

    def do_resume(self, actor: Json, p: Json) -> Json:
        """Resume. Orders that drifted outside the price collar are canceled first."""
        sym = p.get("symbol")
        inst = None if sym == "ALL" else self._instrument(sym)
        _confirm(p, "ALL" if inst is None else inst.symbol)
        if not (self.halted if inst is None else inst.state == "HALTED"):
            raise Reject("NOT_HALTED")
        # Resuming ALL lifts only the global halt. Symbols halted on their own stay halted.
        coming = [inst] if inst else [i for i in self.instruments.values() if i.state == "OPEN"]
        for i in coming:
            if self.ts - i.ref_ts > self.guards.max_ref_age_ms:
                raise Reject("STALE_REFERENCE", f"set a fresh reference price for {i.symbol} first")
        purged = 0
        for i in coming:
            lo, hi = self._collar(i)
            for o in [o for o in self.books[i.symbol].orders() if not lo <= o.limit <= hi]:
                self._finish(o, "CANCELED", "RESUME_PURGE")
                purged += 1
        if inst is None:
            self.halted = False
        else:
            inst.state, inst.halt_reason = "OPEN", None
            inst.highs, inst.lows = [], []  # a person has looked at the move, so measure from here
        self._public("resume", {"symbol": sym})
        return {"symbol": sym, "purged": purged}

    def _target(self, actor: Json, p: Json) -> Account | Agent:
        """Account holders reach their own account and agents; an agent only itself; staff anything."""
        scope = p.get("scope")
        if scope not in ("account", "agent"):
            raise Reject("INVALID_FIELD", "scope must be account or agent")
        t: Account | Agent = self._account(p.get("id")) if scope == "account" else self._agent(p.get("id"))
        mine = t.id if isinstance(t, Account) else t.account
        if actor.get("account") and mine != actor["account"]:
            raise Reject("UNKNOWN_ACCOUNT" if scope == "account" else "UNKNOWN_AGENT")
        if actor.get("agent") and (not isinstance(t, Agent) or t.id != actor["agent"]):
            raise Reject("NOT_PERMITTED", "an agent can stop only itself")
        return t

    def _set_flag(self, t: Account | Agent, flag: str, on: bool, reason: str) -> Json:
        setattr(t, flag, on)
        acct = t.id if isinstance(t, Account) else t.account
        n = self._cancel_open(acct, None if isinstance(t, Account) else t.id, reason) if on else 0
        self._private(acct, "control", {"id": t.id, flag: on, "canceled": n})
        return {"id": t.id, flag: on, "canceled": n}

    def do_stop(self, actor: Json, p: Json) -> Json:
        return self._set_flag(self._target(actor, p), "stopped", True, "STOPPED")

    def do_unstop(self, actor: Json, p: Json) -> Json:
        t = self._target(actor, p)
        if actor.get("agent"):
            raise Reject("NOT_PERMITTED", "only the account holder can restart an agent")
        return self._set_flag(t, "stopped", False, "")

    def do_suspend(self, actor: Json, p: Json) -> Json:
        t = self._target(actor, p)
        _confirm(p, t.id)
        return self._set_flag(t, "suspended", True, "SUSPENDED")

    def do_restore(self, actor: Json, p: Json) -> Json:
        t = self._target(actor, p)
        _confirm(p, t.id)
        return self._set_flag(t, "suspended", False, "")

    # ---- setup and configuration ----------------------------------------------------------------

    def do_configure(self, actor: Json, p: Json) -> Json:
        """Replace whole config sections: guards, default_limits, surveillance. Exact integer fields only."""
        kinds = {"guards": (Guards, "guards"), "default_limits": (Limits, "default_limits")}
        new: dict[str, Any] = {}
        for name, value in p.items():
            if name == "surveillance":
                new[name] = self._ints(SurveillanceConfig, value)
            elif name in kinds:
                new[name] = self._ints(kinds[name][0], value)
            else:
                raise Reject("INVALID_FIELD", name)
        g = new.get("guards")
        if g and not (0 < g.collar_bps < 10_000 and 0 < g.trade_guard_bps < 10_000):
            raise Reject("INVALID_FIELD", "guards are in basis points below 10000")
        if g and not 0 < g.move_window_ms <= 86_400_000:
            raise Reject("INVALID_FIELD", "move_window_ms must be at most one day")
        for name, value in new.items():
            if name == "surveillance":
                self.sv.config = value
            else:
                setattr(self, name, value)
        return {"configured": sorted(new)}

    @staticmethod
    def _ints(cls: type, value: Any, base: Any = None) -> Any:
        names = set(cls.__dataclass_fields__)  # type: ignore[attr-defined]
        if not isinstance(value, dict) or not set(value) <= names:
            raise Reject("INVALID_FIELD", f"known fields: {sorted(names)}")
        for k in value:
            _int(value, k, 0, MAX_BALANCE)
        return cls(**{**(asdict(base) if base else {}), **value})

    def do_list_instrument(self, actor: Json, p: Json) -> Json:
        sym = _text(p, "symbol", 12)
        if not sym.startswith("LAB-") or not sym[4:].isalnum() or not sym.isascii() or sym != sym.upper():
            raise Reject("INVALID_FIELD", "symbols are fictional and start with LAB-")
        if sym in self.instruments:
            raise Reject("ALREADY_EXISTS")
        ref = _int(p, "ref_ticks", 1, MAX_PRICE_TICKS)
        tick = _int(p, "tick_micro", 10_000, 1_000_000)
        lot = _int(p, "lot", 1, 1_000)
        self.instruments[sym] = Instrument(sym, _text(p, "name"), tick, lot, ref, self.ts)
        self.books[sym] = Book()
        self._public("listed", {"symbol": sym})
        return {"symbol": sym}

    def do_create_account(self, actor: Json, p: Json) -> Json:
        """Create an account for a new or existing beneficial owner."""
        if p.get("owner") is None:
            name = _text(p, "owner_name")
            owner = self._next("W")
            self.owners[owner] = name
        else:
            owner = _id(p, "owner")
            if owner not in self.owners:
                raise Reject("UNKNOWN_OWNER")
        aid = self._next("A")
        self.accounts[aid] = Account(aid, owner, Limits(**asdict(self.default_limits)))
        self.orders_by_account[aid], self.open_orders[aid] = [], {}
        self.executions[aid], self.statements[aid] = [], []
        return {"account": aid, "owner": owner}

    def do_create_agent(self, actor: Json, p: Json) -> Json:
        acct = self._account(p.get("account"))
        name = _text(p, "name")
        if actor.get("account") and actor["account"] != acct.id:
            raise Reject("UNKNOWN_ACCOUNT")
        if sum(g.account == acct.id for g in self.agents.values()) >= 20:
            raise Reject("MAX_AGENTS")
        gid = self._next("G")
        self.agents[gid] = Agent(gid, acct.id, name)
        return {"agent": gid, "account": acct.id}

    def do_set_account_limits(self, actor: Json, p: Json) -> Json:
        acct = self._account(p.get("account"))
        acct.limits = self._ints(Limits, p.get("limits"), acct.limits)
        return {"account": acct.id, "limits": asdict(acct.limits)}

    def do_set_agent_limits(self, actor: Json, p: Json) -> Json:
        """The account holder divides the account's budget between agents. Account limits still apply."""
        agent = self._agent(p.get("agent"))
        if actor.get("account") and actor["account"] != agent.account:
            raise Reject("UNKNOWN_AGENT")
        agent.limits = self._ints(AgentLimits, p.get("limits"), agent.limits)
        return {"agent": agent.id, "limits": asdict(agent.limits)}

    def do_set_fees(self, actor: Json, p: Json) -> Json:
        """Add a fee version. Orders keep the version that was in force when they were accepted."""
        rates = {k: v for k, v in p.items() if k != "name"}
        if not set(rates) <= set(FeeSchedule.CAPS):
            raise Reject("INVALID_FIELD", f"known fields: {sorted(FeeSchedule.CAPS)}")
        self.fees.append(FeeSchedule(len(self.fees) + 1, _text(p, "name"), **rates))
        self._public("fees", asdict(self.fees[-1]))
        return {"fees": asdict(self.fees[-1])}

    def do_set_reference(self, actor: Json, p: Json) -> Json:
        inst = self._instrument(p.get("symbol"))
        ref = _int(p, "ref_ticks", 1, MAX_PRICE_TICKS)
        moved = self._moved_too_far(inst, ref)
        inst.ref_ticks, inst.ref_ts = ref, self.ts
        self._public("reference", {"symbol": inst.symbol, "ref_ticks": ref})
        if moved and inst.state == "OPEN":
            self._halt(inst, "PRICE_MOVE")
        return {"symbol": inst.symbol, "ref_ticks": ref, "state": inst.state}

    def _moved_too_far(self, inst: Instrument, ref: int) -> bool:
        """Compare a new reference with the highest and lowest one of the last few minutes."""
        for side, sign in ((inst.highs, 1), (inst.lows, -1)):
            for p in (inst.ref_ticks, ref):  # the old price held until now
                while side and sign * side[-1][1] <= sign * p:
                    side.pop()
                side.append([self.ts, p])
            while side[0][0] < self.ts - self.guards.move_window_ms:
                side.pop(0)
        high, low, limit = inst.highs[0][1], inst.lows[0][1], self.guards.move_halt_bps
        return (high - ref) * 10_000 > limit * high or (ref - low) * 10_000 > limit * low

    # ---- simulated funding -----------------------------------------------------------------------

    def do_deposit(self, actor: Json, p: Json) -> Json:
        """A genuine external funding event. Trading proceeds never come through here."""
        acct = self._account(p.get("account"))
        gross = _int(p, "amount_micro", 1, MAX_DEPOSIT)
        if gross - self.ledger.get(EXTERNAL) > MAX_BALANCE:
            raise Reject("FUNDING_CAP", "the lab holds as much cash as it can represent exactly")
        fee = self.fees[-1].deposit_fee(gross)
        fid = self._next("F")
        avail = bucket(acct.id, CASH, "avail")
        self.ledger.move(EXTERNAL, avail, gross, "deposit", fid)
        self.ledger.move(avail, FEES, fee, "deposit_fee", fid)
        acct.deposits_gross += gross
        acct.deposit_fees += fee
        f = {
            "id": fid, "kind": "DEPOSIT", "account": acct.id, "gross_micro": gross, "fee_micro": fee,
            "fee_version": self.fees[-1].version, "status": "COMPLETED", "ts": self.ts,
        }  # fmt: skip
        self.fundings[fid] = f
        self._private(acct.id, "funding", f)
        return {"funding": dict(f)}

    def do_reverse_deposit(self, actor: Json, p: Json) -> Json:
        """A failed deposit: takes the money back and refunds the fee, or refuses. Never overdraws."""
        f = self.fundings.get(_id(p, "funding_id"))
        if f is None or f["kind"] != "DEPOSIT":
            raise Reject("UNKNOWN_FUNDING")
        _confirm(p, f["id"])
        if f["status"] != "COMPLETED":
            raise Reject("ALREADY_REVERSED")
        acct = self.accounts[f["account"]]
        if self.cash(acct.id, "avail") < f["gross_micro"] - f["fee_micro"]:
            raise Reject("INSUFFICIENT_CASH", "the deposit is in use; stop the account and settle first")
        avail = bucket(acct.id, CASH, "avail")
        self.ledger.move(FEES, avail, f["fee_micro"], "deposit_fee_refund", f["id"])
        self.ledger.move(avail, EXTERNAL, f["gross_micro"], "deposit_reversal", f["id"])
        acct.deposits_gross -= f["gross_micro"]
        acct.deposit_fees -= f["fee_micro"]
        f["status"] = "REVERSED"
        self._private(acct.id, "funding", dict(f))
        return {"funding": dict(f)}

    def do_withdraw(self, actor: Json, p: Json) -> Json:
        acct = self._account(p.get("account"))
        amount = _int(p, "amount_micro", 1, MAX_BALANCE)
        if self.cash(acct.id, "avail") < amount:
            raise Reject("INSUFFICIENT_CASH", "only settled, unreserved cash can leave")
        fid = self._next("F")
        self.ledger.move(bucket(acct.id, CASH, "avail"), EXTERNAL, amount, "withdrawal", fid)
        acct.withdrawals += amount
        f = {
            "id": fid, "kind": "WITHDRAWAL", "account": acct.id, "gross_micro": amount, "fee_micro": 0,
            "fee_version": self.fees[-1].version, "status": "COMPLETED", "ts": self.ts,
        }  # fmt: skip
        self.fundings[fid] = f
        self._private(acct.id, "funding", f)
        return {"funding": dict(f)}

    def do_issue_shares(self, actor: Json, p: Json) -> Json:
        """Initial inventory. Cost basis is the reference price at issuance."""
        acct = self._account(p.get("account"))
        inst = self._instrument(p.get("symbol"))
        qty = _int(p, "qty", 1, MAX_ISSUE)
        if qty % inst.lot:
            raise Reject("INVALID_QTY", f"qty must be a multiple of {inst.lot}")
        if (inst.issued + qty) * inst.ref_ticks * inst.tick_micro > MAX_BALANCE:
            raise Reject("ISSUANCE_CAP")
        ref = self._next("I")
        self.ledger.move(issuer(inst.symbol), bucket(acct.id, inst.symbol, "avail"), qty, "issuance", ref)
        value = qty * inst.ref_ticks * inst.tick_micro
        pos = acct.positions.setdefault(inst.symbol, [0, 0])
        pos[0] += qty
        pos[1] += value
        inst.issued += qty
        acct.issued_value += value
        self._private(acct.id, "issuance", {"id": ref, "symbol": inst.symbol, "qty": qty})
        return {"id": ref, "account": acct.id, "symbol": inst.symbol, "qty": qty}

    def do_charge_infrastructure(self, actor: Json, p: Json) -> Json:
        """Monthly plan fee. At most once per account and period; accounts that can't pay stay UNPAID."""
        period = _text(p, "period", 7)
        if not re.fullmatch("20[0-9]{2}-(0[1-9]|1[0-2])", period):  # one spelling per month
            raise Reject("INVALID_FIELD", "period is YYYY-MM")
        fee = self.fees[-1].monthly_micro
        if not fee:
            raise Reject("NO_FEE", "the current schedule has no monthly fee")
        paid = unpaid = 0
        for acct in self.accounts.values():
            key = f"{acct.id}|{period}"
            if self.infra.get(key) == "PAID":
                continue
            ok = self.cash(acct.id, "avail") >= fee
            if ok:
                self.ledger.move(bucket(acct.id, CASH, "avail"), FEES, fee, "infrastructure_fee", key)
                acct.infra_fees += fee
            self.infra[key] = "PAID" if ok else "UNPAID"
            paid, unpaid = paid + ok, unpaid + (not ok)
            self._private(
                acct.id, "infrastructure_fee", {"period": period, "fee_micro": fee, "status": self.infra[key]}
            )
        return {"period": period, "paid": paid, "unpaid": unpaid, "fee_micro": fee}

    # ---- sessions and settlement --------------------------------------------------------------

    def do_open_session(self, actor: Json, p: Json) -> Json:
        """Start the next business day: settle what is due, reset session counters, open."""
        if self.session == "OPEN":
            raise Reject("SESSION_OPEN")
        if self.counters.get("S"):
            self.day = next_business_day(self.day)
        self._next("S")
        done = [self._settle(self.obligations[i]) for i in list(self.unsettled)
                if self.obligations[i].settle_date <= self.day]  # fmt: skip
        for g in self.agents.values():
            g.session_bought = 0
        for inst in self.instruments.values():
            inst.volume = 0
        self.sv.reset()
        self.session = "OPEN"
        self._public("session", {"state": "OPEN", "day": self.day})
        return {"day": self.day, "settled": sum(done), "failed": len(done) - sum(done)}

    def do_close_session(self, actor: Json, p: Json) -> Json:
        """End the day: DAY orders expire, GTC orders stay, every account gets a statement."""
        if self.session != "OPEN":
            raise Reject("SESSION_CLOSED")
        expired = 0
        for live in self.open_orders.values():
            for oid in list(live):
                if self.orders[oid].tif == "DAY":
                    self._finish(self.orders[oid], "EXPIRED", "END_OF_DAY")
                    expired += 1
        self.session = "CLOSED"
        for aid in self.accounts:
            self.statements[aid].append({"day": self.day, **self.portfolio(aid)})
        self._public("session", {"state": "CLOSED", "day": self.day})
        return {"day": self.day, "expired": expired}

    def _settle(self, ob: Obligation) -> bool:
        ob.attempts += 1
        parties = {ob.buyer, ob.seller}
        if ob.inject_failure:
            ob.inject_failure, ob.status = False, "FAILED"
            self._emit("staff", "settlement_failed", {"trade_id": ob.id})
        else:
            mv, L = self.ledger.move, bucket
            cash, stock = bucket(CLEARING, CASH, "transit"), bucket(CLEARING, ob.symbol, "transit")
            # Delivery versus payment: both legs are in this one command, or neither happens.
            mv(L(ob.buyer, CASH, "pend"), cash, ob.notional + ob.buy_fee, "settle", ob.id)
            mv(L(ob.seller, ob.symbol, "pend"), stock, ob.qty, "settle", ob.id)
            mv(cash, L(ob.seller, CASH, "avail"), ob.notional - ob.sell_fee, "settle", ob.id)
            mv(cash, FEES, ob.buy_fee + ob.sell_fee, "trade_fee", ob.id)
            mv(stock, L(ob.buyer, ob.symbol, "avail"), ob.qty, "settle", ob.id)
            ob.status = "SETTLED"
            del self.unsettled[ob.id]
            for a in parties:
                del self.unsettled_of[a][ob.id]
        for a in sorted(parties):
            self._private(a, "settlement", {"trade_id": ob.id, "status": ob.status})
        return ob.status == "SETTLED"

    def _obligation(self, p: Json) -> Obligation:
        ob = self.obligations.get(_id(p, "trade_id"))
        if ob is None:
            raise Reject("UNKNOWN_TRADE")
        if ob.status == "SETTLED":
            raise Reject("ALREADY_SETTLED")
        return ob

    def do_inject_settlement_failure(self, actor: Json, p: Json) -> Json:
        ob = self._obligation(p)
        ob.inject_failure = True
        return {"trade_id": ob.id}

    def do_retry_settlement(self, actor: Json, p: Json) -> Json:
        ob = self._obligation(p)
        if ob.status != "FAILED":
            raise Reject("NOT_FAILED")
        self._settle(ob)
        return {"trade_id": ob.id, "settlement": ob.status}

    def do_review_case(self, actor: Json, p: Json) -> Json:
        return {"case": self.sv.review(p.get("case_id"), p.get("status"), _text(p, "note", 500), actor["id"])}

    # ---- views (read only) ----------------------------------------------------------------------

    @staticmethod
    def order_view(o: Order) -> Json:
        return {
            "id": o.id, "agent": o.agent, "symbol": o.symbol, "side": o.side, "type": o.type, "tif": o.tif,
            "qty": o.qty, "filled": o.filled, "price_ticks": o.limit, "status": o.status, "reason": o.reason,
            "reserved": o.reserved, "fee_micro": o.fee_charged, "fee_version": o.fee_version, "ts": o.ts,
        }  # fmt: skip

    def portfolio(self, aid: str) -> Json:
        """Marked to the synthetic reference price. A demonstration, not tax or performance reporting."""
        a = self.accounts[aid]
        receivable = payable_shares = 0
        incoming: dict[str, int] = {}
        for t in self.unsettled_of.get(aid, ()):
            ob = self.obligations[t]
            if ob.seller == aid:
                receivable += ob.notional - ob.sell_fee
                payable_shares += ob.qty
            if ob.buyer == aid:
                incoming[ob.symbol] = incoming.get(ob.symbol, 0) + ob.qty
        positions, value, cost = [], 0, 0
        for sym in sorted(set(a.positions) | {s for s in self.instruments if self.shares(aid, s, "pend")}):
            qty, basis = a.positions.get(sym, [0, 0])
            inst = self.instruments[sym]
            mark = qty * inst.ref_ticks * inst.tick_micro
            value, cost = value + mark, cost + basis
            positions.append({
                "symbol": sym, "qty": qty, "available": self.shares(aid, sym, "avail"),
                "reserved": self.shares(aid, sym, "resv"), "delivering": self.shares(aid, sym, "pend"),
                "receiving": incoming.get(sym, 0), "cost_micro": basis, "mark_ticks": inst.ref_ticks,
                "value_micro": mark, "unrealized_micro": mark - basis,
            })  # fmt: skip
        cash = {k: self.cash(aid, k) for k in ("avail", "resv", "pend")}
        return {
            "account": aid, "cash_available_micro": cash["avail"], "cash_reserved_micro": cash["resv"],
            "cash_paying_micro": cash["pend"], "cash_receivable_micro": receivable, "positions": positions,
            "equity_micro": cash["avail"] + cash["resv"] + receivable + value,
            "realized_micro": a.realized, "unrealized_micro": value - cost, "trade_fees_micro": a.trade_fees,
            "deposit_fees_micro": a.deposit_fees, "infrastructure_fees_micro": a.infra_fees,
            "deposits_gross_micro": a.deposits_gross, "withdrawals_micro": a.withdrawals,
            "issued_value_micro": a.issued_value, "cost_basis": "weighted average, buy fees included",
        }  # fmt: skip

    def quote(self, sym: str, now: int | None = None) -> Json:
        """`now` is the reader's clock. Without it, age is measured to the last command."""
        inst, book = self._instrument(sym), self.books[sym]
        bid, ask = book.best("BUY"), book.best("SELL")
        return {
            "symbol": sym, "name": inst.name, "tick_micro": inst.tick_micro, "lot": inst.lot,
            "state": "HALTED" if self.halted else inst.state if self.session == "OPEN" else "CLOSED",
            "halt_reason": "GLOBAL_HALT" if self.halted else inst.halt_reason,
            "bid": bid, "bid_qty": book.level("BUY", bid)[0] if bid else 0,
            "ask": ask, "ask_qty": book.level("SELL", ask)[0] if ask else 0,
            "last": inst.last_ticks, "volume": inst.volume, "ref_ticks": inst.ref_ticks, "ref_ts": inst.ref_ts,
            "ref_stale": max(self.ts, now or 0) - inst.ref_ts > self.guards.max_ref_age_ms,
        }  # fmt: skip

    # ---- state capture -----------------------------------------------------------------------------

    PLAIN = ("seq", "ts", "day", "session", "halted", "counters", "owners", "orders_by_account", "open_orders",
             "unsettled", "executions", "fundings", "infra", "statements", "idem", "stream_seq")  # fmt: skip

    def to_state(self) -> Json:
        return {
            **{k: getattr(self, k) for k in self.PLAIN},
            "balances": self.ledger.balances,
            "accounts": {k: asdict(v) for k, v in self.accounts.items()},
            "agents": {k: asdict(v) for k, v in self.agents.items()},
            "instruments": {k: asdict(v) for k, v in self.instruments.items()},
            "orders": {k: asdict(v) for k, v in self.orders.items()},
            "obligations": {k: asdict(v) for k, v in self.obligations.items()},
            "book_orders": {s: [o.id for o in b.orders()] for s, b in self.books.items()},
            "fees": [asdict(f) for f in self.fees],
            "guards": asdict(self.guards),
            "default_limits": asdict(self.default_limits),
            "surveillance": self.sv.to_state(),
        }

    @classmethod
    def from_state(cls, s: Json) -> Engine:
        e = cls()
        for k in cls.PLAIN:
            setattr(e, k, s[k])
        e.ledger = Ledger(s["balances"])
        for k, v in s["accounts"].items():
            e.accounts[k] = Account(**{**v, "limits": Limits(**v["limits"])})
        for k, v in s["agents"].items():
            e.agents[k] = Agent(**{**v, "limits": AgentLimits(**v["limits"])})
        e.instruments = {k: Instrument(**v) for k, v in s["instruments"].items()}
        e.orders = {k: Order(**v) for k, v in s["orders"].items()}
        e.obligations = {k: Obligation(**v) for k, v in s["obligations"].items()}
        for tid in s["unsettled"]:
            e._track(e.obligations[tid])
        e.fees = [FeeSchedule(**f) for f in s["fees"]]
        e.guards = Guards(**s["guards"])
        e.default_limits = Limits(**s["default_limits"])
        e.sv = Surveillance.from_state(s["surveillance"])
        for sym in e.instruments:
            e.books[sym] = Book()
            # Priority inside a level is (prio, id): prio is the command that queued the order.
            for oid in sorted(s["book_orders"][sym], key=lambda i: e.orders[i].prio):
                e.books[sym].add(e.orders[oid])
        return e

    def state_hash(self) -> str:
        """Hash of the state in its own order: iteration order drives behavior, so it must match too."""
        return hashlib.sha256(json.dumps(self.to_state(), separators=(",", ":")).encode()).hexdigest()

    # ---- invariants ---------------------------------------------------------------------------------

    def check(self) -> Json:
        """Recompute what the state implies and compare. Raises InvariantError on any difference."""

        def need(ok: bool, what: str) -> None:
            if not ok:
                raise InvariantError(what)

        totals: dict[str, int] = {}
        for key, v in self.ledger.balances.items():
            _, asset, kind = key.split("|")
            totals[asset] = totals.get(asset, 0) + v
            need(v > 0 or kind == "source", f"negative balance {key}={v}")
            need(kind != "transit", f"clearing not flat {key}={v}")
        need(all(v == 0 for v in totals.values()), f"conservation {totals}")

        resv: dict[str, int] = {}
        open_buys: dict[tuple[str, str], int] = {}
        for aid, live in self.open_orders.items():
            for oid in live:
                o = self.orders[oid]
                need(o.live and o.account == aid and 0 <= o.filled < o.qty, f"open order {oid}")
                need(o.id in self.books[o.symbol].levels[o.side].get(o.limit, {}), f"{oid} not in book")
                if o.side == "BUY":
                    want = self._reserve_needed(o, o.open_qty, o.limit, self.instruments[o.symbol].tick_micro)
                    k = bucket(aid, CASH, "resv")
                    open_buys[(aid, o.symbol)] = open_buys.get((aid, o.symbol), 0) + o.open_qty
                else:
                    want, k = o.open_qty, bucket(aid, o.symbol, "resv")
                need(o.reserved == want, f"{oid} reserves {o.reserved}, needs {want}")
                resv[k] = resv.get(k, 0) + want
        pend: dict[str, int] = {}
        recv: dict[tuple[str, str], int] = {}
        for tid in self.unsettled:
            ob = self.obligations[tid]
            for k, v in ((bucket(ob.buyer, CASH, "pend"), ob.notional + ob.buy_fee),
                         (bucket(ob.seller, ob.symbol, "pend"), ob.qty)):  # fmt: skip
                pend[k] = pend.get(k, 0) + v
            recv[(ob.buyer, ob.symbol)] = recv.get((ob.buyer, ob.symbol), 0) + ob.qty
        for kind, want_map in (("resv", resv), ("pend", pend)):
            have = {k: v for k, v in self.ledger.balances.items() if k.endswith("|" + kind)}
            need(have == want_map, f"{kind} buckets do not match open orders or obligations")
        need(sum(len(x) for x in self.open_orders.values()) == sum(1 for b in self.books.values() for _ in b.orders()),
             "books hold orders that are not open")  # fmt: skip
        for a in self.accounts.values():
            for sym in self.instruments:
                qty = a.positions.get(sym, [0, 0])[0]
                own = self.shares(a.id, sym, "avail") + self.shares(a.id, sym, "resv") + recv.get((a.id, sym), 0)
                need(qty == own, f"{a.id} {sym} position {qty} but holds {own}")
                need(a.open_buy_qty.get(sym, 0) == open_buys.get((a.id, sym), 0), f"{a.id} {sym} open buys")
            p = self.portfolio(a.id)
            pnl = (a.deposits_gross - a.deposit_fees - a.withdrawals + a.issued_value - a.infra_fees
                   + a.realized + p["unrealized_micro"])  # fmt: skip
            need(p["equity_micro"] == pnl, f"{a.id} equity {p['equity_micro']} but P&L implies {pnl}")
        for sym, b in self.books.items():
            bid, ask = b.best("BUY"), b.best("SELL")
            need(bid is None or ask is None or bid < ask, f"{sym} is crossed {bid}/{ask}")
        fees = sum(a.deposit_fees + a.infra_fees + a.trade_fees for a in self.accounts.values())
        accrued = sum(self.obligations[t].buy_fee + self.obligations[t].sell_fee for t in self.unsettled)
        need(self.ledger.get(FEES) == fees - accrued, "venue fees do not match what accounts were charged")
        return {"ok": True, "accounts": len(self.accounts), "open_orders": sum(map(len, self.open_orders.values())),
                "unsettled": len(self.unsettled), "venue_fees_micro": self.ledger.get(FEES),
                "external_cash_micro": -self.ledger.get(EXTERNAL)}  # fmt: skip

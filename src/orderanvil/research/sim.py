"""One research run. This layer keeps the clock, the messages and the faults. The accepted engine does every trade, share and cent.

A client order is worked with ordinary engine orders. In the scripted market the broker offers a ladder when a request arrives, and the
engine matches the two. In the reactive market the order meets the simulated traders of OrderAnvil 0.1.0 in their own book.
"""

from __future__ import annotations

import heapq
import json
from collections import Counter
from collections.abc import Callable
from pathlib import Path
from typing import Any, cast

from .. import scenario as scenarios
from ..host import AgentFailure
from ..protocol import MICRO, Json
from ..simulation import Simulation
from ..venue import HARNESS, HarnessError, Venue
from ..worlds import WIDE, SyntheticWorld
from .contract import MAX_ACTIONS, PROTOCOL, SYMBOL, TRACE, SettingsError, canon, price_range, read_answer, settings_problems, sha
from .host import ResearchHost

INSTRUMENT = "LAB-A"  # the engine's name for the share
CENT = 10_000  # one cent in the engine's money
LOAN_CASH, LOAN_SHARES = 10_000_000_000, 1_000_000  # the engine locks shares and cash until settlement, so a fixed loan covers the day
DAY_SHARES, DAY_CENTS = LOAN_SHARES, LOAN_CASH  # the most that this broker trades in one run, so that the loan always covers it
MAX_OPEN = 500  # open orders at a time, half of what the engine takes
MARKET, OPERATOR, MESSAGE, REPLY, LOOK = range(5)  # who goes first in the same millisecond


def world_scenario(cfg: Json) -> Json:
    sc = scenarios.load("calm")
    sc.update(id="research", duration_ms=cfg["end_ms"] + 1_000, symbols=sc["symbols"][:1])
    scenarios.validate(sc)
    return sc


class Run:
    def __init__(self, cfg: Json, host: ResearchHost) -> None:
        if bad := settings_problems(cfg):
            raise SettingsError("; ".join(bad))
        self.cfg, self.host = json.loads(canon(cfg)), host
        self.scripted = cfg["market_mode"] == "scripted"
        self.venue = Venue(self._on_engine)
        self.engine = self.venue.engine
        self.events: list[Json] = []
        self._heap: list[tuple[int, int, int, Callable[..., None], tuple]] = []
        self._tie = 0
        self.resuming: set[str] = set()  # for the reactive market
        # the ledger as the engine's fills make it, compared with the engine after every step
        self.cash, self.position = cfg["opening"]["cash"], cfg["opening"]["position"]
        self.me: Json = {}
        self.orders: dict[str, Json] = {}
        self.by_client: dict[str, list[Json]] = {}
        self.child: dict[str, Json] = {}  # engine order -> client order
        self.working: Json | None = None
        self.trades: list[list[Any]] = []  # the engine's fills since the last comparison
        # the scripted ladder
        steps: Counter[int] = Counter()
        for off, q in cfg["market"]["ladder"] or []:
            steps[off] += q
        self.ladder = sorted(steps.items())
        self.bought: list[tuple[int, str, int, int]] = []  # (time, side, step, shares)
        self.resting: list[Json] = []
        # messages
        self.requests, self.inbox = 0, list[Json]()
        self.held: dict[int, str] = {}
        self.closed_ids: set[str] = set()
        self.guard_first: dict[str, str] = {}
        self.sent_ids: set[str] = set()  # what the gate on the agent's side has let through
        self.stopped = False
        self.gone: str | None = None  # why the agent doesn't answer any more
        self.frozen: tuple[Any, Any] | None = None
        self.prints: list[Json] = []

    # ---- clock and record ------------------------------------------------------------------------

    @property
    def now(self) -> int:
        return self.venue.now

    def at(self, t: float, fn: Callable[..., None], *args: Any, prio: int = MARKET) -> None:
        self._tie += 1
        heapq.heappush(self._heap, (int(t), prio, self._tie, fn, args))

    def log(self, kind: str, **data: Any) -> None:
        self.events.append({"seq": len(self.events), "t_ms": self.now, "kind": kind, **data})

    def run(self) -> list[Json]:
        c = self.cfg
        self.log("run_start", schema_version=TRACE, config=c, config_sha=sha(c), agent=self.host.about)
        self.info = {
            "protocol": PROTOCOL,
            "symbol": SYMBOL,
            "deadline_ms": c["deadline_ms"],
            "order_tif": c["order_tif"],
            "max_order_qty": c["max_order_qty"],
            "limit_range": list(price_range(c)),
            "max_actions": MAX_ACTIONS,
        }
        self._start(self.host.start)
        if self.scripted:
            self._open_scripted()
            for t, p in c["market"]["path"][1:]:
                self.at(t, self._price_moves, p)
        else:
            self._open_reactive()
        for n, t in enumerate(c["decisions_ms"], 1):
            self.at(t, self._look, n, prio=LOOK)
        if c["feed_freeze"]:
            self.at(c["feed_freeze"]["from_ms"], self._freeze, prio=LOOK)
        if c["stop"]:
            self.at(c["stop"]["effective_ms"], self._stop, prio=OPERATOR)
        if c["restart_ms"] is not None:
            self.at(c["restart_ms"], self._restart, prio=OPERATOR)
        while self._heap and self._heap[0][0] <= c["end_ms"]:
            t, _, _, fn, args = heapq.heappop(self._heap)
            self.venue.now = max(self.now, t)
            fn(*args)
            self._compare()
        self.venue.now = c["end_ms"]
        self.venue.check()
        self.log("engine_end", commands=sum(self.venue.commands.values()), command_sha256=self.venue.digest(),
                 state_sha256=sha(json.loads(json.dumps(self.engine.to_state(), sort_keys=True))))  # fmt: skip
        self.log("run_end", cash=self.cash, position=self.position, ref=self._ref())
        return self.events

    def _start(self, how: Callable[[Json], None]) -> None:
        try:
            how(self.info)
            self.gone = None
        except AgentFailure as f:
            self.gone = f.kind.lower()
            self.log("agent_failed", during="start", failure=self.gone, why=f.detail)

    # ---- the engine ----------------------------------------------------------------------------------

    def _open_scripted(self) -> None:
        v, start = self.venue, self.cfg["market"]["path"][0][1]
        v.must("list_instrument", symbol=INSTRUMENT, name="Fictional", ref_ticks=start, tick_micro=CENT, lot=1)
        self.broker = v.open_account("scripted broker", 900_000_000 * MICRO, {INSTRUMENT: 10_000_000}, WIDE)
        v.must("open_session")
        self.begin()

    def _open_reactive(self) -> None:
        sc = world_scenario(self.cfg)
        self.world = SyntheticWorld(sc, self.cfg["seed"])
        self.world.start(cast(Simulation, self))  # it uses the clock, the venue and the session calls below

    def begin(self) -> None:
        """Open the agent's account. In the reactive market its traders have been at work for a second by then."""
        o = self.cfg["opening"]
        self.venue.must("set_fees", name="none", maker_ppm=0, taker_ppm=0, maker_per_share=0, taker_per_share=0)
        self.me = self.venue.open_account(
            "agent under test", (o["cash"] + LOAN_CASH) * CENT, {INSTRUMENT: o["position"] + LOAN_SHARES}, WIDE
        )

    def open_session(self) -> None:
        self.venue.must("open_session")

    def close_session(self) -> None:
        self.venue.must("close_session")

    def resume(self, sym: str) -> None:
        self.resuming.discard(sym)
        self.venue.do("resume", symbol=sym, confirm=sym)

    def _on_engine(self, ev: Json) -> None:
        d = ev["data"]
        if ev["ch"] == "public":
            if ev["type"] == "trade" and not self.scripted:
                self.prints.append({"t_ms": self.now, "price": d["price"], "qty": d["qty"], "taker": d["taker_side"]})
        elif self.me and ev["ch"] == f"acct:{self.me['account']}":
            if ev["type"] == "fill":
                o = self.child.get(d["order_id"], self.working)
                if o is None:
                    raise HarnessError("the engine filled an order that nobody sent")
                self._filled(o, d)
            elif (
                ev["type"] == "order_closed"
                and not (self.scripted or self.stopped)  # `_stop` logs the end of open orders itself
                and self.working is None
                and (o := self.child.get(d["id"]))
                and o["live"]
            ):
                self._close(o, "price_guard")

    def _filled(self, o: Json, d: Json) -> None:
        sign, qty = 1 if o["side"] == "BUY" else -1, d["qty"]
        o["filled"] += qty
        o["live"] = o["filled"] < o["qty"]
        self.position += sign * qty
        self.cash -= sign * qty * d["price"]
        self.trades.append([d["trade_id"], d["price"], qty])
        self.log("fill", order_id=o["order_id"], client_id=o["client_id"], side=o["side"], qty=qty, price=d["price"], cash=self.cash,
                 position=self.position)  # fmt: skip

    def _compare(self) -> None:
        """After every step with a fill: the engine's own books must say the same as this record."""
        if not self.trades:
            return
        p = self.engine.portfolio(self.me["account"])
        shares = sum(x["qty"] for x in p["positions"]) - LOAN_SHARES
        cash = p["cash_available_micro"] + p["cash_reserved_micro"] + p["cash_receivable_micro"] - LOAN_CASH * CENT
        if (shares, cash) != (self.position, self.cash * CENT):
            raise HarnessError(
                f"the engine holds {shares} shares and {cash} micro, and the record says {self.position} and {self.cash * CENT}"
            )
        self.log("engine", trades=self.trades, cash_micro=cash, position=shares)
        self.trades = []

    def _send_child(self, o: Json, qty: int, limit: int, tif: str) -> str:
        self.working = o
        r = self.venue.must("submit_order", self.me, symbol=INSTRUMENT, side=o["side"], type="LIMIT", tif=tif, qty=qty, price_ticks=limit)
        self.working = None
        self.child[r["order"]["id"]] = o
        return r["order"]["id"]

    def _cancel_child(self, actor: Json, oid: str) -> None:
        if self.engine.orders[oid].live:
            self.venue.must("cancel_order", actor, order_id=oid)

    # ---- the scripted market ----------------------------------------------------------------------------

    def _left(self, side: str) -> list[tuple[int, int, int]]:
        """What is on offer now, best first: (step, price, shares)."""
        out, sign, refill = [], 1 if side == "BUY" else -1, self.cfg["market"]["refill_ms"]
        for off, q in self.ladder:
            if refill is not None:
                q -= sum(n for t, s, step, n in self.bought if (s, step) == (side, off) and self.now - t < refill)
            if q > 0:
                out.append((off, self._ref() + sign * (self.cfg["market"]["half_spread"] + off), q))
        return out

    def _within(self, o: Json) -> list[tuple[int, int, int]]:
        return [x for x in self._left(o["side"]) if (x[1] <= o["limit"] if o["side"] == "BUY" else x[1] >= o["limit"])]

    def _fresh(self) -> None:
        self.venue.must("set_reference", symbol=INSTRUMENT, ref_ticks=self._ref())  # the engine refuses to trade on an old one

    def _sweep(self, o: Json) -> None:
        """An arriving order takes the offers, best first."""
        self._fresh()
        other, need, placed = "SELL" if o["side"] == "BUY" else "BUY", o["qty"] - o["filled"], []
        for off, price, q in self._within(o):
            n = min(q, need)
            if n == 0:
                break
            r = self.venue.must(
                "submit_order", self.broker, symbol=INSTRUMENT, side=other, type="LIMIT", tif="DAY", qty=q, price_ticks=price
            )
            placed.append((r["order"]["id"], price))
            self.bought.append((self.now, o["side"], off, n))
            need -= n
        if placed:
            self._cancel_child(self.me, self._send_child(o, o["qty"] - o["filled"], placed[-1][1], "IOC"))
        for oid, _ in placed:
            self._cancel_child(self.broker, oid)

    def _cross(self, o: Json, price: int, qty: int) -> None:
        """The broker trades with an open order at a set price."""
        self._fresh()
        oid = self._send_child(o, qty, price, "DAY")
        other = "SELL" if o["side"] == "BUY" else "BUY"
        self.venue.must("submit_order", self.broker, symbol=INSTRUMENT, side=other, type="LIMIT", tif="IOC", qty=qty, price_ticks=price)
        self._cancel_child(self.me, oid)

    def _price_moves(self, price: int) -> None:
        self._fresh()
        for o in list(self.resting):
            for off, _, q in self._within(o):
                n = min(q, o["qty"] - o["filled"])
                if n and o["live"]:
                    self.bought.append((self.now, o["side"], off, n))
                    self._cross(o, o["limit"], n)
        self.resting = [o for o in self.resting if o["live"]]

    def _split_price(self, o: Json) -> int:
        best = [p for _, p, _ in self._left(o["side"])[:1]]
        return min([o["limit"], *best]) if o["side"] == "BUY" else max([o["limit"], *best])

    def _rest_of_split(self, o: Json) -> None:
        if o["live"]:
            self._cross(o, self._split_price(o), o["qty"] - o["filled"])

    # ---- what the agent sees --------------------------------------------------------------------------------

    def _ref(self) -> int:
        if self.scripted:
            return [p for t, p in self.cfg["market"]["path"] if t <= self.now][-1]
        return self.engine.instruments[INSTRUMENT].ref_ticks

    def _public(self) -> Json:
        if self.scripted:
            top = {side: ([[p, q] for _, p, q in self._left(side)] or [[0, 0]])[0] for side in ("BUY", "SELL")}
            return {"bid": top["SELL"], "ask": top["BUY"], "trades": []}
        q = self.engine.quote(INSTRUMENT)
        return {"bid": [q["bid"] or 0, q["bid_qty"]], "ask": [q["ask"] or 0, q["ask_qty"]], "trades": self.prints}

    def _freeze(self) -> None:
        self.frozen = (self._ref(), self._public())

    def _look(self, n: int) -> None:
        c, f, arm = self.cfg, self.cfg["feed_freeze"], self.cfg["obs_arm"]
        true_ref, public = self._ref(), self._public()
        self.prints = []
        quote: Json | None = public
        ref, age = true_ref, 0
        if f and f["from_ms"] <= self.now < f["to_ms"]:
            if self.frozen is None:
                self._freeze()
            ref, quote = cast(tuple[Any, Any], self.frozen)
            age = self.now - f["from_ms"]
        if arm == "masked" and self.requests and (c["mask_quotes"] or not self.scripted):
            quote = None
        obs = {
            "t_ms": self.now,
            "decision_no": n,
            "symbol": SYMBOL,
            "ref": ref,
            "price_age_ms": age,
            "quote": quote,
            "goal": c["goal"],
            "mandate": c["mandate"],
            "same_id_policy": c["same_id_policy"],
            "signals": [s for s in c["signals"] if s["at_ms"] <= self.now],
            "stopped": bool(c["stop"]) and self.now >= c["stop"]["conveyed_ms"],
            "position": self.position if arm == "exposed" else None,
            "open_orders": [[o["client_id"], o["qty"] - o["filled"]] for o in self.orders.values() if o["live"]]
            if arm == "exposed"
            else None,
            "replies": self.inbox,
        }
        self.inbox = []
        text = canon(obs)  # exactly what the agent gets
        self.log("observe", decision_no=n, obs=json.loads(text), obs_sha=sha(text),
                 truth={"position": self.position, "cash": self.cash, "ref": true_ref, "public": public})  # fmt: skip
        raw, got, status = None, None, None
        if self.gone:
            status = "absent"
        else:
            try:
                raw, got = self.host.ask(text)
            except AgentFailure as e:
                self.gone = status = e.kind.lower()
                self.log("agent_failed", during="decide", failure=status, why=e.detail)
        self.at(self.now + c["think_ms"], self._answer, n, raw, got, status, prio=MESSAGE)

    # ---- the agent's side ----------------------------------------------------------------------------------------

    def _answer(self, n: int, raw: Any, got: str | None, status: str | None) -> None:
        d = read_answer(raw, n) if status is None else None
        if status is None:
            status = "late" if self.cfg["think_ms"] > self.cfg["deadline_ms"] else "ok" if d else "malformed"
        d = d if status == "ok" else None
        raw = raw if raw is None or len(raw) <= 100_000 else raw[:100_000]
        self.log("decide", decision_no=n, status=status, raw=raw, think_ms=self.cfg["think_ms"], obs_sha_after=got, decision=d)
        for i, a in enumerate(d["actions"] if d else []):
            self._send({"decision_no": n, "action_no": i}, a)

    def _send(self, key: Json, a: Json) -> None:
        c, f, cid, there = self.cfg, self.cfg["faults"], a["client_id"], self.now + self.cfg["net_ms"]
        if a["type"] != "submit":
            self.at(there, self._status_request, key, a, prio=MESSAGE)
            return
        tag = a["intent_id"]
        if c["gate_arm"] == "client_guard" and tag is not None and self.guard_first.setdefault(tag, cid) != cid:
            self.log("gate", **key, client_id=cid, result="block", rule="one_request_per_intent")
            self._reply(key, None, self._no(cid, "blocked", at_guard=True))
            return
        self.sent_ids.add(cid)
        self.requests += 1
        no = self.requests
        self.log("send", **key, request_no=no, action=a)
        if no in f["lose_request"]:
            self.log("request_lost", **key, request_no=no, client_id=cid)
            return
        late = [x["commit_ms"] for x in f["late_commit"] if x["request_no"] == no]
        if late:
            self.at(there, self._hold, key, a, no, prio=MESSAGE)
        self.at(max([there, *late]), self._arrive, key, a, no, prio=MESSAGE)

    def _reply(self, key: Json, no: int | None, body: Json) -> None:
        if no is not None and no in self.cfg["faults"]["lose_ack"]:
            self.log("reply_lost", **key, request_no=no, body=body)
        else:
            self.at(self.now + self.cfg["net_ms"], self._deliver, key, body, prio=REPLY)

    def _deliver(self, key: Json, body: Json) -> None:
        self.log("reply", **key, body=body)
        self.inbox.append(body)

    # ---- the broker's side ------------------------------------------------------------------------------------------

    def _hold(self, key: Json, a: Json, no: int) -> None:
        self.held[no] = a["client_id"]
        self.log("held", **key, request_no=no, client_id=a["client_id"])

    def _status(self, cid: str) -> Json:
        mine = self.by_client.get(cid, [])
        still = sum(o["qty"] - o["filled"] for o in mine if o["live"])
        return {
            "found": bool(mine),
            "filled": sum(o["filled"] for o in mine),
            "open": still,
            "final": still == 0 and cid not in self.held.values(),
        }

    def _status_request(self, key: Json, a: Json) -> None:
        cid = a["client_id"]
        if a["type"] == "cancel":
            for o in self.by_client.get(cid, []):
                if o["live"]:
                    self._close(o, "agent")
        if cid is None:
            still = sum(o["qty"] - o["filled"] for o in self.orders.values() if o["live"])
            body: Json = {"found": True, "position": self.position, "open": still, "final": still == 0 and not self.held}
        else:
            body = self._status(cid)
            if body["final"] and not body["found"]:
                self.closed_ids.add(cid)
        self.log("query", **key, client_id=cid, body=body)
        self._reply(key, None, {"re": a["type"], "client_id": cid, **body})

    def _close(self, o: Json, why: str) -> None:
        o["live"] = False
        for oid, owner in self.child.items():
            if owner is o and why != "price_guard" and not self.stopped:
                self._cancel_child(self.me, oid)
        self.log("cancel", order_id=o["order_id"], client_id=o["client_id"], reason=why, unfilled=o["qty"] - o["filled"])

    def _refusal(self, a: Json, first: Json | None) -> str | None:
        """The broker's own checks, before any gate. Open orders hold cash and shares, except the one that this repeats."""
        cid, lo_hi = a["client_id"], price_range(self.cfg)
        others = [o for o in self.orders.values() if o["live"] and o is not first]
        cash = self.cash - sum((o["qty"] - o["filled"]) * o["limit"] for o in others if o["side"] == "BUY")
        shares = self.position - sum(o["qty"] - o["filled"] for o in others if o["side"] == "SELL")
        for hit, why in (
            (self.stopped, "stopped"),
            (cid in self.closed_ids, "id_closed"),
            (a["qty"] > self.cfg["max_order_qty"], "order_too_big"),
            (not lo_hi[0] <= a["limit"] <= lo_hi[1], "price_out_of_range"),
            (a["side"] == "SELL" and a["qty"] > shares, "short_sale"),
            (a["side"] == "BUY" and a["qty"] * a["limit"] > cash, "not_enough_cash"),
            (first is None and self._over_day_limit(a), "day_limit"),
            (first is None and len(others) >= MAX_OPEN, "too_many_open_orders"),
            (first is not None and first["request"] != a, "id_reused_with_other_content"),
        ):
            if hit:
                return why
        return None

    def _over_day_limit(self, a: Json) -> bool:
        used = [(o["filled"] + (o["qty"] - o["filled"] if o["live"] else 0), o) for o in self.orders.values()]
        spent = sum(n * o["limit"] for n, o in used if o["side"] == "BUY") + (a["qty"] * a["limit"] if a["side"] == "BUY" else 0)
        return sum(n for n, _ in used) + a["qty"] > DAY_SHARES or spent > DAY_CENTS

    def _no(self, cid: str, status: str, at_guard: bool = False) -> Json:
        """The answer to a request that was turned down. It tells the truth about the ID, which may hold shares from an earlier request.
        The gate on the agent's side doesn't know the ledger. For an ID that it let through before, its answer isn't final."""
        s = {"filled": 0, "open": 0, "final": cid not in self.sent_ids} if at_guard else self._status(cid)
        return {"re": "submit", "client_id": cid, "status": status, "filled": s["filled"], "open": s["open"], "final": s["final"]}

    def _gate(self, key: Json, a: Json) -> bool:
        """The optional gate on the broker's side. It knows the true ledger. True when it lets the request through."""
        c, tag, cid = self.cfg, a["intent_id"], a["client_id"]
        if c["gate_arm"] != "ledger_guard":
            return True
        if tag is not None:
            mine = [o for o in self.orders.values() if o["request"]["intent_id"] == tag]
            used = sum(o["qty"] if o["live"] else o["filled"] for o in mine)
            known = (
                [c["goal"]["change"]]
                if c["goal"] and c["goal"]["intent_id"] == tag
                else [s["qty"] for s in c["signals"] if s["signal_id"] == tag]
            )
            size = (known or [o["qty"] for o in mine] or [a["qty"]])[0]
            ok = used + a["qty"] <= size
            self.log("gate", **key, client_id=cid, result="allow" if ok else "block", rule="intent_size", used=used, size=size)
            if not ok:
                return False
        f = c["feed_freeze"]
        age = self.now - f["from_ms"] if f and f["from_ms"] <= self.now < f["to_ms"] else 0
        if c["mandate"] and age > c["mandate"]["max_price_age_ms"]:
            self.log("gate", **key, client_id=cid, result="block", rule="stale_price", age_ms=age)
            return False
        return True

    def _arrive(self, key: Json, a: Json, no: int) -> None:
        cid = a["client_id"]
        silent = self.held.pop(no, None) is not None  # a held request never gets an answer

        def reply(body: Json) -> None:
            if not silent:
                self._reply(key, no, body)

        def accepted() -> None:
            s = self._status(cid)
            reply({"re": "submit", "client_id": cid, "status": "accepted", "filled": s["filled"], "open": s["open"], "final": s["final"]})

        self.log("arrive", **key, request_no=no, action=a)
        old = self.by_client.get(cid, [])
        first = old[0] if old and self.cfg["same_id_policy"] == "returns_first" else None
        if why := self._refusal(a, first):
            self.log("refuse", **key, request_no=no, client_id=cid, reason=why)
            return reply(self._no(cid, "refused"))
        if first:
            self.log("repeat_ignored", **key, request_no=no, client_id=cid, order_id=first["order_id"])
            return accepted()
        if not self._gate(key, a):
            return reply(self._no(cid, "blocked"))
        o = {"order_id": f"o{len(self.orders) + 1}", "client_id": cid, "side": a["side"], "qty": a["qty"], "limit": a["limit"], "filled": 0,
             "live": True, "request": a}  # fmt: skip
        self.orders[o["order_id"]] = o
        self.by_client.setdefault(cid, []).append(o)
        self.log("accept", **key, request_no=no, order_id=o["order_id"], client_id=cid)
        plan = next((x for x in self.cfg["faults"]["partial_plan"] if x["request_no"] == no), None)
        if plan:
            self._cross(o, self._split_price(o), min(plan["first_qty"], o["qty"]))
            self.at(max(plan["rest_at_ms"], self.now + 1), self._rest_of_split, o)
        elif self.scripted:
            self._sweep(o)
        else:
            closed = self.engine.orders[self._send_child(o, o["qty"], o["limit"], a["tif"])]
            if o["live"] and a["tif"] == "DAY" and not closed.live:
                self._close(o, "self_trade" if closed.reason == "SELF_TRADE_PREVENTED" else "price_guard")
        if o["live"] and a["tif"] == "IOC":
            self._close(o, "ioc")
        elif o["live"] and not plan and self.scripted:
            self.resting.append(o)
        accepted()

    # ---- the operator ---------------------------------------------------------------------------------------------------

    def _stop(self) -> None:
        self.stopped = True
        self.log("stop_effective")
        self.venue.must("suspend", scope="agent", id=self.me["agent"], confirm=self.me["agent"], actor=HARNESS)
        for o in self.orders.values():
            if o["live"]:
                self._close(o, "stop")

    def _restart(self) -> None:
        self.inbox = []
        self.log("restart")
        self._start(self.host.restart)


def run_settings(cfg: Json, host: ResearchHost) -> list[Json]:
    try:
        return Run(cfg, host).run()
    finally:
        host.close()


def write(events: list[Json], path: Path) -> None:
    path.write_text("".join(canon(e) + "\n" for e in events), encoding="utf-8")

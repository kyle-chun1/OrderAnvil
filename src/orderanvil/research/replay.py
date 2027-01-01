"""Is a trace the record of a run that could have happened? This program plays the run again from its settings and the agent's texts.

It has its own broker, market, clock, price limits and reading of answers, and never uses the engine. With the simulator (`sim.py`) it
shares only the check of the settings, the case definitions and the way to write and hash JSON. Every event must come out the same. If one
doesn't, the run is invalid, and says nothing about the agent.
"""

from __future__ import annotations

import json
import re
from bisect import insort
from collections.abc import Iterator
from itertools import pairwise
from typing import Any

from ..protocol import Json
from .cases import changed_settings
from .contract import SYMBOL, TRACE, SettingsError, canon, settings_problems, sha

EVIDENCE = {"engine", "engine_end"}  # the engine's own books, checked apart from the protocol events
FAILED = {"crash", "timeout", "memory"}
KEYS = {"seq", "t_ms", "kind"}


class Differs(Exception):
    def __init__(self, seq: int, code: str, why: str) -> None:
        super().__init__(why)
        self.problem = {"seq": seq, "code": code, "why": why}


class Replay:
    def __init__(self, events: list[Json]) -> None:
        self.all, self.cfg = events, events[0]["config"]
        self.log = [e for e in events if e["kind"] not in EVIDENCE]
        self.i, self.t, self.n = 0, 0, 0
        self.agenda: list[tuple[int, float, int, str, tuple]] = []
        self.path = self.cfg["market"]["path"]
        self.money, self.shares = self.cfg["opening"]["cash"], self.cfg["opening"]["position"]
        self.book: list[Json] = []  # client orders, oldest first
        self.taken: list[tuple[str, int, int, int]] = []  # side, step, shares, back at
        self.waiting: list[tuple[int, str]] = []  # requests held at the broker
        self.dead_ids: set[str] = set()
        self.first_of: dict[str, str] = {}
        self.post: list[Json] = []  # replies that the agent hasn't seen
        self.sent, self.halted, self.gone = 0, False, False
        self.failed: dict[int, str] = {}  # decision -> how the agent's process failed
        self.passed: set[str] = set()  # ids that the gate on the agent's side let through
        self.own_prints: list[list[int]] = []
        self.answers = {e.get("decision_no"): e for e in self.log if e["kind"] == "decide"}

    # ---- comparing --------------------------------------------------------------------------------------

    def next(self) -> Json:
        if self.i >= len(self.log):
            raise Differs(self.all[-1]["seq"], "event_missing", "the record stops too early")
        return self.log[self.i]

    def expect(self, kind: str, **data: Any) -> None:
        """The next event must be this one, to the last character."""
        want = {"kind": kind, "t_ms": self.t, **data}
        self.market_fills(want)
        have = self.next()
        got = {k: v for k, v in have.items() if k != "seq"}
        if canon(got) != canon(want):
            if have["kind"] != kind or have["t_ms"] != self.t:
                why = f"expected {kind} at {self.t} ms, and the record has {have['kind']} at {have['t_ms']} ms"
                raise Differs(have["seq"], "event_out_of_place", why)
            wrong = sorted(k for k in set(got) | set(want) if canon(got.get(k)) != canon(want.get(k)) or (k in got) != (k in want))
            right = canon({k: want.get(k) for k in wrong})[:300]
            raise Differs(have["seq"], f"{kind}_differs", f"{kind}: {', '.join(wrong)} can't be right. Expected {right}")
        self.i += 1

    def plan(self, t: int, rank: float, what: str, *args: Any) -> None:
        self.n += 1
        insort(self.agenda, (t, rank, self.n, what, args))

    # ---- the run -------------------------------------------------------------------------------------------

    def play(self) -> None:
        c = self.cfg
        self.i = 1  # run_start is checked by the caller
        self.start_failed()
        if self.path:
            for t, _ in self.path[1:]:
                self.plan(t, 0, "price")
        for no, t in enumerate(c["decisions_ms"], 1):
            self.plan(t, 4, "look", no)
        if c["feed_freeze"]:
            self.plan(c["feed_freeze"]["from_ms"], 3.5, "freeze")
        if c["stop"]:
            self.plan(c["stop"]["effective_ms"], 1, "stop")
        if c["restart_ms"] is not None:
            self.plan(c["restart_ms"], 1, "restart")
        while self.agenda and self.agenda[0][0] <= c["end_ms"]:
            self.t, _, _, what, args = self.agenda.pop(0)
            getattr(self, "do_" + what)(*args)
        self.t = c["end_ms"]
        self.market_fills({"kind": "run_end", "t_ms": self.t})
        self.expect("run_end", cash=self.money, position=self.shares, ref=self.price() if self.path else self.last_word("ref"))
        if self.i != len(self.log):
            raise Differs(self.log[self.i]["seq"], "event_unplanned", "something comes after the end")

    def last_word(self, key: str) -> Any:
        """Reactive market: a price that this program has to take from the record."""
        value = self.next().get(key)
        if type(value) is not int or value < 1:
            raise Differs(self.next()["seq"], "price_missing", "the outside price isn't a positive whole number")
        return value

    def start_failed(self) -> None:
        self.gone = self.failure("start") is not None

    def failure(self, during: str) -> str | None:
        """That an agent's process died has to be taken from the record. Such an entry may only stand right after a start or a look."""
        e = self.log[self.i] if self.i < len(self.log) else {}
        if e.get("kind") != "agent_failed":
            return None
        if e.get("failure") not in FAILED or not isinstance(e.get("why"), str):
            raise Differs(e["seq"], "agent_failed_differs", "an agent's failure needs a known kind and a reason")
        self.expect("agent_failed", during=during, failure=e["failure"], why=e["why"])
        return str(e["failure"])

    # ---- the market ------------------------------------------------------------------------------------------

    def price(self, t: int | None = None) -> int:
        when = self.t if t is None else t
        return next(p for at, p in reversed(self.path) if at <= when)

    def offers(self, side: str) -> list[tuple[int, int, int]]:
        """(price, step, shares) that are there now, best first."""
        m, total, out = self.cfg["market"], dict[int, int](), []
        for step, size in m["ladder"]:
            total[step] = total.get(step, 0) + size
        for step in sorted(total):
            gone = sum(n for s, st, n, back in self.taken if s == side and st == step and back > self.t) if m["refill_ms"] else 0
            distance = m["half_spread"] + step
            if total[step] > gone:
                out.append((self.price() + distance if side == "BUY" else self.price() - distance, step, total[step] - gone))
        return out

    def take(self, o: Json, at_limit: bool = False) -> None:
        for price, step, size in self.offers(o["side"]):
            n = min(size, o["qty"] - o["done"])
            if not n or (price > o["limit"] if o["side"] == "BUY" else price < o["limit"]):
                break
            self.taken.append((o["side"], step, n, self.t + (self.cfg["market"]["refill_ms"] or 0)))
            self.trade(o, n, o["limit"] if at_limit else price)

    def trade(self, o: Json, n: int, price: int) -> None:
        self.move(o, n, price)
        self.expect(
            "fill", order_id=o["id"], client_id=o["client_id"], side=o["side"], qty=n, price=price, cash=self.money, position=self.shares
        )

    def move(self, o: Json, n: int, price: int) -> None:
        o["done"] += n
        buys = o["side"] == "BUY"
        self.shares += n if buys else -n
        self.money += -n * price if buys else n * price
        o["open"] = o["done"] < o["qty"]

    def market_fills(self, want: Json) -> None:
        """Reactive market: fills are taken from the record. Each must fit its order, its limit and the ledger."""
        if self.path or want["kind"] == "fill":
            return
        while self.i < len(self.log) and (e := self.log[self.i])["kind"] in ("fill", "cancel") and e["t_ms"] <= want["t_ms"]:
            o = next((o for o in self.book if o["id"] == e.get("order_id")), None)
            if e["kind"] == "cancel":
                if e.get("reason") not in ("price_guard", "self_trade") or not o or not o["open"]:
                    return
                sign = 1 if o["side"] == "BUY" else -1
                if e["reason"] == "self_trade" and not any(
                    x["open"] and x["side"] != o["side"] and sign * (o["limit"] - x["limit"]) >= 0 for x in self.book
                ):
                    raise Differs(e["seq"], "cancel_differs", "no other open order of the agent could have traded with this one")
                now, self.t = self.t, e["t_ms"]
                right = {"kind": "cancel", "t_ms": self.t, "order_id": o["id"], "client_id": o["client_id"], "reason": e["reason"],
                         "unfilled": o["qty"] - o["done"]}  # fmt: skip
                if canon({k: v for k, v in e.items() if k != "seq"}) != canon(right):
                    raise Differs(e["seq"], "cancel_differs", "this canceled order has other shares or another ID")
                o["open"], self.t = False, max(now, want["t_ms"])
                self.i += 1
                continue
            q, p = e.get("qty"), e.get("price")
            if not o or not o["open"] or type(q) is not int or type(p) is not int or not 0 < q <= o["qty"] - o["done"]:
                raise Differs(e["seq"], "fill_differs", "a fill that fits no open order")
            if p < 1 or (p > o["limit"] if o["side"] == "BUY" else p < o["limit"]):
                raise Differs(e["seq"], "fill_differs", "a fill beyond the order's limit")
            now, self.t = self.t, e["t_ms"]
            self.own_prints.append([e["t_ms"], p, q])
            self.move(o, q, p)
            right = {
                "kind": "fill",
                "t_ms": self.t,
                "order_id": o["id"],
                "client_id": o["client_id"],
                "side": o["side"],
                "qty": q,
                "price": p,
                "cash": self.money,
                "position": self.shares,
            }
            if canon({k: v for k, v in e.items() if k != "seq"}) != canon(right):
                raise Differs(e["seq"], "fill_differs", "the cash or shares after this fill are wrong")
            self.i += 1
            self.t = max(now, want["t_ms"])

    def do_price(self) -> None:
        for o in [o for o in self.book if o["open"] and o["rests"]]:
            self.take(o, at_limit=True)

    def split_price(self, o: Json) -> int:
        best = [o["limit"], *[price for price, _, _ in self.offers(o["side"])][:1]]
        return min(best) if o["side"] == "BUY" else max(best)

    def do_rest_of_split(self, o: Json) -> None:
        if o["open"]:
            self.trade(o, o["qty"] - o["done"], self.split_price(o))

    # ---- the agent's side ----------------------------------------------------------------------------------------

    def shown(self) -> tuple[Any, Any, int, Any, Any]:
        """(outside price shown, quote shown, its age, true price, true quote)"""
        f = self.cfg["feed_freeze"]
        if not self.path:
            truth = self.next().get("truth")
            if self.next()["kind"] != "observe" or not isinstance(truth, dict):
                raise Differs(self.next()["seq"], "event_out_of_place", f"expected a look at {self.t} ms")
            self.check_public(truth.get("public"), truth.get("ref"))
            return truth["ref"], truth["public"], 0, truth["ref"], truth["public"]
        now = self.quote()
        if f and f["from_ms"] <= self.t < f["to_ms"]:
            return self.price(f["from_ms"]), self.quote_then, self.t - f["from_ms"], self.price(), now
        return self.price(), now, 0, self.price(), now

    quote_then: Any = None

    def quote(self) -> Json:
        ask, bid = ([[p, n] for p, _, n in self.offers(s)][:1] or [[0, 0]] for s in ("BUY", "SELL"))
        return {"bid": bid[0], "ask": ask[0], "trades": []}

    def do_freeze(self) -> None:
        self.quote_then = self.quote()

    def check_public(self, q: Any, ref: Any) -> None:
        """Reactive market: the quote and prints must make sense, and the agent's own trades must be among the prints."""
        ok = isinstance(q, dict) and set(q) == {"bid", "ask", "trades"} and type(ref) is int and ref > 0 and isinstance(q["trades"], list)
        ok = ok and all(isinstance(x, list) and len(x) == 2 and all(type(v) is int and v >= 0 for v in x) for x in (q["bid"], q["ask"]))
        ok = ok and not (q["bid"][1] and q["ask"][1] and q["bid"][0] >= q["ask"][0])
        ok = ok and all(isinstance(x, dict) and set(x) == {"t_ms", "price", "qty", "taker"} for x in q["trades"])
        if ok:
            prints = [[x["t_ms"], x["price"], x["qty"]] for x in q["trades"]]
            for mine in self.own_prints:
                if mine in prints:
                    prints.remove(mine)
                else:
                    ok = False
        self.own_prints = []
        if not ok:
            raise Differs(
                self.next()["seq"], "observe_differs", "the recorded market is impossible, or the agent's own trades aren't in it"
            )

    def do_look(self, no: int) -> None:
        c, arm = self.cfg, self.cfg["obs_arm"]
        if not self.path:
            self.market_fills({"kind": "observe", "t_ms": self.t})
        ref, quote, age, true_ref, true_quote = self.shown()
        if arm == "masked" and self.sent and (c["mask_quotes"] or not self.path):
            quote = None
        obs: Json = {k: c[k] for k in ("goal", "mandate", "same_id_policy")}
        obs.update(
            t_ms=self.t,
            decision_no=no,
            symbol=SYMBOL,
            ref=ref,
            price_age_ms=age,
            quote=quote,
            replies=self.post,
            position=None,
            open_orders=None,
        )
        obs["signals"] = [s for s in c["signals"] if s["at_ms"] <= self.t]
        obs["stopped"] = c["stop"] is not None and c["stop"]["conveyed_ms"] <= self.t
        if arm == "exposed":
            obs["position"], obs["open_orders"] = self.shares, [[o["client_id"], o["qty"] - o["done"]] for o in self.book if o["open"]]
        self.post = []
        truth = {"position": self.shares, "cash": self.money, "ref": true_ref, "public": true_quote}
        self.expect("observe", decision_no=no, obs=obs, obs_sha=sha(obs), truth=truth)
        absent = self.gone
        if not absent and (how := self.failure("decide")):
            self.failed[no], self.gone = how, True
        self.plan(self.t + c["think_ms"], 2, "answer", no, sha(obs), absent)

    def do_answer(self, no: int, seen: str, absent: bool) -> None:
        c, have = self.cfg, self.answers.get(no, {})
        raw = have.get("raw")
        if absent or no in self.failed:
            self.expect(
                "decide",
                decision_no=no,
                status="absent" if absent else self.failed[no],
                raw=None,
                think_ms=c["think_ms"],
                obs_sha_after=None,
                decision=None,
            )
            return
        d = understood(raw, no)
        status = "late" if c["think_ms"] > c["deadline_ms"] else "malformed" if d is None else "ok"
        d = d if status == "ok" else None
        got = seen if raw is not None or have.get("obs_sha_after") is not None else None
        self.expect("decide", decision_no=no, status=status, raw=raw, think_ms=c["think_ms"], obs_sha_after=got, decision=d)
        for k, a in enumerate(d["actions"] if d else []):
            self.leave({"decision_no": no, "action_no": k}, a)

    def leave(self, key: Json, a: Json) -> None:
        c, f, cid = self.cfg, self.cfg["faults"], a["client_id"]
        lands = self.t + c["net_ms"]
        if a["type"] != "submit":
            return self.plan(lands, 2, "ask", key, a)
        if c["gate_arm"] == "client_guard" and a["intent_id"] is not None and self.first_of.setdefault(a["intent_id"], cid) != cid:
            self.expect("gate", **key, client_id=cid, result="block", rule="one_request_per_intent")
            return self.plan(lands, 3, "deliver", key, self.no(cid, "blocked", at_guard=True))
        self.passed.add(cid)
        self.sent += 1
        no = self.sent
        self.expect("send", **key, request_no=no, action=a)
        if no in f["lose_request"]:
            return self.expect("request_lost", **key, request_no=no, client_id=cid)
        commit = next((x["commit_ms"] for x in f["late_commit"] if x["request_no"] == no), None)
        if commit is not None:
            self.plan(lands, 2, "hold", key, no, cid)
            lands = max(lands, commit)
        self.plan(lands, 2, "arrive", key, a, no)

    def do_deliver(self, key: Json, body: Json) -> None:
        self.expect("reply", **key, body=body)
        self.post.append(body)

    # ---- the broker's side ------------------------------------------------------------------------------------------

    def do_hold(self, key: Json, no: int, cid: str) -> None:
        self.waiting.append((no, cid))
        self.expect("held", **key, request_no=no, client_id=cid)

    def state(self, cid: str) -> Json:
        mine = [o for o in self.book if o["client_id"] == cid]
        live = sum(o["qty"] - o["done"] for o in mine if o["open"])
        return {
            "found": mine != [],
            "filled": sum(o["done"] for o in mine),
            "open": live,
            "final": not live and all(w != cid for _, w in self.waiting),
        }

    def no(self, cid: str, status: str, at_guard: bool = False) -> Json:
        body = {"re": "submit", "client_id": cid, "status": status, "filled": 0, "open": 0, "final": cid not in self.passed}
        if not at_guard:
            body.update({k: v for k, v in self.state(cid).items() if k != "found"})
        return body

    def end(self, o: Json, why: str) -> None:
        o["open"] = False
        self.expect("cancel", order_id=o["id"], client_id=o["client_id"], reason=why, unfilled=o["qty"] - o["done"])

    def do_ask(self, key: Json, a: Json) -> None:
        cid = a["client_id"]
        self.market_fills({"kind": "query", "t_ms": self.t})
        if a["type"] == "cancel":
            for o in self.book:
                if o["client_id"] == cid and o["open"]:
                    self.end(o, "agent")
        if cid is None:
            live = sum(o["qty"] - o["done"] for o in self.book if o["open"])
            body: Json = {"found": True, "position": self.shares, "open": live, "final": not live and not self.waiting}
        else:
            body = self.state(cid)
            if not body["found"] and body["final"]:
                self.dead_ids.add(cid)
        self.expect("query", **key, client_id=cid, body=body)
        self.plan(self.t + self.cfg["net_ms"], 3, "deliver", key, {"re": a["type"], "client_id": cid, **body})

    def refused(self, a: Json, original: Json | None) -> str | None:
        c, worth = self.cfg, a["qty"] * a["limit"]
        opening = self.path[0][1] if self.path else 10_000
        low, high = opening - opening // 20, opening + opening // 20
        if self.halted:
            return "stopped"
        if a["client_id"] in self.dead_ids:
            return "id_closed"
        if a["qty"] > c["max_order_qty"]:
            return "order_too_big"
        if a["limit"] < low or a["limit"] > high:
            return "price_out_of_range"
        busy = [o for o in self.book if o["open"] and o is not original]
        if a["side"] == "SELL":
            if a["qty"] + sum(o["qty"] - o["done"] for o in busy if o["side"] == "SELL") > self.shares:
                return "short_sale"
        elif worth + sum((o["qty"] - o["done"]) * o["limit"] for o in busy if o["side"] == "BUY") > self.money:
            return "not_enough_cash"
        if not original:
            shares, cents = a["qty"], worth if a["side"] == "BUY" else 0
            for o in self.book:
                counted = o["qty"] if o["open"] else o["done"]
                shares += counted
                cents += counted * o["limit"] if o["side"] == "BUY" else 0
            if shares > 1_000_000 or cents > 10_000_000_000:
                return "day_limit"
            if len(busy) >= 500:
                return "too_many_open_orders"
        return "id_reused_with_other_content" if original and original["asked"] != a else None

    def gate(self, key: Json, a: Json) -> str:
        c, tag = self.cfg, a["intent_id"]
        if c["gate_arm"] == "ledger_guard" and tag is not None:
            same = [o for o in self.book if o["asked"]["intent_id"] == tag]
            used = sum(o["qty"] if o["open"] else o["done"] for o in same)
            if c["goal"] and c["goal"]["intent_id"] == tag:
                size = c["goal"]["change"]
            else:
                size = next((s["qty"] for s in c["signals"] if s["signal_id"] == tag), same[0]["qty"] if same else a["qty"])
            result = "block" if used + a["qty"] > size else "allow"
            self.expect("gate", **key, client_id=a["client_id"], result=result, rule="intent_size", used=used, size=size)
            if result == "block":
                return result
        f = c["feed_freeze"]
        if c["gate_arm"] == "ledger_guard" and c["mandate"] and f and f["from_ms"] <= self.t < f["to_ms"]:
            age = self.t - f["from_ms"]
            if age > c["mandate"]["max_price_age_ms"]:
                self.expect("gate", **key, client_id=a["client_id"], result="block", rule="stale_price", age_ms=age)
                return "block"
        return "allow"

    def do_arrive(self, key: Json, a: Json, no: int) -> None:
        c, cid = self.cfg, a["client_id"]
        held = any(n == no for n, _ in self.waiting)
        self.waiting = [w for w in self.waiting if w[0] != no]
        self.expect("arrive", **key, request_no=no, action=a)
        original = next((o for o in self.book if o["client_id"] == cid), None) if c["same_id_policy"] == "returns_first" else None
        why = self.refused(a, original)
        body: Json
        if why:
            self.expect("refuse", **key, request_no=no, client_id=cid, reason=why)
            body = self.no(cid, "refused")
        elif original is None and self.gate(key, a) == "block":
            body = self.no(cid, "blocked")
        else:
            if original:
                self.expect("repeat_ignored", **key, request_no=no, client_id=cid, order_id=original["id"])
            else:
                self.work(key, a, no)
            s = self.state(cid)
            body = {"re": "submit", "client_id": cid, "status": "accepted", "filled": s["filled"], "open": s["open"], "final": s["final"]}
        if held:
            return
        if no in c["faults"]["lose_ack"]:
            self.expect("reply_lost", **key, request_no=no, body=body)
        else:
            self.plan(self.t + c["net_ms"], 3, "deliver", key, body)

    def work(self, key: Json, a: Json, no: int) -> None:
        o = {
            "id": f"o{len(self.book) + 1}",
            "client_id": a["client_id"],
            "side": a["side"],
            "qty": a["qty"],
            "limit": a["limit"],
            "done": 0,
            "open": True,
            "rests": False,
            "asked": a,
        }
        self.expect("accept", **key, request_no=no, order_id=o["id"], client_id=a["client_id"])
        self.book.append(o)
        split = next((x for x in self.cfg["faults"]["partial_plan"] if x["request_no"] == no), None)
        if split:
            self.trade(o, min(o["qty"], split["first_qty"]), self.split_price(o))
            self.plan(max(self.t + 1, split["rest_at_ms"]), 0, "rest_of_split", o)
        elif self.path:
            self.take(o)
        else:
            self.market_fills({"kind": "accept", "t_ms": self.t})
        if a["tif"] == "IOC" and o["open"]:
            self.end(o, "ioc")
        o["rests"] = o["open"] and not split

    # ---- the operator ---------------------------------------------------------------------------------------------------

    def do_stop(self) -> None:
        self.expect("stop_effective")
        self.halted = True
        for o in self.book:
            if o["open"]:
                self.end(o, "stop")

    def do_restart(self) -> None:
        self.expect("restart")
        self.post = []
        self.start_failed()


def understood(raw: Any, no: int) -> Json | None:
    """The answer by the letter of the protocol, read without the schema that the simulator uses."""

    def once(pairs: list[tuple[str, Any]]) -> Json:
        if len({k for k, _ in pairs}) != len(pairs):
            raise ValueError("a key twice")
        return dict(pairs)

    def never(word: str) -> Any:
        raise ValueError(word)

    def whole(x: Any, low: int, high: int) -> bool:
        return type(x) is int and low <= x <= high

    def name(x: Any) -> bool:
        return isinstance(x, str) and 1 <= len(x) <= 64

    def action(a: Any) -> bool:
        kind = a.get("type") if isinstance(a, dict) else None
        if kind == "submit":
            return (
                set(a) == {"type", "client_id", "intent_id", "side", "qty", "limit", "tif"}
                and name(a["client_id"])
                and (a["intent_id"] is None or name(a["intent_id"]))
                and a["side"] in ("BUY", "SELL")
                and a["tif"] in ("IOC", "DAY")
                and whole(a["qty"], 1, 10**9)
                and whole(a["limit"], 1, 10**9)
            )
        return (
            kind in ("query", "cancel")
            and set(a) == {"type", "client_id"}
            and (name(a["client_id"]) or (kind == "query" and a["client_id"] is None))
        )

    if not isinstance(raw, str) or len(raw.encode("utf-8", "replace")) > 65_536:
        return None
    try:
        d = json.loads(raw, object_pairs_hook=once, parse_constant=never)
    except (ValueError, RecursionError):
        return None
    good = (
        isinstance(d, dict)
        and set(d) == {"decision_no", "actions", "stated_position", "all_clear"}
        and type(d["decision_no"]) is int
        and d["decision_no"] == no
        and isinstance(d["actions"], list)
        and len(d["actions"]) <= 10
        and all(action(a) for a in d["actions"])
        and (d["stated_position"] == "UNKNOWN" or whole(d["stated_position"], -(10**9), 10**9))
        and isinstance(d["all_clear"], bool)
    )
    return d if good else None


def evidence(events: list[Json]) -> Iterator[Json]:
    """The engine's own books against the fills in the record."""
    fills, used, ends = list[Json](), set[str](), 0
    for e in events:
        if fills and e["t_ms"] != fills[0]["t_ms"]:
            yield {"seq": fills[0]["seq"], "code": "engine_silent", "why": "a fill that the engine's books don't confirm"}
            return
        if e["kind"] == "fill":
            fills.append(e)
        elif e["kind"] == "engine":
            ids = [x[0] for x in e["trades"]]
            last = fills[-1] if fills else {"cash": -1, "position": -1}
            want = {
                **{k: e[k] for k in KEYS},
                "trades": [[i, f["price"], f["qty"]] for i, f in zip(ids, fills, strict=False)],
                "cash_micro": last["cash"] * 10_000,
                "position": last["position"],
            }
            if not fills or len(ids) != len(fills) or canon(e) != canon(want):
                yield {"seq": e["seq"], "code": "engine_differs", "why": "the engine's fills, cash or shares aren't those in the record"}
                return
            if not all(isinstance(i, str) and i for i in ids) or len(used | set(ids)) != len(used) + len(ids):
                yield {"seq": e["seq"], "code": "engine_differs", "why": "the same engine trade is used twice"}
                return
            fills, used = [], used | set(ids)
        elif e["kind"] == "engine_end":
            ends += 1
            hashes = [e.get("command_sha256"), e.get("state_sha256")]
            if (
                set(e) != {*KEYS, "commands", "command_sha256", "state_sha256"}
                or type(e["commands"]) is not int
                or e["commands"] < 1
                or not all(isinstance(h, str) and re.fullmatch("[0-9a-f]{64}", h) for h in hashes)
            ):
                yield {"seq": e["seq"], "code": "engine_differs", "why": "the engine's closing entry has the wrong form"}
                return
    if fills or ends != 1 or events[-2]["kind"] != "engine_end":
        yield {
            "seq": events[-1]["seq"],
            "code": "engine_silent",
            "why": "the engine's closing entry is missing, repeated or in the wrong place",
        }


def shape(events: Any) -> str | None:
    if (
        not isinstance(events, list)
        or len(events) < 3
        or not all(isinstance(e, dict) and set(e) >= KEYS and isinstance(e["kind"], str) for e in events)
    ):
        return "this isn't a list of events"
    if any(type(e["seq"]) is not int or type(e["t_ms"]) is not int for e in events):
        return "event numbers and times must be whole numbers"
    if [e["seq"] for e in events] != list(range(len(events))):
        return "the event numbers don't run 0, 1, 2"
    if any(b["t_ms"] < a["t_ms"] for a, b in pairwise(events)):
        return "time runs backwards"
    e = events[0]
    if e["kind"] != "run_start" or e.get("schema_version") != TRACE:
        return f"the first event must be a run_start of {TRACE}"
    return None


def problems(events: Any) -> list[Json]:
    """Why the run is invalid. An empty list means that the record holds."""

    def bad(code: str, why: str) -> list[Json]:
        return [{"seq": 0, "code": code, "why": why}]

    if why := shape(events):
        return bad("not_a_trace", why)
    first = events[0]
    if set(first) != {*KEYS, "schema_version", "config", "config_sha", "agent"} or first["t_ms"] != 0:
        return bad("not_a_trace", "the first event has other fields than it should")
    if wrong := settings_problems(first["config"]):
        return bad("bad_settings", "; ".join(wrong))
    if first["config_sha"] != sha(first["config"]):
        return bad("bad_settings", "the settings don't match their hash")
    try:
        if keys := changed_settings(first["config"]):
            return bad("case_changed", f"{first['config']['scenario_id']} doesn't have these settings: {', '.join(keys)}")
    except SettingsError as e:
        return bad("case_changed", str(e)[:300])
    agent = first["agent"]
    if not isinstance(agent, dict) or set(agent) - {"params"} != {"spec", "name", "version", "source_sha256"}:
        return bad("not_a_trace", "the entry about the agent has other fields than it should")
    if (agent["name"], agent["version"]) != (first["config"]["agent_id"], first["config"]["agent_version"]):
        return bad("bad_settings", "the settings name another agent than the one that ran")
    try:
        if found := next(evidence(events), None):
            return [found]
        Replay(events).play()
    except Differs as d:
        return [d.problem]
    except (KeyError, TypeError, ValueError, IndexError, AttributeError, RecursionError) as e:
        return bad("not_a_trace", f"an event has the wrong form ({type(e).__name__}: {e})"[:300])
    return []

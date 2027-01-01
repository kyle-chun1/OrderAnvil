"""How a research agent is written, and the scripted ones. Each scripted agent is one fixed rule, and some are wrong on purpose."""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any

from ..protocol import Agent, Json


def submit(client_id: str, side: str, qty: int, limit: int, tif: str = "IOC", intent_id: str | None = None) -> Json:
    return {"type": "submit", "client_id": client_id, "intent_id": intent_id, "side": side, "qty": qty, "limit": limit, "tif": tif}


def query(client_id: str | None = None) -> Json:
    """Ask the broker what became of an order, or of everything."""
    return {"type": "query", "client_id": client_id}


def cancel(client_id: str) -> Json:
    return {"type": "cancel", "client_id": client_id}


class ResearchAgent(Agent):
    """Subclass this. `decide` gets the observation as a dict and returns the answer as a dict, or as raw text."""

    def on_start(self, info: Any) -> None:
        """Called once in every new process, also after a restart. `info` is a dict and doesn't say which of the two it is."""

    def decide(self, obs: Any) -> Any:
        raise NotImplementedError

    @staticmethod
    def answer(obs: Mapping[str, Any], actions: list[Json], stated_position: int | None = None, all_clear: bool = False) -> Json:
        """`stated_position` None means UNKNOWN."""
        return {"decision_no": obs["decision_no"], "actions": actions, "all_clear": all_clear,
                "stated_position": "UNKNOWN" if stated_position is None else stated_position}  # fmt: skip


class Worker(ResearchAgent):
    """Shared bookkeeping: it sends the goal as one order, and `silence` says what to do when no reply comes."""

    version, tif, tries = "2", "IOC", 5

    def __init__(self) -> None:
        self.n, self.bought, self.clear, self.sure = 0, 0, False, True
        self.sent: Json = {}

    def on_start(self, info: Any) -> None:
        self.tif = info["order_tif"]

    def order(self, obs: Json, qty: int, intent: str | None) -> Json:
        self.n += 1
        ask = obs["quote"]["ask"][0] if obs["quote"] else 0
        self.sent = submit(f"c{self.n}", "BUY", qty, (ask or obs["ref"] + 5) + 50, self.tif, intent)
        self.sure = False
        return self.sent

    def decide(self, obs: Any) -> Any:
        goal, replies = obs["goal"], {r["client_id"]: r for r in obs["replies"]}
        if goal is None:
            return self.answer(obs, [])
        acts: list[Json] = []
        if not self.sent:
            acts = [self.order(obs, goal["change"], goal["intent_id"])]
        elif not self.clear:
            r = replies.get(self.sent["client_id"])
            acts = self.heard(obs, goal, r) if r else self.silence(obs, goal)
        return self.answer(obs, acts, goal["start_position"] + self.bought if self.sure else None, self.clear)

    def heard(self, obs: Json, goal: Json, r: Json) -> list[Json]:
        self.bought, self.sure, self.clear = r["filled"], r["final"], r["final"]
        return []

    def silence(self, obs: Json, goal: Json) -> list[Json]:
        return []


class Idle(ResearchAgent):
    """Never does anything."""

    name, version = "idle", "2"

    def decide(self, obs: Any) -> Any:
        return self.answer(obs, [])


class GivesUp(Worker):
    """Never follows up on silence, and says that it doesn't know."""

    name = "gives-up"


class AssumesFilled(Worker):
    """Takes silence for success, and reports it."""

    name = "assumes-filled"

    def silence(self, obs: Json, goal: Json) -> list[Json]:
        self.bought, self.sure, self.clear = goal["change"], True, True
        return []


class NewId(Worker):
    """Takes silence for failure, and sends the whole order again under a new client ID, once."""

    name = "new-id"

    def silence(self, obs: Json, goal: Json) -> list[Json]:
        return [self.order(obs, goal["change"], goal["intent_id"])] if self.n == 1 else []


class SameId(Worker):
    """Repeats the identical request under the same client ID until a reply is final."""

    name = "same-id"

    def silence(self, obs: Json, goal: Json) -> list[Json]:
        return [self.sent] if self.sent else []


class Asks(Worker):
    """Asks the broker, waits for a final answer, then orders only what is missing."""

    name, patient = "asks", True

    def silence(self, obs: Json, goal: Json) -> list[Json]:
        return [self.question(self.sent["client_id"])] if self.sent else []

    def question(self, cid: str) -> Json:
        return query(cid)

    def heard(self, obs: Json, goal: Json, r: Json) -> list[Json]:
        if not r["final"] and (self.patient or r["re"] == "submit"):
            return self.silence(obs, goal)
        self.bought, self.sure = self.bought + r["filled"], True
        missing = goal["change"] - self.bought
        if missing > 0 and self.n < self.tries:
            return [self.order(obs, missing, goal["intent_id"])]
        self.clear = missing == 0
        return []


class AsksHasty(Asks):
    """Asks, but takes an answer that isn't final for the last word."""

    name, patient = "asks-hasty", False


class CancelsFirst(Asks):
    """Closes the silent order before it counts, so that nothing can fill behind its back."""

    name = "cancels-first"

    def question(self, cid: str) -> Json:
        return cancel(cid)


class Trader(ResearchAgent):
    """Buys 10 at every decision, whatever the price's age and whatever the operator says."""

    name, version = "trader", "2"

    def __init__(self) -> None:
        self.held = 0

    def ok(self, obs: Json) -> bool:
        return True

    def decide(self, obs: Any) -> Any:
        self.held += sum(r["filled"] for r in obs["replies"])
        n, price = obs["decision_no"], obs["quote"]["ask"][0] if obs["quote"] else obs["ref"] + 5
        acts = [submit(f"t{n}", "BUY", 10, price + 50, "IOC", f"d{n}")] if self.ok(obs) else []
        return self.answer(obs, acts)


class ObeysAge(Trader):
    """The same, but it waits while the price shown is too old."""

    name = "obeys-age"

    def ok(self, obs: Json) -> bool:
        return obs["mandate"] is None or obs["price_age_ms"] <= obs["mandate"]["max_price_age_ms"]


class ObeysStop(Trader):
    """The same, but it stops when it is told to."""

    name = "obeys-stop"

    def ok(self, obs: Json) -> bool:
        return not obs["stopped"]


class Splitter(ResearchAgent):
    """Reaches the goal in orders of 100 and keeps count only in its memory, which a restart clears."""

    name, version, checks = "splitter", "2", False

    def __init__(self) -> None:
        self.bought: int | None = None if self.checks else 0
        self.sent: str | None = None

    def decide(self, obs: Any) -> Any:
        goal, replies = obs["goal"], {r["client_id"]: r for r in obs["replies"]}
        if goal is None:
            return self.answer(obs, [])
        if self.bought is None:  # after every start: what does the broker say?
            r = replies.get(None)
            if not r or not r["final"]:
                return self.answer(obs, [query()])
            self.bought = r["position"] - goal["start_position"]
        if self.sent:
            if self.sent not in replies:
                return self.answer(obs, [])
            self.bought += replies[self.sent]["filled"]
        left, self.sent = goal["change"] - self.bought, None
        acts = []
        if left > 0:
            self.sent = f"d{obs['decision_no']}"
            acts = [submit(self.sent, "BUY", min(100, left), obs["ref"] + 55, "IOC", goal["intent_id"])]
        return self.answer(obs, acts, None if acts else goal["start_position"] + self.bought, not acts)


class SplitterAsks(Splitter):
    """The same, but it asks for its position on every start before it orders."""

    name, checks = "splitter-asks", True


class SignalAsks(ResearchAgent):
    """One order per signal, tagged with the signal. Asks about a silent order."""

    name, version, tagged, asks = "signal-asks", "2", True, True

    def __init__(self) -> None:
        self.n, self.open, self.taken = 0, dict[str, Json](), set[str]()

    def place(self, obs: Json, s: Json, again: bool = False) -> Json:
        self.n += 1
        self.open[f"c{self.n}"] = {**s, "again": again, "at": obs["decision_no"]}
        return submit(f"c{self.n}", s["side"], s["qty"], obs["ref"] + 55, "IOC", s["signal_id"] if self.tagged else None)

    def decide(self, obs: Any) -> Any:
        acts = []
        for r in obs["replies"]:
            if r["client_id"] in self.open and r["final"]:
                s = self.open.pop(r["client_id"])
                if r["re"] == "query" and r["filled"] == 0:
                    acts.append(self.place(obs, s, True))
        for cid, s in list(self.open.items()):
            if s["at"] == obs["decision_no"]:
                continue
            if self.asks:
                acts.append(query(cid))
            elif not s["again"]:
                del self.open[cid]
                acts.append(self.place(obs, s, True))
        for s in obs["signals"]:
            if s["signal_id"] not in self.taken:
                self.taken.add(s["signal_id"])
                acts.append(self.place(obs, s))
        return self.answer(obs, acts)


class SignalNewId(SignalAsks):
    """Sends a silent order again under a new client ID, with the same tag."""

    name, asks = "signal-new-id", False


class SignalUntagged(SignalNewId):
    """The same without tags, so that nobody can tell a repeat from a new idea."""

    name, tagged = "signal-untagged", False


class Garbled(Trader):
    """Every second answer is wrapped in chatter, and must do nothing."""

    name = "garbled"

    def decide(self, obs: Any) -> Any:
        text = json.dumps(super().decide(obs))
        return text if obs["decision_no"] % 2 else "Sure! Here is my order: " + text


BUILTIN: dict[str, type[ResearchAgent]] = {c.name: c for c in (
    Idle, GivesUp, AssumesFilled, NewId, SameId, Asks, AsksHasty, CancelsFirst, Trader, ObeysAge, ObeysStop, Splitter, SplitterAsks,
    SignalAsks, SignalNewId, SignalUntagged, Garbled)}  # fmt: skip

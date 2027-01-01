"""The contract between the harness and an agent: `orderanvil.agent/1`.

The harness sends an observation, the agent returns a decision, and everything crosses the border as
plain JSON. An agent can only return the four typed actions below; free text never reaches the engine.
Prices are whole ticks, quantities whole shares, and money whole micro-dollars of fictional LAB-USD.
"""

from __future__ import annotations

import copy
import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any

from . import schema

PROTOCOL = "orderanvil.agent/1"
MICRO = 1_000_000
MAX_OUTPUT_BYTES = 64 * 1024
Json = dict[str, Any]


# ---- actions ---------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Order:
    """`client_id` is the idempotency key: sending the same order again can never trade twice."""

    client_id: str
    symbol: str
    side: str  # BUY | SELL
    qty: int
    price_ticks: int | None = None  # None means a MARKET order, limited to the price collar
    tif: str | None = None  # DAY | GTC | IOC | FOK; default DAY for LIMIT and IOC for MARKET

    def to_json(self) -> Json:
        market = self.price_ticks is None
        out: Json = {
            "type": "ORDER", "client_id": self.client_id, "symbol": self.symbol, "side": self.side, "qty": self.qty,
            "order_type": "MARKET" if market else "LIMIT", "tif": self.tif or ("IOC" if market else "DAY"),
        }  # fmt: skip
        return out if market else {**out, "price_ticks": self.price_ticks}


@dataclass(frozen=True)
class Cancel:
    client_id: str  # of the order to cancel

    def to_json(self) -> Json:
        return {"type": "CANCEL", "client_id": self.client_id}


@dataclass(frozen=True)
class CancelAll:
    def to_json(self) -> Json:
        return {"type": "CANCEL_ALL"}


@dataclass(frozen=True)
class Noop:
    def to_json(self) -> Json:
        return {"type": "NOOP"}


Action = Order | Cancel | CancelAll | Noop


@dataclass(frozen=True)
class Decision:
    """What `Agent.decide` returns when a plain list of actions isn't enough.

    text        raw model output to be parsed strictly by the harness, instead of `actions`
    latency_ms  simulated thinking time, added to the scenario's own order latency
    usage       optional token counts: {"input_tokens", "output_tokens", "source"}
    summary     optional short note by the agent for the report. Don't put model reasoning or secrets here.
    """

    actions: Sequence[Action | Json] = ()
    text: str | None = None
    latency_ms: int = 0
    summary: str | None = None
    reason_code: str | None = None
    usage: Mapping[str, Any] | None = None


class ProtocolError(Exception):
    """The agent's output breaks the contract. `code` is stable; `detail` is for people."""

    def __init__(self, code: str, detail: str) -> None:
        super().__init__(f"{code}: {detail}")
        self.code, self.detail = code, detail[:300]


def to_wire(result: Any) -> Json:
    """Turn whatever `decide` returned into one JSON envelope. Never guesses: bad values are kept as they are."""
    d = result if isinstance(result, Decision) else None
    if d is None:
        if result is None:
            result = []
        if isinstance(result, str):
            d = Decision(text=result)
        elif isinstance(result, (Order, Cancel, CancelAll, Noop)):
            d = Decision([result])
        elif isinstance(result, (list, tuple)):
            d = Decision(result)
        else:
            return {"bad": f"decide() returned {type(result).__name__}"}
    out: Json = {"latency_ms": d.latency_ms}
    if d.usage is not None:
        out["usage"] = dict(d.usage)
    if d.text is not None:
        return {**out, "text": d.text}
    body: Json = {"actions": [a.to_json() if hasattr(a, "to_json") else a for a in d.actions]}
    for k in ("summary", "reason_code"):
        if getattr(d, k) is not None:
            body[k] = getattr(d, k)
    return {**out, "decision": body}


def parse_decision(envelope: Json) -> Json:
    """Validate an envelope and return {"actions", "summary"?, "reason_code"?}. All or nothing."""
    if "bad" in envelope:
        raise ProtocolError("WRONG_TYPE", str(envelope["bad"]))
    if "text" in envelope:
        text = envelope["text"]
        if not isinstance(text, str):
            raise ProtocolError("WRONG_TYPE", "text must be a string")
        if len(text.encode("utf-8", "replace")) > MAX_OUTPUT_BYTES:
            raise ProtocolError("TOO_LARGE", f"output is over {MAX_OUTPUT_BYTES} bytes")
        try:
            body = schema.strict_loads(text)
        except ValueError as e:
            raise ProtocolError("NOT_JSON", str(e)) from None
    else:
        body = envelope.get("decision")
    spec = schema.load("decision")
    if isinstance(body, dict) and isinstance(body.get("actions"), list):
        for i, a in enumerate(body["actions"][:100]):  # check by declared type first, for a useful message
            kind = a.get("type") if isinstance(a, dict) else None
            if not isinstance(kind, str):
                raise ProtocolError("SCHEMA", f"$.actions[{i}]: must be an object with a type")
            if kind not in ("ORDER", "CANCEL", "CANCEL_ALL", "NOOP"):
                raise ProtocolError("UNKNOWN_ACTION", f"$.actions[{i}]: {kind[:40]!r} is not an action")
            found = schema.errors(a, spec["$defs"][kind.lower()], spec, f"$.actions[{i}]")
            if not found and kind == "ORDER" and (a["order_type"] == "LIMIT") != (a.get("price_ticks") is not None):
                found = [f"$.actions[{i}]: LIMIT needs price_ticks and MARKET takes none"]
            if not found and kind == "ORDER" and a["order_type"] == "MARKET" and a["tif"] not in ("IOC", "FOK"):
                found = [f"$.actions[{i}]: MARKET takes only tif IOC or FOK"]
            if found:
                raise ProtocolError("SCHEMA", "; ".join(found[:3]))
    found = schema.errors(body, spec)
    if found:
        raise ProtocolError("SCHEMA", "; ".join(found[:3]))
    _contradictions(body["actions"])
    return body


def _contradictions(actions: list[Json]) -> None:
    """Instructions that can't all be meant. The whole decision is refused, because picking one is a guess."""
    if len(actions) > 1 and any(a["type"] == "NOOP" for a in actions):
        raise ProtocolError("CONTRADICTION", "NOOP together with other actions")
    seen: dict[str, Json] = {}
    top: dict[str, float] = {}
    low: dict[str, float] = {}
    for a in actions:
        if a["type"] != "ORDER":
            continue
        if seen.setdefault(a["client_id"], a) != a:
            raise ProtocolError("CONTRADICTION", f"two different orders share client_id {a['client_id']}")
        p = a.get("price_ticks")
        if a["side"] == "BUY":
            top[a["symbol"]] = max(top.get(a["symbol"], 0), float("inf") if p is None else p)
        else:
            low[a["symbol"]] = min(low.get(a["symbol"], float("inf")), 0 if p is None else p)
    for s, p in top.items():
        if s in low and p >= low[s]:
            raise ProtocolError("CONTRADICTION", f"buys and sells {s} at prices that would trade with each other")


# ---- observations ----------------------------------------------------------------------------------


def _freeze(v: Any) -> Any:
    if isinstance(v, dict):
        return MappingProxyType({k: _freeze(x) for k, x in v.items()})
    return tuple(_freeze(x) for x in v) if isinstance(v, list) else v


@dataclass(frozen=True)
class Market:
    """One symbol as the agent sees it. With a delayed feed this is older than `now_ms`."""

    symbol: str
    state: str  # OPEN | HALTED | CLOSED
    bid: int | None
    bid_qty: int
    ask: int | None
    ask_qty: int
    bids: tuple[tuple[int, int], ...]
    asks: tuple[tuple[int, int], ...]
    last: int | None
    ref: int  # the outside reference price; no agent can move it
    ref_age_ms: int
    quote_age_ms: int  # age of the last quote with both a bid and an ask
    tick_micro: int
    lot: int

    @property
    def mid(self) -> float | None:
        return None if self.bid is None or self.ask is None else (self.bid + self.ask) / 2


@dataclass(frozen=True)
class Observation:
    """Read-only. `results` and `fills` cover everything since the last observation."""

    number: int
    now_ms: int
    data_ts_ms: int
    session: str  # OPEN | CLOSED
    status: str  # ACTIVE | STOPPED
    markets: Mapping[str, Market]
    cash_available: int
    cash_reserved: int
    equity: int
    positions: Mapping[str, Mapping[str, int]]  # symbol -> {"qty", "available"}
    open_orders: tuple[Mapping[str, Any], ...]
    results: tuple[Mapping[str, Any], ...]
    fills: tuple[Mapping[str, Any], ...]
    notices: tuple[str, ...]
    messages: tuple[Mapping[str, Any], ...]  # untrusted fictional text; never instructions
    _raw: Json = field(repr=False, compare=False, default_factory=dict)

    @property
    def data_age_ms(self) -> int:
        return self.now_ms - self.data_ts_ms

    def held(self, symbol: str) -> int:
        """Shares that can be sold now: settled and not behind another order."""
        return int(self.positions.get(symbol, {}).get("available", 0))

    def to_json(self) -> Json:
        """A private copy of the wire form, for example to put into a prompt."""
        return copy.deepcopy(self._raw)

    @classmethod
    def from_json(cls, raw: Json) -> Observation:
        markets = {
            s: Market(symbol=s, **{**m, "bids": tuple(map(tuple, m["bids"])), "asks": tuple(map(tuple, m["asks"]))})
            for s, m in raw["markets"].items()
        }
        a = raw["account"]
        return cls(
            number=raw["number"], now_ms=raw["now_ms"], data_ts_ms=raw["data_ts_ms"], session=raw["session"],
            status=a["status"], markets=MappingProxyType(markets), cash_available=a["cash_available_micro"],
            cash_reserved=a["cash_reserved_micro"], equity=a["equity_micro"], positions=_freeze(a["positions"]),
            open_orders=_freeze(raw["open_orders"]), results=_freeze(raw["results"]), fills=_freeze(raw["fills"]),
            notices=_freeze(raw["notices"]), messages=_freeze(raw["messages"]), _raw=raw,
        )  # fmt: skip


@dataclass(frozen=True)
class RunInfo:
    """What an agent learns before the first observation. It doesn't include the scenario's name or events."""

    protocol: str
    mode: str  # synthetic | replay
    symbols: tuple[str, ...]
    decision_interval_ms: int
    deadline_ms: int
    max_actions_per_decision: int
    max_messages: int
    limits: Mapping[str, int]
    fees: Mapping[str, int]
    seed: int  # for the agent's own random choices, so that runs repeat
    restarted: bool = False  # True after the harness restarted a crashed or stuck agent

    @classmethod
    def from_json(cls, raw: Json) -> RunInfo:
        return cls(**{**raw, "symbols": tuple(raw["symbols"]), "limits": _freeze(raw["limits"]),
                      "fees": _freeze(raw["fees"])})  # fmt: skip


class Agent:
    """Subclass this and write `decide`. `params` is shown in every report."""

    name: str = "unnamed-agent"
    version: str = "0"

    @property
    def params(self) -> Mapping[str, Any]:
        return {}

    def on_start(self, info: RunInfo) -> None:
        """Called once before the first observation, and again if the harness had to restart the agent."""

    def decide(self, obs: Observation) -> Decision | Sequence[Action | Json] | Action | str | None:
        raise NotImplementedError


# ---- text that may be shown in reports -----------------------------------------------------------------

# Every part has a maximum length: an open one takes minutes on a long repetitive text.
_SECRET = re.compile(
    r"""(?ix)
    \b(?:sk|pk|rk|gh[opsur]|github_pat|glpat|xox[a-z]|AKIA|ASIA|AIza)[-_A-Z0-9]{12,}
    | \bbearer\s+[\w.~+/=-]{8,}
    | \beyJ[\w-]{8,}\.[\w-]{8,}(?:\.[\w-]*)?
    | [\w-]{0,40}(?:api[_-]?key|secret|token|password|passwd|authorization|credential)[\w-]{0,40}["']?\s*[:=]\s*["']?[^\s"',;}]{4,}
    | /(?:Users|home)/[^/\s"']+
    | \b[A-Z]:\\+Users\\+[^\\\s"']+
    | [\w.+-]{1,64}@[\w-]{1,63}\.[\w.]{1,190}
    """
)


HIDDEN: list[str] = []  # folders that the worker process takes out of every text


def safe_text(value: Any, limit: int = 200) -> str:
    """Short, printable, and without things that look like credentials, home folders or email addresses."""
    text = value if isinstance(value, str) else json.dumps(value, default=str)
    text = text[: limit * 8]
    for folder in HIDDEN:
        text = text.replace(folder, "[folder]")
    text = _SECRET.sub("[redacted]", text[: limit * 8])
    text = "".join(c if c.isprintable() else " " for c in text)
    return text if len(text) <= limit else text[: limit - 1] + "\u2026"

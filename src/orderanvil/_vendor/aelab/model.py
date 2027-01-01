"""Value types, limits and fee arithmetic. All money is integer micro-dollars of fictional LAB-USD."""

from __future__ import annotations

import datetime as dt
import hashlib
import json
from dataclasses import dataclass, field
from typing import Any

MICRO = 1_000_000  # micro-dollars per LAB-USD, and also parts per million
CASH = "USD"
MAX_PRICE_TICKS = 1_000_000
MAX_ORDER_QTY = 100_000
MAX_DEPOSIT = 10_000_000 * MICRO
MAX_ISSUE = 10_000_000
# Every integer the API returns must survive a JavaScript double.
MAX_BALANCE = 2**53 - 1


class Reject(Exception):
    """A business rejection. Handlers raise it before they change any state."""

    def __init__(self, reason: str, detail: str = "") -> None:
        super().__init__(reason)
        self.reason, self.detail = reason, detail


class InvariantError(RuntimeError):
    """State is not what it must be. The service stops accepting work when this escapes."""


def canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def digest(value: Any) -> str:
    return hashlib.sha256(canonical(value).encode()).hexdigest()


def ceil_div(a: int, b: int) -> int:
    return -(-a // b)


def next_business_day(day: str) -> str:
    """Monday to Friday. The simulated calendar has no holidays."""
    d = dt.date.fromisoformat(day) + dt.timedelta(days=1)
    while d.weekday() >= 5:
        d += dt.timedelta(days=1)
    return d.isoformat()


@dataclass(frozen=True)
class FeeSchedule:
    """Rates are micro-dollars per share and parts per million of notional (1 bp = 100 ppm).

    Rebates (negative rates) are not supported. The caps keep a seller's fee below the sale proceeds.
    """

    version: int
    name: str
    maker_per_share: int = 0
    taker_per_share: int = 0
    maker_ppm: int = 0
    taker_ppm: int = 0
    deposit_ppm: int = 0
    monthly_micro: int = 0

    CAPS = {
        "maker_per_share": 5_000,
        "taker_per_share": 5_000,
        "maker_ppm": 10_000,
        "taker_ppm": 10_000,
        "deposit_ppm": 50_000,
        "monthly_micro": 10_000 * MICRO,
    }

    def __post_init__(self) -> None:
        for name, cap in self.CAPS.items():
            v = getattr(self, name)
            if type(v) is not int or not 0 <= v <= cap:
                raise Reject("INVALID_FEE", f"{name} must be an integer from 0 to {cap}")

    def deposit_fee(self, gross: int) -> int:
        return ceil_div(gross * self.deposit_ppm, MICRO)


@dataclass
class Instrument:
    symbol: str
    name: str
    tick_micro: int
    lot: int
    ref_ticks: int
    ref_ts: int
    state: str = "OPEN"  # OPEN | HALTED
    halt_reason: str | None = None
    last_ticks: int | None = None
    issued: int = 0
    volume: int = 0
    # Recent references as [time, ticks]: falling highs and rising lows, so the first of each is the extreme.
    highs: list[list[int]] = field(default_factory=list)
    lows: list[list[int]] = field(default_factory=list)


@dataclass
class Order:
    id: str
    account: str
    agent: str | None
    owner: str
    symbol: str
    side: str  # BUY | SELL
    type: str  # LIMIT | MARKET
    tif: str  # DAY | GTC | IOC | FOK
    qty: int
    limit: int  # ticks; for MARKET this is the protection price
    ts: int
    prio: int
    fee_version: int
    filled: int = 0
    reserved: int = 0  # micro-dollars for BUY, shares for SELL
    fee_ps: int = 0  # accrued per-share fees
    fee_num: int = 0  # accrued notional x ppm, rounded up once per order
    fee_charged: int = 0
    status: str = "OPEN"  # OPEN | PARTIALLY_FILLED | FILLED | CANCELED | EXPIRED
    reason: str | None = None

    @property
    def open_qty(self) -> int:
        return self.qty - self.filled

    @property
    def live(self) -> bool:
        return self.status in ("OPEN", "PARTIALLY_FILLED")


@dataclass
class Limits:
    max_order_qty: int = 10_000
    max_order_value: int = 1_000_000 * MICRO
    max_position: int = 100_000
    max_exposure: int = 10_000_000 * MICRO
    max_open_orders: int = 200


@dataclass
class AgentLimits:
    max_order_qty: int = 10_000
    max_order_value: int = 1_000_000 * MICRO
    session_buy_budget: int = 10_000_000 * MICRO


@dataclass
class Account:
    id: str
    owner: str
    limits: Limits = field(default_factory=Limits)
    stopped: bool = False  # by the account holder
    suspended: bool = False  # by an operator
    positions: dict[str, list[int]] = field(default_factory=dict)  # symbol -> [qty, cost_micro]
    open_buy_qty: dict[str, int] = field(default_factory=dict)
    realized: int = 0
    deposits_gross: int = 0
    deposit_fees: int = 0
    withdrawals: int = 0
    issued_value: int = 0
    infra_fees: int = 0
    trade_fees: int = 0


@dataclass
class Agent:
    id: str
    account: str
    name: str
    limits: AgentLimits = field(default_factory=AgentLimits)
    stopped: bool = False
    suspended: bool = False
    session_bought: int = 0  # filled buys this session, micro-dollars including fees


@dataclass
class Obligation:
    id: str
    symbol: str
    qty: int
    price: int
    notional: int
    buyer: str
    seller: str
    buy_fee: int
    sell_fee: int
    trade_date: str
    settle_date: str
    taker_side: str
    ts: int
    status: str = "PENDING"  # PENDING | FAILED | SETTLED
    attempts: int = 0
    inject_failure: bool = False


@dataclass
class Guards:
    collar_bps: int = 1_000  # limit price must be within this distance of the reference
    trade_guard_bps: int = 1_000  # no trade prints further from the reference than this
    move_halt_bps: int = 1_000  # the reference moving more than this within the window halts the symbol
    move_window_ms: int = 300_000
    max_ref_age_ms: int = 60_000


@dataclass
class SurveillanceConfig:
    stp_attempts: int = 5
    otr_min_orders: int = 100
    otr_ratio: int = 50  # orders + replaces per filled order
    cancel_min_orders: int = 100
    cancel_pct: int = 95
    burst_per_second: int = 40  # below the default rate limit, or it could never fire
    concentration_min_qty: int = 1_000
    concentration_pct: int = 60
    price_move_bps: int = 500
    reciprocal_qty: int = 500

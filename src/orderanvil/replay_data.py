"""Read recorded quotes: `orderanvil.replay/1`, as CSV or JSON Lines plus a small metadata file.

Strict on purpose. A file that is ambiguous, out of order or of an unsupported kind is refused with the
line number, because a silent repair would show up later as a made-up fill.
"""

from __future__ import annotations

import csv
import hashlib
import io
import re
from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from . import schema
from .protocol import Json, safe_text

FORMAT = "orderanvil.replay/1"
COLUMNS = ("ts_utc", "symbol", "event", "bid", "bid_qty", "ask", "ask_qty", "price", "qty")
MAX_BYTES, MAX_RECORDS = 200_000_000, 1_000_000
_TS = re.compile(r"(\d{4}-\d\d-\d\d)T(\d\d:\d\d:\d\d)(?:\.(\d{1,9}))?Z")
_NUMBER = re.compile(r"\d{1,12}(\.\d{1,8})?")
_QTY = re.compile(r"\d{1,12}")
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_BARS = {"open", "high", "low", "close", "ohlc", "vwap", "volume"}


class DataError(ValueError):
    pass


@dataclass(frozen=True)
class Record:
    ts: int  # milliseconds since 1970, rounded UP so that nothing is visible early
    symbol: str  # the simulated name, LAB-...
    event: str  # QUOTE | TRADE
    bid: int | None = None
    bid_qty: int = 0
    ask: int | None = None
    ask_qty: int = 0
    price: int | None = None
    qty: int = 0
    line: int = 0


@dataclass
class Dataset:
    meta: Json
    records: list[Record]
    sha256: str
    file_name: str
    notes: Counter[str] = field(default_factory=Counter)

    @property
    def is_fixture(self) -> bool:
        return self.meta["kind"] == "synthetic-fixture"

    @property
    def label(self) -> str:
        return "SYNTHETIC FIXTURE, not market data" if self.is_fixture else "user-supplied recorded data"

    def public(self) -> Json:
        return {
            **{k: safe_text(self.meta[k], 500) for k in ("source", "license", "provenance")},
            "file": self.file_name, "sha256": self.sha256, "label": self.label, "records": len(self.records),
            "first": iso(self.records[0].ts), "last": iso(self.records[-1].ts), "notes": dict(sorted(self.notes.items())),
            **{k: self.meta[k] for k in ("kind", "tick_size", "lot_size",
                                         "price_adjustment", "on_anomaly", "symbols")},
        }  # fmt: skip


def iso(ms: int) -> str:
    return (_EPOCH + timedelta(milliseconds=ms)).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def parse_ns(text: Any) -> int:
    """Nanoseconds since 1970."""
    m = _TS.fullmatch(text) if isinstance(text, str) else None
    if not m:
        raise DataError(f"timestamp {str(text)[:40]!r} must look like 2030-01-07T14:30:00.000Z, in UTC")
    try:
        whole = datetime.fromisoformat(f"{m[1]}T{m[2]}+00:00")
    except ValueError as e:
        raise DataError(f"timestamp {text!r}: {e}") from None
    nanos = int((m[3] or "0").ljust(9, "0"))
    return int((whole - _EPOCH).total_seconds()) * 1_000_000_000 + nanos


def parse_ts(text: Any) -> int:
    return to_ms(parse_ns(text))


def to_ms(ns: int) -> int:
    """Rounded up, so that nothing is seen early."""
    return -(-ns // 1_000_000)


def meta_path(data: Path) -> Path:
    return data.with_suffix(".meta.json")


def load_meta(path: Path) -> Json:
    if not path.is_file():
        raise DataError(f"{path.name} is missing. Replay needs it to know the source, license and tick size")
    try:
        meta = schema.strict_loads(path.read_text("utf-8"))
    except (ValueError, OSError) as e:
        raise DataError(f"{path.name}: {e}") from None
    found = schema.errors(meta, schema.load("replay_meta"))
    if found:
        raise DataError(f"{path.name}: {'; '.join(found[:3])}")
    meta.setdefault("on_anomaly", "reject")
    if len(set(meta["symbols"])) != len(meta["symbols"]):
        raise DataError(f"{path.name}: symbols repeat")
    tick = Decimal(meta["tick_size"])
    if tick * 1_000_000 != int(tick * 1_000_000) or not Decimal("0.01") <= tick <= 1:
        raise DataError(f"{path.name}: tick_size must be from 0.01 to 1; finer ticks aren't supported")
    return meta


def _rows(path: Path, text: str) -> Iterator[tuple[int, Json]]:
    if path.suffix == ".jsonl":
        for n, line in enumerate(text.splitlines(), 1):
            if line.strip():
                try:
                    row = schema.strict_loads(line)
                except ValueError as e:
                    raise DataError(f"line {n}: {e}") from None
                if not isinstance(row, dict) or not set(row) <= set(COLUMNS):
                    raise DataError(f"line {n}: fields must be among {', '.join(COLUMNS)}")
                yield n, row
        return
    reader = csv.reader(io.StringIO(text, newline=""), strict=True)
    try:
        header = next(reader, [])
        if set(h.strip().lower() for h in header) & _BARS:
            raise DataError("this looks like price bars (open/high/low/close). Bars don't say what could have "
                            "traded, so OrderAnvil doesn't replay them. Supply quotes with sizes")  # fmt: skip
        if tuple(header) != COLUMNS:
            raise DataError(f"the header must be exactly: {','.join(COLUMNS)}")
        for row in reader:
            if len(row) != len(COLUMNS):
                raise DataError(f"line {reader.line_num}: has {len(row)} fields, needs {len(COLUMNS)}")
            yield reader.line_num, dict(zip(COLUMNS, row, strict=True))
    except csv.Error as e:
        raise DataError(f"line {reader.line_num}: {e}") from None


def load(path: Path) -> Dataset:
    if path.suffix not in (".csv", ".jsonl"):
        raise DataError(f"{path.name}: data must be a .csv or .jsonl file")
    if not path.is_file():
        raise DataError(f"no such file: {path}")
    if path.stat().st_size > MAX_BYTES:
        raise DataError(f"{path.name} is over {MAX_BYTES // 1_000_000} MB; split it")
    meta = load_meta(meta_path(path))
    raw = path.read_bytes()
    try:
        text = raw.decode("utf-8-sig")  # spreadsheets like to add a byte-order mark
    except UnicodeDecodeError as e:
        raise DataError(f"{path.name}: {e}") from None
    tick, lot = Decimal(meta["tick_size"]), meta["lot_size"]
    allowed, skip = set(meta["symbols"]), meta["on_anomaly"] == "skip"
    notes: Counter[str] = Counter()
    out: list[Record] = []
    last = -1
    previous: dict[str, tuple] = {}

    def ticks(n: int, name: str, v: Any) -> int | None:
        if v is None or v == "":
            return None
        if not isinstance(v, str) or not _NUMBER.fullmatch(v):
            raise DataError(f"line {n}: {name} {str(v)[:30]!r} must be a plain decimal written as text, such as 100.25")
        try:
            q = Decimal(v) / tick
        except InvalidOperation:
            raise DataError(f"line {n}: {name} is out of range") from None
        if q != int(q) or not 1 <= q <= 1_000_000:
            raise DataError(f"line {n}: {name} {v} must be a positive multiple of the tick {tick}, up to 1,000,000 ticks")
        return int(q)

    def size(n: int, name: str, v: Any) -> int:
        if v is None or v == "":
            return 0
        if type(v) is int and v >= 0:
            v = str(v)
        if not isinstance(v, str) or not _QTY.fullmatch(v):
            raise DataError(f"line {n}: {name} {str(v)[:30]!r} must be a whole number of shares")
        return int(v)

    for n, row in _rows(path, text):
        if len(out) >= MAX_RECORDS:
            raise DataError(f"over {MAX_RECORDS:,} records; split the file")
        try:
            ns = parse_ns(row.get("ts_utc"))
        except DataError as e:
            raise DataError(f"line {n}: {e}") from None
        if ns < last:
            raise DataError(f"line {n}: time goes backwards. Records must be in time order")
        sym, event = str(row.get("symbol")), row.get("event")
        if sym not in allowed:
            raise DataError(f"line {n}: symbol {str(sym)[:20]!r} isn't listed in the metadata")
        bid, ask, price = (ticks(n, k, row.get(k)) for k in ("bid", "ask", "price"))
        bid_qty, ask_qty, qty = (size(n, k, row.get(k)) for k in ("bid_qty", "ask_qty", "qty"))
        if event == "QUOTE":
            if price is not None or qty:
                raise DataError(f"line {n}: a QUOTE takes no price or qty")
            if (bid is None) != (bid_qty == 0) or (ask is None) != (ask_qty == 0):
                raise DataError(f"line {n}: each side of a QUOTE needs both a price and a size, or neither")
            if bid is not None and ask is not None and bid >= ask:
                if not skip:
                    raise DataError(f"line {n}: bid is not below ask. Set on_anomaly to skip to treat it as no quote")
                notes["crossed_or_locked_quotes_treated_as_no_quote"] += 1
                bid, bid_qty, ask, ask_qty = None, 0, None, 0
            elif bid is None or ask is None:
                notes["quotes_missing_a_side"] += 1
        elif event == "TRADE":
            if price is None or not qty or bid is not None or ask is not None or bid_qty or ask_qty:
                raise DataError(f"line {n}: a TRADE takes price and qty only")
        else:
            raise DataError(f"line {n}: event must be QUOTE or TRADE, not {str(event)[:20]!r}")
        if bid_qty % lot or ask_qty % lot:
            notes["odd_lot_sizes_rounded_down"] += 1
            bid_qty, ask_qty = bid_qty - bid_qty % lot, ask_qty - ask_qty % lot
            bid, ask = bid if bid_qty else None, ask if ask_qty else None
        same = (ns, event, bid, bid_qty, ask, ask_qty, price, qty)
        if event == "QUOTE" and previous.get(sym) == same:
            if not skip:
                raise DataError(f"line {n}: repeats the quote before it. Set on_anomaly to skip to drop repeats")
            notes["repeated_quotes_dropped"] += 1
            continue
        if event == "QUOTE":
            previous[sym] = same
        if ns % 1_000_000:
            notes["timestamps_rounded_up_to_a_millisecond"] += 1
        last = ns
        out.append(Record(to_ms(ns), f"LAB-{sym}", event, bid, bid_qty, ask, ask_qty, price, qty, n))
    for sym in meta["symbols"]:
        if not any(r.symbol == f"LAB-{sym}" and r.bid is not None and r.ask is not None for r in out):
            raise DataError(f"{path.name} has no two-sided quote for {sym}. Trades alone can't show what could have filled")
    notes["quotes"] = sum(r.event == "QUOTE" for r in out)
    notes["trades_shown_but_never_used_for_fills"] = sum(r.event == "TRADE" for r in out)
    return Dataset(meta, out, hashlib.sha256(raw).hexdigest(), path.name, notes)

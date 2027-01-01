"""Double-entry ledger. Every change of value is one transfer between two named buckets."""

from __future__ import annotations

from .model import CASH, MAX_BALANCE, InvariantError

EXTERNAL = f"EXTERNAL|{CASH}|source"  # goes negative by exactly the fake cash put into the lab
FEES = f"VENUE|{CASH}|fees"
CLEARING = "CLEARING"


def bucket(account: str, asset: str, kind: str) -> str:
    """kind is avail, resv (backs open orders) or pend (locked for unsettled trades)."""
    return f"{account}|{asset}|{kind}"


def issuer(symbol: str) -> str:
    return f"ISSUER|{symbol}|source"


class Ledger:
    def __init__(self, balances: dict[str, int] | None = None) -> None:
        self.balances: dict[str, int] = dict(balances or {})
        self.postings: list[list] = []  # postings of the command being applied; the journal keeps them

    def get(self, key: str) -> int:
        return self.balances.get(key, 0)

    def move(self, src: str, dst: str, amount: int, reason: str, ref: str) -> None:
        if amount == 0:
            return
        if amount < 0:
            raise InvariantError(f"negative transfer {src}->{dst} {amount}")
        if src.split("|")[1] != dst.split("|")[1]:
            raise InvariantError(f"transfer across assets {src}->{dst}")
        left = self.get(src) - amount
        if left < 0 and not src.endswith("|source"):
            raise InvariantError(f"overdraft on {src}: {left}")
        right = self.get(dst) + amount
        if right > MAX_BALANCE:
            raise InvariantError(f"balance bound exceeded on {dst}")
        self._set(src, left)
        self._set(dst, right)
        self.postings.append([src, dst, amount, reason, ref])

    def _set(self, key: str, value: int) -> None:
        # Zero balances are dropped so that equal economic states have equal hashes.
        if value:
            self.balances[key] = value
        else:
            self.balances.pop(key, None)

    def take_postings(self) -> list[list]:
        out, self.postings = self.postings, []
        return out

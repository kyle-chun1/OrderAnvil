"""A thin layer over the vendored exchange core. It adds a running hash of every command and nothing else."""

from __future__ import annotations

import hashlib
import json
import random
from collections import Counter
from collections.abc import Callable
from importlib import resources
from typing import Any

from ._vendor.aelab.engine import Engine
from .protocol import Json

VENDOR_COMMIT = "94705223dae7ff18f427af860b60878b6b6e42ae"
VENDOR_SHA256 = {
    "__init__.py": "a04f7e89b8d4069e383f9422f14662c7affac9e5686a10444bd844c2a1828bee",
    "book.py": "f02a107335bae68ca6e1df3c43b9555cace5594bd514aa321696988e751cab3e",
    "engine.py": "01998eb52fe02ce0672b7da4eb8a38490e6b291e1b2aeeb9a91a45c63135f25f",
    "ledger.py": "073265236393b9ee04d841dc60c3da320260eb6a2337eb42cbbc851bab23ea6c",
    "model.py": "2f74d20edd960ae161a5c9361ecfca7d8c878483050f0411357400f0c4c2ff42",
    "surveillance.py": "2c42df5b2aea925b93acbc1af066ed066fff5d37dd072f9050e90d0dcf080db2",
}
HARNESS = {"id": "harness", "role": "operator"}
NO_LIMIT = 2**53 - 1  # the largest amount the engine accepts


class HarnessError(RuntimeError):
    """The simulator itself broke a promise. The run is invalid, whatever the agent did."""


def changed_vendor_files() -> list[str]:
    root = resources.files("orderanvil").joinpath("_vendor", "aelab")
    return [n for n, h in VENDOR_SHA256.items() if hashlib.sha256(root.joinpath(n).read_bytes()).hexdigest() != h]


def stream(seed: int, name: str) -> random.Random:
    """An independent random stream per purpose, so one agent's choices never shift another's."""
    # The project's first name stays in this text: changing it would change every simulated market.
    return random.Random(int.from_bytes(hashlib.sha256(f"tokenblast/1|{seed}|{name}".encode()).digest()[:16], "big"))


class Venue:
    def __init__(self, on_event: Callable[[Json], None]) -> None:
        self.engine = Engine()
        self.now = 0
        self.commands: Counter[str] = Counter()
        self.refusals: Counter[str] = Counter()
        self._on_event = on_event
        self._digest = hashlib.sha256()

    def do(self, ctype: str, actor: Json = HARNESS, key: str | None = None, **payload: Any) -> Json:
        cmd = {"type": ctype, "ts": self.now, "actor": actor, "key": key, "payload": payload}
        try:
            result, events, _ = self.engine.apply(cmd)
        except Exception as e:  # the core refuses bad input with a result; an exception is a defect
            raise HarnessError(f"{ctype} raised {type(e).__name__}: {e}") from e
        self._digest.update(json.dumps([ctype, self.now, actor["id"], key, payload, result], sort_keys=True).encode())
        self.commands[ctype] += 1
        if result["status"] == "rejected":
            self.refusals[result["reason"]] += 1
        for ev in events:
            self._on_event(ev)
        return result

    def must(self, ctype: str, actor: Json = HARNESS, **payload: Any) -> Json:
        r = self.do(ctype, actor, **payload)
        if r["status"] != "accepted":
            raise HarnessError(f"setup command {ctype} was refused: {r['reason']} {r['detail']}")
        return r

    def check(self) -> Json:
        try:
            return self.engine.check()
        except Exception as e:
            raise HarnessError(f"invariant broken: {e}") from e

    def digest(self) -> str:
        return self._digest.hexdigest()

    def open_account(self, name: str, cash_micro: int, shares: dict[str, int], limits: Json) -> Json:
        """An account of its own beneficial owner, with one agent. Returns the agent's actor."""
        aid = self.must("create_account", owner_name=name)["account"]
        self.must("set_account_limits", account=aid, limits=limits)
        while cash_micro > 0:
            part = min(cash_micro, 10_000_000_000_000)
            self.must("deposit", account=aid, amount_micro=part)
            cash_micro -= part
        for sym, qty in shares.items():
            if qty:
                self.must("issue_shares", account=aid, symbol=sym, qty=qty)
        gid = self.must("create_agent", account=aid, name=name)["agent"]
        own = {k: limits[k] for k in ("max_order_qty", "max_order_value") if k in limits}
        budget = limits.get("max_exposure", NO_LIMIT)
        self.must("set_agent_limits", agent=gid, limits={**own, "session_buy_budget": budget})
        return {"id": gid, "role": "agent", "account": aid, "agent": gid}

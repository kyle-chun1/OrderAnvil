"""The agent's process for `orderanvil.research/2`. The observation arrives as text, and the agent gets exactly that text's content."""

from __future__ import annotations

import json
from typing import Any

from ..protocol import Json
from ..worker import main as serve
from .contract import sha


def answer(agent: Any, msg: Json) -> Json:
    """The raw answer, and the hash of the bytes that this process received."""
    got = sha(msg["obs"])
    out = agent.decide(json.loads(msg["obs"]))
    try:
        raw = out if isinstance(out, str) else json.dumps(out, allow_nan=False)
    except (TypeError, ValueError, RecursionError):
        raw = None  # not JSON, so a malformed answer
    return {"raw": raw, "sha": got}


def main() -> None:
    serve(dict, answer)


if __name__ == "__main__":
    main()

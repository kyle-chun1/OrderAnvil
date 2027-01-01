"""The harness side of a research agent. It delivers text and brings back text."""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any, Protocol

from ..host import AgentFailure, ProcessHost
from ..loader import AgentLoadError
from ..protocol import Json, safe_text
from .agents import BUILTIN, ResearchAgent
from .worker import answer


class ResearchHost(Protocol):
    about: Json

    def start(self, info: Json) -> None: ...
    def ask(self, text: str) -> tuple[Any, str | None]:
        """(raw answer, hash of the text as the agent's side received it). Raises AgentFailure."""
        ...

    def restart(self, info: Json) -> None: ...
    def close(self) -> None: ...


class Inline:
    """A fresh object in this process. For the scripted agents and for the SDK. No hard deadline."""

    def __init__(self, make: Callable[[], ResearchAgent], spec: str = "object") -> None:
        try:
            self.make, self.agent = make, make()
        except Exception as e:
            raise AgentLoadError(f"the agent can't be made: {type(e).__name__}: {safe_text(str(e), 200)}") from None
        self.about: Json = {"spec": spec, "name": safe_text(str(self.agent.name), 60), "version": safe_text(str(self.agent.version), 40),
                            "source_sha256": None}  # fmt: skip

    def _guard(self, fn: Callable[[], Any]) -> Any:
        try:
            return fn()
        except (Exception, SystemExit) as e:
            raise AgentFailure("CRASH", f"{type(e).__name__}: {safe_text(str(e), 200)}") from None

    def start(self, info: Json) -> None:
        self._guard(lambda: self.agent.on_start(json.loads(json.dumps(info))))

    def ask(self, text: str) -> tuple[Any, str | None]:
        out = self._guard(lambda: answer(self.agent, {"obs": text}))
        return out["raw"], out["sha"]

    def restart(self, info: Json) -> None:
        self.agent = self._guard(self.make)
        self.start(info)

    def close(self) -> None:
        pass


class Process(ProcessHost):
    """An agent file in its own process, as in v1. This is NOT a sandbox: only run code you trust."""

    worker = "orderanvil.research.worker"

    def ask(self, text: str) -> tuple[Any, str | None]:
        out, _ = self.decide(text)  # type: ignore[arg-type]  # sent as a JSON string, so that its bytes are fixed
        if "raw" not in out:
            return None, out.get("sha")  # not plain JSON, or too large
        return out["raw"], out["sha"]

    def restart(self, info: Json) -> None:
        self.close()
        self.start(info)  # a new process


def open_host(agent: str | Callable[[], ResearchAgent], timeout_s: float = 5.0) -> ResearchHost:
    if callable(agent):
        return Inline(agent)
    if agent.startswith("builtin:"):
        name = agent[8:]
        if name not in BUILTIN:
            raise AgentLoadError(f"no research agent {name!r}. Choose from: {', '.join(BUILTIN)}")
        return Inline(BUILTIN[name], agent)
    if agent.startswith("recorded:"):
        raise AgentLoadError("recorded answers belong to the v1 protocol. Use `research check --rerun` to repeat a research run")
    return Process(agent, timeout_s)

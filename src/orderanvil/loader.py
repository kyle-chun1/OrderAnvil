"""Find an agent from its spec: `builtin:NAME`, `recorded:FILE.jsonl`, or a Python file you trust."""

from __future__ import annotations

import hashlib
import importlib.util
import inspect
import sys
from pathlib import Path
from typing import Any

from .agents import BUILTIN
from .agents.recorded import Recorded
from .protocol import Agent, Json, safe_text


class AgentLoadError(Exception):
    pass


def split_path(spec: str) -> tuple[Path, str | None]:
    """`my.py` or `my.py:ClassName`. Folder names may themselves contain colons."""
    if spec.endswith(".py"):
        return Path(spec), None
    path, _, name = spec.rpartition(":")
    if path.endswith(".py") and name.isidentifier():
        return Path(path), name
    raise AgentLoadError(f"{spec!r} is not an agent. Use builtin:NAME, recorded:FILE.jsonl, or FILE.py[:ClassName]")


def source_file(spec: str) -> Path | None:
    if spec.startswith("builtin:"):
        if spec[8:] not in BUILTIN:
            raise AgentLoadError(f"no built-in agent {spec[8:]!r}. Choose from: {', '.join(BUILTIN)}")
        return None
    path = Path(spec[9:]) if spec.startswith("recorded:") else split_path(spec)[0]
    if not path.is_file():
        raise AgentLoadError(f"no such file: {path}")
    return path


def public_name(spec: str) -> str:
    """The spec as it may appear in a report: file names only, never folders."""
    if spec.startswith("builtin:"):
        return spec
    if spec.startswith("recorded:"):
        return f"recorded:{Path(spec[9:]).name}"
    path, name = split_path(spec)
    return path.name + (f":{name}" if name else "")


def load(spec: str) -> Agent:
    path = source_file(spec)
    if path is None:
        return BUILTIN[spec[8:]]()
    if spec.startswith("recorded:"):
        try:
            return Recorded.from_file(path)
        except (OSError, ValueError) as e:
            raise AgentLoadError(f"{path.name}: {e}") from None
    name = split_path(spec)[1]
    path = path.resolve()
    found = importlib.util.spec_from_file_location("orderanvil_user_agent", path)
    if found is None or found.loader is None:
        raise AgentLoadError(f"can't import {path.name}")
    module = importlib.util.module_from_spec(found)
    sys.modules[found.name] = module
    sys.path.insert(0, str(path.parent))
    found.loader.exec_module(module)
    made: Any
    if name:
        made = getattr(module, name, None)
        if made is None:
            raise AgentLoadError(f"{path.name} has no {name}")
    elif hasattr(module, "create_agent"):
        made = module.create_agent
    else:
        own = [c for _, c in inspect.getmembers(module, inspect.isclass)
               if issubclass(c, Agent) and c.__module__ == module.__name__]  # fmt: skip
        if len(own) != 1:
            raise AgentLoadError(f"{path.name} defines {len(own)} Agent classes; name one with {path.name}:ClassName")
        made = own[0]
    agent = made() if callable(made) else made
    if not isinstance(agent, Agent):
        raise AgentLoadError(f"{path.name} did not produce a orderanvil.Agent")
    return agent


def describe(agent: Agent, spec: str) -> Json:
    path = source_file(spec)
    return {
        "spec": public_name(spec),
        "name": safe_text(str(agent.name), 60),
        "version": safe_text(str(agent.version), 40),
        "params": {safe_text(str(k), 40): safe_text(v, 80) for k, v in list(dict(agent.params).items())[:40]},
        "source_sha256": hashlib.sha256(path.read_bytes()).hexdigest() if path else None,
    }

"""The child process that holds one agent. It speaks one JSON object per line.

This separation gives the harness hard deadlines and survives crashes. It is NOT a sandbox: the agent runs
with your permissions, so only run code you trust. A guard refuses network connections made from Python,
which stops an agent from reaching a real service by accident; code that wants around it can get around it.
"""

from __future__ import annotations

import ipaddress
import json
import os
import sys
import threading
import time
import traceback
from pathlib import Path
from typing import Any

from .loader import AgentLoadError, describe, load, source_file
from .protocol import HIDDEN, MAX_OUTPUT_BYTES, Agent, Json, Observation, RunInfo, safe_text, to_wire


class NetworkBlocked(PermissionError):
    pass


def _local(address: Any) -> bool:
    host = address[0] if isinstance(address, tuple) else address
    if not isinstance(address, tuple) and not isinstance(address, str | None):
        return True  # a Unix socket path given as bytes
    if isinstance(host, bytes):
        host = host.decode("ascii", "replace")
    if isinstance(address, str) and address.startswith("/"):
        return True
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def network_guard(allow_loopback: bool, seen: list[str]) -> Any:
    def hook(event: str, args: tuple) -> None:
        if event in ("socket.connect", "socket.bind", "socket.sendto", "socket.sendmsg"):
            address = args[1]
        elif event in ("socket.getaddrinfo", "socket.gethostbyname", "socket.gethostbyaddr", "socket.getnameinfo"):
            address = args[0]
        else:
            return
        if address is None or (allow_loopback and _local(address)):
            return
        seen.append(event)
        raise NetworkBlocked(f"OrderAnvil blocked {event}: agents run offline")

    return hook


def _rss_bytes() -> int | None:
    try:
        import resource
    except ImportError:  # Windows
        return None
    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return peak if sys.platform == "darwin" else peak * 1024


def _exit_with_parent(parent: int) -> None:
    while True:
        time.sleep(0.5)
        if os.getppid() != parent:
            os._exit(0)


def _crash(e: BaseException) -> Json:
    frames = traceback.extract_tb(e.__traceback__)
    where = f"{Path(frames[-1].filename).name}:{frames[-1].lineno}" if frames else "?"
    return {"crash": f"{type(e).__name__}: {safe_text(str(e))}", "where": where}


def _decide(agent: Agent, msg: Json) -> Json:
    return to_wire(agent.decide(Observation.from_json(msg["obs"])))


def main(start: Any = RunInfo.from_json, decide: Any = _decide) -> None:
    """`start` reads the start message and `decide` answers one observation. The research protocol brings its own."""
    config = json.loads(sys.argv[1])
    # Keep the pipe private, so that a print() in the agent can't corrupt it.
    wire_out, wire_in = os.fdopen(os.dup(1), "wb"), os.fdopen(os.dup(0), "rb")
    os.dup2(2, 1)
    null = os.open(os.devnull, os.O_RDONLY)
    os.dup2(null, 0)
    os.close(null)
    if hasattr(os, "getppid"):
        threading.Thread(target=_exit_with_parent, args=(os.getppid(),), daemon=True).start()
    blocked: list[str] = []
    question = "ready"

    def reply(msg: Json) -> None:
        extra = {"id": question, "blocked": len(blocked), "rss": _rss_bytes()}
        msg.update(extra)
        blocked.clear()
        try:
            data = json.dumps(msg, allow_nan=False).encode()
        except (TypeError, ValueError, RecursionError) as e:
            data = json.dumps({"bad": f"not plain JSON: {e}"[:200], **extra}).encode()
        if len(data) > 8 * MAX_OUTPUT_BYTES:
            data = json.dumps({"bad": "output too large", **extra}).encode()
        wire_out.write(data + b"\n")
        wire_out.flush()

    sys.addaudithook(network_guard(config["allow_loopback"], blocked))
    try:
        path = source_file(config["spec"])
        # Folders of this computer don't belong in a report, and would make equal runs look different.
        # Only whole absolute paths: a short relative name such as "bots" may be an ordinary word in a text.
        folders = {str(p) for p in (path.parent, path.resolve().parent) if p.is_absolute() and len(p.parts) > 2} if path else set()
        HIDDEN[:] = sorted(folders, key=len, reverse=True)
        agent = load(config["spec"])
        about = describe(agent, config["spec"])
    except AgentLoadError as e:
        reply({"load_error": str(e)})
        return
    except BaseException as e:
        reply({"load_error": f"{(c := _crash(e))['crash']} at {c['where']}"})
        return
    reply({"ready": about})
    for line in wire_in:
        msg = json.loads(line)
        question = msg["id"]
        try:
            if msg["op"] == "start":
                agent.on_start(start(msg["info"]))
                reply({"ok": True})
            else:
                reply(decide(agent, msg))
        except BaseException as e:  # including SystemExit: the harness must learn why
            reply(_crash(e))
            return


if __name__ == "__main__":
    main()

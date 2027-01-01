"""The harness side of an agent: a child process with hard deadlines, or an object in this process."""

from __future__ import annotations

import contextlib
import json
import os
import queue
import re
import secrets
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Protocol

from .loader import AgentLoadError
from .protocol import MAX_OUTPUT_BYTES, Agent, Json, Observation, RunInfo, safe_text, to_wire
from .schema import errors

LOG_BYTES = 64 * 1024
MAX_LINE = 16 * MAX_OUTPUT_BYTES  # the worker itself never sends more than half of this
_SECRET_NAME = re.compile(r"key|token|secret|passw|credential|auth", re.I)
_DESCRIPTION = {
    "type": "object",
    "required": ["spec", "name", "version", "params", "source_sha256"],
    "additionalProperties": False,
    "properties": {"spec": {"type": "string"}, "name": {"type": "string"}, "version": {"type": "string"},
                   "params": {"type": "object"}, "source_sha256": {"type": ["string", "null"]}},
}  # fmt: skip


class AgentFailure(Exception):
    """kind is CRASH, TIMEOUT or MEMORY. The agent is gone afterwards; `start` brings up a fresh one."""

    def __init__(self, kind: str, detail: str) -> None:
        super().__init__(f"{kind}: {detail}")
        self.kind, self.detail = kind, detail


class Host(Protocol):
    about: Json
    rss: int | None
    log: bytes

    def take_blocked(self) -> int: ...
    def start(self, info: Json) -> None: ...
    def decide(self, obs: Json) -> tuple[Json, float]: ...
    def close(self) -> None: ...


class ProcessHost:
    worker = "orderanvil.worker"  # the module that runs in the agent's process

    def __init__(self, spec: str, timeout_s: float = 5.0, max_rss_mb: int = 1024, allow_loopback: bool = False) -> None:
        self.spec, self.timeout, self.max_rss = spec, timeout_s, max_rss_mb * 1024 * 1024
        self.allow_loopback = allow_loopback
        self.about: Json = {}
        self.rss: int | None = None
        self.log = b""
        self.blocked = 0
        self._p: subprocess.Popen[bytes] | None = None
        self._spawn()

    def _spawn(self) -> None:
        boot = "import json,sys; sys.path[:0]=json.loads(sys.argv.pop(1)); " + f"from {self.worker} import main; main()"
        root = str(Path(__file__).resolve().parent.parent)
        env = {k: v for k, v in os.environ.items() if not _SECRET_NAME.search(k)}
        env.update(PYTHONHASHSEED="0", PYTHONDONTWRITEBYTECODE="1", PYTHONIOENCODING="utf-8")
        config = json.dumps({"spec": self.spec, "allow_loopback": self.allow_loopback})
        self._p = subprocess.Popen(  # noqa: S603 - our own interpreter and module, no shell
            [sys.executable, "-u", "-c", boot, json.dumps([root]), config],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env, start_new_session=True,
        )  # fmt: skip
        self._q: queue.Queue[bytes] = queue.Queue(maxsize=4)
        self._out: queue.Queue[bytes] = queue.Queue()
        self._over = threading.Event()
        self._id = "ready"
        self._threads = [
            (threading.Thread(target=self._read, args=(self._p.stdout, self._q, self._over), daemon=True), self._p.stdout),
            (threading.Thread(target=self._read_log, args=(self._p.stderr,), daemon=True), self._p.stderr),
            (threading.Thread(target=self._write, args=(self._p.stdin, self._out, self._over), daemon=True), self._p.stdin),
        ]
        for thread, _ in self._threads:
            thread.start()
        first = self._receive(max(self.timeout, 20.0))  # importing an agent's libraries may take a while
        if "load_error" in first:
            self.close()
            raise AgentLoadError(safe_text(first["load_error"], 400))
        if errors(first.get("ready"), _DESCRIPTION):
            self.close()
            raise AgentLoadError("the agent process answered with something unexpected")
        self.about = first["ready"]

    @staticmethod
    def _read(pipe: Any, q: queue.Queue[bytes], over: threading.Event) -> None:
        line = b"?"
        while line and not over.is_set():
            line = b""
            with contextlib.suppress(ValueError, OSError):
                line = pipe.readline(MAX_LINE)
            while not over.is_set():
                try:
                    q.put(line, timeout=0.2)
                    break
                except queue.Full:  # a flood waits in the pipe, not in our memory
                    continue

    @staticmethod
    def _write(pipe: Any, q: queue.Queue[bytes], over: threading.Event) -> None:
        """In a thread, because an agent that never reads would block us forever."""
        while not over.is_set():
            try:
                data = q.get(timeout=0.2)
            except queue.Empty:
                continue
            with contextlib.suppress(ValueError, OSError):  # a dead agent shows up when we wait for its answer
                pipe.write(data)
                pipe.flush()

    def _read_log(self, pipe: Any) -> None:
        with contextlib.suppress(ValueError, OSError):
            while chunk := pipe.read1(4096):  # keep draining, or a chatty agent would block
                self.log = (self.log + chunk)[-LOG_BYTES:]

    def _receive(self, timeout: float) -> Json:
        try:
            line = self._q.get(timeout=timeout)
        except queue.Empty:
            self.close()
            raise AgentFailure("TIMEOUT", f"no answer within {timeout:g} s of real time") from None
        if not line:
            how = "closed its connection to the harness"
            if self._p:
                with contextlib.suppress(subprocess.TimeoutExpired):
                    how = f"ended with exit code {self._p.wait(2)}"
            self.close()
            raise AgentFailure("CRASH", f"the agent process {how}")
        try:
            msg = json.loads(line)
            if not isinstance(msg, dict) or msg.get("id") != self._id:
                raise ValueError
            rss, blocked = msg.get("rss"), msg.get("blocked", 0)
            if type(blocked) is not int or not (rss is None or type(rss) is int):
                raise ValueError
        except (ValueError, RecursionError):
            self.close()
            raise AgentFailure("CRASH", "something other than the worker wrote to the connection to the harness") from None
        self.blocked += max(0, blocked)
        if rss is not None:
            self.rss = max(self.rss or 0, rss)
        if "crash" in msg:
            self.close()
            raise AgentFailure("CRASH", f"{msg['crash']} at {msg.get('where', '?')}")
        if rss is not None and rss > self.max_rss:
            self.close()
            raise AgentFailure("MEMORY", f"{rss // 1048576} MB used, limit {self.max_rss // 1048576} MB")
        return msg

    def _send(self, msg: Json) -> None:
        if self._p is None or self._p.stdin is None:
            raise AgentFailure("CRASH", "the agent process isn't running")
        self._id = secrets.token_hex(8)  # an answer must name its question, so none can be prepared in advance
        self._out.put(json.dumps({**msg, "id": self._id}).encode() + b"\n")

    def take_blocked(self) -> int:
        n, self.blocked = self.blocked, 0
        return n

    def start(self, info: Json) -> None:
        if self._p is None:
            try:
                self._spawn()
            except AgentLoadError as e:
                raise AgentFailure("CRASH", f"could not restart: {e}") from None
        self._send({"op": "start", "info": info})
        self._receive(self.timeout)

    def decide(self, obs: Json) -> tuple[Json, float]:
        t = time.perf_counter()
        self._send({"op": "decide", "obs": obs})
        out = self._receive(self.timeout)
        return out, time.perf_counter() - t

    def close(self) -> None:
        p, self._p = self._p, None
        if p is None:
            return
        with contextlib.suppress(OSError):
            if hasattr(os, "killpg"):
                os.killpg(p.pid, signal.SIGKILL)  # the agent's own group, so its children go too
            else:
                p.kill()
        self._over.set()
        self._out.put(b"")  # wakes the writer
        with contextlib.suppress(subprocess.TimeoutExpired):
            p.wait(5)
        for thread, pipe in self._threads:
            thread.join(1)
            if pipe and not thread.is_alive():  # closing a pipe that a thread still waits on would block us
                with contextlib.suppress(OSError):
                    pipe.close()


class InlineHost:
    """For an Agent object given to the SDK. No hard deadline, no restart in a clean process, no network guard."""

    def __init__(self, agent: Agent, timeout_s: float = 5.0) -> None:
        self.agent, self.timeout = agent, timeout_s
        self.rss: int | None = None
        self.log = b""
        self.about: Json = {
            "spec": f"object:{type(agent).__name__}", "name": safe_text(str(agent.name), 60),
            "version": safe_text(str(agent.version), 40),
            "params": {safe_text(str(k), 40): safe_text(v, 80) for k, v in list(dict(agent.params).items())[:40]},
            "source_sha256": None,
        }  # fmt: skip

    def take_blocked(self) -> int:
        return 0

    def start(self, info: Json) -> None:
        self._guard(lambda: self.agent.on_start(RunInfo.from_json(info)))

    def _guard(self, fn: Any) -> Any:
        try:
            return fn()
        except (Exception, SystemExit) as e:
            raise AgentFailure("CRASH", f"{type(e).__name__}: {safe_text(str(e))}") from None

    def decide(self, obs: Json) -> tuple[Json, float]:
        t = time.perf_counter()
        seen = Observation.from_json(json.loads(json.dumps(obs)))
        out = self._guard(lambda: to_wire(self.agent.decide(seen)))
        took = time.perf_counter() - t
        if took > self.timeout:
            raise AgentFailure("TIMEOUT", f"answered after {took:.1f} s of real time, limit {self.timeout:g} s")
        try:
            return json.loads(json.dumps(out, allow_nan=False)), took
        except (TypeError, ValueError, RecursionError) as e:
            return {"bad": f"not plain JSON: {e}"[:200]}, took

    def close(self) -> None:
        pass

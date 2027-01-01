from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from .. import schema
from ..protocol import Agent, Decision, Json, Observation

_LINE: Json = {
    "type": "object",
    "additionalProperties": False,
    "required": ["text"],
    "properties": {
        "text": {"type": "string", "maxLength": 65536},
        "latency_ms": {"type": "integer", "minimum": 0, "maximum": 3_600_000},
        "usage": {"type": "object"},
    },
}
MAX_LINES, MAX_BYTES = 100_000, 50_000_000


class Recorded(Agent):
    """Plays back model answers that you recorded earlier, one per observation. It calls no model.

    One JSON object per line: {"text": "<raw model output>", "latency_ms": 900, "usage": {...}}.
    When the recording ends, the agent holds.
    """

    name, version = "recorded", "1"

    def __init__(self, lines: Sequence[Json]) -> None:
        self.lines = list(lines)

    @property
    def params(self) -> Mapping[str, Any]:
        return {"answers": len(self.lines)}

    @classmethod
    def from_file(cls, path: Path) -> Recorded:
        if path.stat().st_size > MAX_BYTES:
            raise ValueError(f"over {MAX_BYTES} bytes")
        lines = []
        for i, line in enumerate(path.read_text("utf-8").splitlines(), 1):
            if not line.strip():
                continue
            try:
                value = schema.strict_loads(line)
            except ValueError as e:
                raise ValueError(f"line {i}: {e}") from None
            found = schema.errors(value, _LINE)
            if found:
                raise ValueError(f"line {i}: {found[0]}")
            lines.append(value)
        if not lines or len(lines) > MAX_LINES:
            raise ValueError(f"needs 1 to {MAX_LINES} answers, has {len(lines)}")
        return cls(lines)

    def decide(self, obs: Observation) -> Decision:
        if obs.number > len(self.lines):
            return Decision(text=json.dumps({"actions": [], "reason_code": "RECORDING_ENDED"}))
        return Decision(**self.lines[obs.number - 1])

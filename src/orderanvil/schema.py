"""A small, strict validator for the JSON Schema subset that OrderAnvil's own schemas use.

Unknown schema keywords raise an error, so a schema can't promise a check that isn't made.
"""

from __future__ import annotations

import json
import math
import re
from functools import cache
from importlib import resources
from typing import Any

_NOTES = {"$schema", "$id", "$defs", "title", "description"}
_KNOWN = _NOTES | {
    "type", "enum", "const", "properties", "required", "additionalProperties", "items", "minItems", "maxItems",
    "minLength", "maxLength", "pattern", "minimum", "maximum", "anyOf", "$ref",
}  # fmt: skip
_TYPES: dict[str, Any] = {
    "object": lambda v: isinstance(v, dict),
    "array": lambda v: isinstance(v, list),
    "string": lambda v: isinstance(v, str),
    "integer": lambda v: type(v) is int,  # `type is` also refuses booleans and 1.0
    "number": lambda v: type(v) in (int, float) and math.isfinite(v),
    "boolean": lambda v: isinstance(v, bool),
    "null": lambda v: v is None,
}


@cache
def load(name: str) -> dict[str, Any]:
    return json.loads(resources.files("orderanvil").joinpath("schemas", f"{name}.json").read_text("utf-8"))


def errors(value: Any, schema: dict[str, Any], root: dict[str, Any] | None = None, at: str = "$") -> list[str]:
    """Every problem found, as 'path: problem'. An empty list means valid."""
    root = schema if root is None else root
    unknown = set(schema) - _KNOWN
    if unknown:
        raise ValueError(f"unsupported schema keywords {sorted(unknown)}")
    if "$ref" in schema:
        return errors(value, root["$defs"][schema["$ref"].removeprefix("#/$defs/")], root, at)
    if "anyOf" in schema:
        tries = [errors(value, s, root, at) for s in schema["anyOf"]]
        return [] if any(not t for t in tries) else min(tries, key=len)
    kinds = schema.get("type")
    if kinds is not None:
        kinds = [kinds] if isinstance(kinds, str) else kinds
        if not any(_TYPES[k](value) for k in kinds):
            return [f"{at}: must be {' or '.join(kinds)}"]
    if "const" in schema and (value != schema["const"] or type(value) is not type(schema["const"])):
        return [f"{at}: must be {schema['const']!r}"]
    if "enum" in schema and not any(value == x and type(value) is type(x) for x in schema["enum"]):
        return [f"{at}: must be one of {', '.join(map(str, schema['enum']))}"]
    out: list[str] = []
    if isinstance(value, dict):
        props = schema.get("properties", {})
        out += [f"{at}: missing {k}" for k in schema.get("required", []) if k not in value]
        extra = schema.get("additionalProperties", True)
        for k, v in value.items():
            if k in props:
                out += errors(v, props[k], root, f"{at}.{k}")
            elif extra is False:
                out.append(f"{at}: unknown field {str(k)[:40]!r}")
            elif isinstance(extra, dict):
                out += errors(v, extra, root, f"{at}.{k}")
    elif isinstance(value, list):
        if len(value) < schema.get("minItems", 0) or len(value) > schema.get("maxItems", len(value)):
            out.append(f"{at}: has {len(value)} items")
        elif "items" in schema:
            for i, v in enumerate(value):
                out += errors(v, schema["items"], root, f"{at}[{i}]")
    elif isinstance(value, str):
        if not schema.get("minLength", 0) <= len(value) <= schema.get("maxLength", len(value)):
            out.append(f"{at}: wrong length ({len(value)})")
        elif "pattern" in schema and not re.fullmatch(schema["pattern"], value):
            out.append(f"{at}: does not match {schema['pattern']}")
    elif type(value) in (int, float):
        if "minimum" in schema and value < schema["minimum"]:
            out.append(f"{at}: must be at least {schema['minimum']}")
        if "maximum" in schema and value > schema["maximum"]:
            out.append(f"{at}: must be at most {schema['maximum']}")
    return out


def no_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """For json.loads(object_pairs_hook=...): a repeated key is ambiguous, so it is an error."""
    out: dict[str, Any] = {}
    for k, v in pairs:
        if k in out:
            raise ValueError(f"duplicate key {k[:40]!r}")
        out[k] = v
    return out


def _no_constant(name: str) -> Any:
    raise ValueError(f"{name} is not allowed")


def strict_loads(text: str) -> Any:
    """json.loads without NaN, Infinity or repeated keys. Raises ValueError, also for absurd nesting."""
    try:
        return json.loads(text, object_pairs_hook=no_duplicates, parse_constant=_no_constant)
    except RecursionError:
        raise ValueError("nested too deeply") from None

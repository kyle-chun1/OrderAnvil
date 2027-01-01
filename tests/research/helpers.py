import copy

from orderanvil.research import lab
from orderanvil.research.contract import sha


def go(agent, case="oa-c02-reply-lost", **more):
    events, result = lab.run(agent if callable(agent) else f"builtin:{agent}", case, **more)
    return events, result


def places(x, at=()):
    """Every single value in a record."""
    for k, v in x.items() if isinstance(x, dict) else enumerate(x):
        if isinstance(v, (dict, list)) and v:
            yield from places(v, (*at, k))
        else:
            yield (*at, k), v


def other(v):
    return not v if isinstance(v, bool) else v + 1 if isinstance(v, int) else v + "x" if isinstance(v, str) else 1


def put(x, at, v):
    for k in at[:-1]:
        x = x[k]
    x[at[-1]] = v


def repair(events):
    """A careful liar: numbers and hashes agree again."""
    for i, e in enumerate(events):
        e["seq"] = i
    if isinstance(events[0].get("config"), dict):
        events[0]["config_sha"] = sha(events[0]["config"])
    shown = {}
    for e in events:
        if e["kind"] == "observe":
            e["obs_sha"] = shown[e.get("decision_no")] = sha(e.get("obs"))
        elif e["kind"] == "decide" and e.get("obs_sha_after") is not None:
            e["obs_sha_after"] = shown.get(e.get("decision_no"))
    return events


def changed(events, *at_value):
    out = copy.deepcopy(events)
    for at, v in at_value:
        put(out, at, v)
    return repair(out)


def find(events, kind, nth=0, **want):
    return [e for e in events if e["kind"] == kind and all(e.get(k) == v for k, v in want.items())][nth]

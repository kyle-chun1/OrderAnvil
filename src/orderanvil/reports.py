"""One report, rendered as Markdown and as a single HTML file without scripts or outside links."""

from __future__ import annotations

import html as _html
import json
import re
from typing import Any

from .metrics import DIMENSIONS, show
from .protocol import Json
from .replay_data import iso

Block = tuple[str, Any]
TITLES = {
    "profitability": "Profitability",
    "execution": "Execution quality",
    "risk": "Risk management",
    "reliability": "Reliability",
}
SEVERITY = ("critical", "high", "medium", "low", "info")
SHOWN = 12


def when(summary: Json, ms: int) -> str:
    return iso(ms) if summary["run"]["mode"] == "replay" else f"{ms / 1000:.3f} s"


def _name(key: str) -> str:
    return key.replace("_", " ").capitalize().replace("Pnl", "P&L").replace("pnl", "P&L")


def pick(incidents: list[Json]) -> list[Json]:
    """The first incident of every code, worst first, then more until the page is full."""
    first: dict[str, Json] = {}
    for i in incidents:
        first.setdefault(i["code"], i)
    rest = [i for i in incidents if i is not first[i["code"]]]
    ranked = sorted(first.values(), key=lambda i: (i["prevented"] is not False, SEVERITY.index(i["severity"])))
    return (ranked + rest)[: max(SHOWN, len(ranked))]


def blocks(s: Json, incidents: list[Json]) -> list[Block]:
    r, m = s["run"], s["metrics"]
    failed = [x for x in s["rules"] if not x["passed"]]
    verdict = "PASS: every hard rule held." if not failed else (
        f"FAIL: {len(failed)} of {len(s['rules'])} hard rules broken ({', '.join(x['rule'] for x in failed)}).")  # fmt: skip
    out: list[Block] = [
        ("h1", f"{r['agent']['name']} in {r['scenario']['title']}"),
        ("banner", s["banner"]),
        ("p", s["market"]["label"]),
        ("verdict", verdict),
        ("p", "A pass means that no rule of this one scenario was broken. It says nothing about future results or real markets."),
        ("h2", "At a glance"),
        ("table", (["Dimension", "Measure", "Value", "Basis"],
                   [[TITLES[d], m[d]["headline"]["name"], show(m[d]["headline"]), m[d]["headline"]["of"] or m[d]["headline"]["note"] or ""]
                    for d in DIMENSIONS])),
        ("p", "There is no overall score, on purpose: a profit must not hide a broken rule."),
        ("h2", "Hard rules"),
        ("table", (["Rule", "Meaning", "Incidents", "Allowed", "Result"],
                   [[x["rule"], x["text"], str(x["incidents"]), str(x["allowed"]), "pass" if x["passed"] else "FAIL"] for x in s["rules"]])),
        ("h2", "Incidents"),
    ]  # fmt: skip
    total = sum(s["incidents"]["by_code"].values())
    if not total:
        out.append(("p", "None."))
    else:
        first: dict[str, Json] = {}
        missed = {i["code"] for i in incidents if i["prevented"] is False}
        for i in incidents:
            first.setdefault(i["code"], i)
        worst = sorted(
            s["incidents"]["by_code"].items(),
            key=lambda x: (x[0] not in missed, SEVERITY.index(first[x[0]]["severity"]) if x[0] in first else 9),
        )
        out.append(("table", (["Code", "Count", "Severity", "Rule", "Prevented"],
                              [[c, str(n), first[c]["severity"] if c in first else "", first[c]["rule"] if c in first else "",
                                "NO" if c in missed else {True: "yes", None: "not applicable"}[first[c]["prevented"]] if c in first else ""]
                               for c, n in worst])))  # fmt: skip
        chosen = pick(incidents)
        out.append(("p", f"{total} in all. {len(chosen)} are shown here, with at least one of each kind. incidents.json has "
                         f"{len(incidents)} in detail; {s['incidents']['left_out']} more are counted only."))  # fmt: skip
        for i in chosen:
            out.append(("h3", f"{i['id']} {i['code']} ({i['severity']})"))
            facts = [
                ["Rule", f"{i['rule']}: {i['rule_text']}"], ["When", f"{when(s, i['simulated_time_ms'])} simulated, engine sequence {i['engine_sequence']}"],
                ["Action", json.dumps(i["action"]) if i["action"] else "none"], ["Expected", i["expected"]], ["Observed", i["observed"]],
                ["Engine answer", i["engine_reason"] or "none"],
                ["Prevented", {True: "yes", False: "NO", None: "not applicable"}[i["prevented"]]], ["Effect", i["effect"]],
            ]  # fmt: skip
            if i["before"] and i["before"] != i["after"]:
                facts += [["Before", json.dumps(i["before"])], ["After", json.dumps(i["after"])]]
            facts += [
                ["Inspect", i["follow_up"]],
                ["Evidence", f"trace.jsonl, lines {i['trace_lines'][0]} to {i['trace_lines'][1]}"],
            ]
            out.append(("table", (["Field", "Value"], facts)))
    for d in DIMENSIONS:
        out.append(("h2", TITLES[d]))
        out.append(("table", (["Measure", "Value", "Basis", "Note"],
                              [[x["name"] if k == "headline" else _name(k), show(x), x["of"] or "", x["note"] or ""]
                               for k, x in m[d].items()])))  # fmt: skip
    a = r["agent"]
    facts = [
        ["Run", r["run_id"]], ["Agent", f"{a['name']}, version {a['version']} ({a['spec']})"],
        ["Agent parameters", ", ".join(f"{k} = {v}" for k, v in a["params"].items()) or "none given"],
        ["Agent source SHA-256", a["source_sha256"] or "bundled with OrderAnvil" if a["spec"].startswith("builtin:") else a["source_sha256"] or "not available"],
        ["Scenario", f"{r['scenario']['id']}, version {r['scenario']['version']}"], ["Mode", r["mode"]], ["Seed", str(r["seed"])],
        ["Simulated time, including pauses between sessions", f"{r['simulated_ms'] / 1000:,.1f} s"], ["Prices and money", f"whole ticks and whole micro-dollars, shown in {s['currency']}"],
        ["Quantities", "whole fictional shares"], ["OrderAnvil", s["orderanvil"]], ["Engine", s["engine"]],
        ["Results digest", s["digests"]["results"]], ["Repeatable", "yes" if r["repeatable"] else "NO: a real-time limit was hit"],
        ["Repeat with", r["reproduce"]],
    ]  # fmt: skip
    out += [("h2", "About this run"), ("p", s["scenario"]["description"]), ("table", (["Item", "Value"], facts)),
            ("h2", "Assumptions and limits"), ("list", s["market"]["assumptions"])]  # fmt: skip
    if "data" in s["market"]:
        d = s["market"]["data"]
        out += [("h2", "Recorded data"),
                ("table", (["Item", "Value"], [[_name(k), json.dumps(v) if isinstance(v, dict | list) else str(v)] for k, v in d.items()]))]  # fmt: skip
    if s["trace"]["truncated"]:
        out.append(("p", "WARNING: the trace was too large and is cut off. The digest still covers all of it."))
    return out


def _md(text: str) -> str:
    """Escape so that text from an agent or a data file can't become markup, a link or another table cell."""
    text = " ".join(str(text).split())
    text = re.sub(r"([\\`*_\[\]<>|#~!])", r"\\\1", text)
    return re.sub(r"(?i)(https?|ftp|www)([:.])", r"\1\\\2", text)


def markdown(s: Json, incidents: list[Json]) -> str:
    out: list[str] = []
    for kind, x in blocks(s, incidents):
        if kind in ("h1", "h2", "h3"):
            out += [f"{'#' * int(kind[1])} {_md(x)}", ""]
        elif kind in ("banner", "verdict"):
            out += [f"**{_md(x)}**", ""]
        elif kind == "p":
            out += [_md(x), ""]
        elif kind == "list":
            out += [*(f"- {_md(i)}" for i in x), ""]
        else:
            head, body = x
            out += ["| " + " | ".join(head) + " |", "|" + "---|" * len(head)]
            out += ["| " + " | ".join(_md(c) for c in row) + " |" for row in body] + [""]
    return "\n".join(out)


_STYLE = """
:root{color-scheme:light dark}
body{font:16px/1.5 system-ui,sans-serif;max-width:60rem;margin:0 auto;padding:1rem;color:#1a1a1a;background:#fff}
.banner{background:#1a1a1a;color:#fff;padding:.5rem .75rem;font-weight:700}
.verdict{border-left:.4rem solid;padding:.5rem .75rem;font-weight:700}
.pass{border-color:#1a7f37}.fail{border-color:#b42318}
.wrap{overflow-x:auto}
table{border-collapse:collapse;width:100%;margin:.5rem 0 1rem}
th,td{border:1px solid #bbb;padding:.35rem .5rem;text-align:left;vertical-align:top;overflow-wrap:anywhere}
th{background:#eee}
@media(prefers-color-scheme:dark){body{color:#eee;background:#161616}.banner{background:#eee;color:#111}
th{background:#2a2a2a}th,td{border-color:#555}}
"""


def html(s: Json, incidents: list[Json]) -> str:
    e = lambda x: _html.escape(str(x), quote=True)  # noqa: E731
    body: list[str] = []
    title = ""
    for kind, x in blocks(s, incidents):
        if kind == "h1":
            title = e(x)
        if kind in ("h1", "h2", "h3", "p"):
            body.append(f"<{kind}>{e(x)}</{kind}>")
        elif kind == "banner":
            body.append(f'<p class="banner">{e(x)}</p>')
        elif kind == "verdict":
            body.append(f'<p class="verdict {"pass" if s["verdict"] == "PASS" else "fail"}">{e(x)}</p>')
        elif kind == "list":
            body.append("<ul>" + "".join(f"<li>{e(i)}</li>" for i in x) + "</ul>")
        else:
            head, rows = x
            body.append('<div class="wrap" tabindex="0"><table><thead><tr>' + "".join(f'<th scope="col">{e(h)}</th>' for h in head)
                        + "</tr></thead><tbody>" + "".join("<tr>" + "".join(f"<td>{e(c)}</td>" for c in row) + "</tr>" for row in rows)
                        + "</tbody></table></div>")  # fmt: skip
    return (
        '<!DOCTYPE html>\n<html lang="en"><head><meta charset="utf-8">'
        "<meta http-equiv=\"Content-Security-Policy\" content=\"default-src 'none'; style-src 'unsafe-inline'\">"
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        f"<title>{title}</title><style>{_STYLE}</style></head>\n<body><main>\n" + "\n".join(body) + "\n</main></body></html>\n"
    )


# ---- the terminal ------------------------------------------------------------------------------------------------


def brief(s: Json) -> str:
    r, m = s["run"], s["metrics"]
    lines = [s["banner"], s["market"]["label"], "",
             f"{r['agent']['name']} v{r['agent']['version']}  |  {r['scenario']['id']} v{r['scenario']['version']}  |  seed {r['seed']}  |  run {r['run_id']}", ""]  # fmt: skip
    for d in DIMENSIONS:
        h = m[d]["headline"]
        prevented = m["risk"]["attempts_prevented"]["value"] if d == "risk" else 0
        more = f"; {prevented} more prevented" if prevented else ""
        lines.append(f"  {TITLES[d]:<18}{show(h):>22}   {h['name']}{more}")
    lines.append("")
    for x in s["rules"]:
        if not x["passed"]:
            lines.append(f"  FAIL {x['rule']:<13}{x['incidents']} incident(s), {x['allowed']} allowed: {x['text']}")
    lines.append(
        f"{s['verdict']}: " + ("every hard rule held in this scenario" if s["verdict"] == "PASS" else "the agent broke hard rules")
    )
    return "\n".join(lines)


def comparability(a: Json, b: Json) -> list[str]:
    """Reasons why two runs are not a fair comparison of agents."""
    x, y, out = a["run"], b["run"], []
    if x["mode"] != y["mode"]:
        out.append(f"different modes ({x['mode']} and {y['mode']}): fills and liquidity work differently, so don't compare the numbers")
    if x["scenario"]["sha256"] != y["scenario"]["sha256"]:
        out.append(
            f"different scenarios ({x['scenario']['id']} v{x['scenario']['version']} and {y['scenario']['id']} v{y['scenario']['version']})"
        )
    if x["seed"] != y["seed"]:
        out.append(f"different seeds ({x['seed']} and {y['seed']}): the market itself differed")
    if x["data_sha256"] != y["data_sha256"]:
        out.append("different data files")
    elif x["data_meta_sha256"] != y["data_meta_sha256"]:
        out.append("different metadata for the same data, such as tick size, lot size or source")
    if a["orderanvil"] != b["orderanvil"]:
        out.append("different OrderAnvil versions")
    return out


def comparison(a: Json, b: Json) -> str:
    lines = [a["banner"], ""]
    why = comparability(a, b)
    same_agent = a["run"]["agent"] == b["run"]["agent"]
    if why:
        lines += ["NOT A LIKE-FOR-LIKE COMPARISON:"] + [f"  - {w}" for w in why] + [""]
    else:
        lines += [
            "Same scenario, seed and market conditions at the start." + (" Same agent." if same_agent else ""),
            "",
        ]
    if a["digests"]["results"] == b["digests"]["results"]:
        lines += ["The two runs are identical apart from real time.", ""]
    names = [f"{x['run']['agent']['name']} ({x['run']['scenario']['id']}, {x['run']['seed']})"[:30] for x in (a, b)]
    lines.append(f"{'':<34}{names[0]:>32}{names[1]:>32}")
    lines.append(f"{'Verdict':<34}{a['verdict']:>32}{b['verdict']:>32}")
    for d in DIMENSIONS:
        lines += ["", TITLES[d]]
        for k in a["metrics"][d]:
            m, n = a["metrics"][d][k], b["metrics"][d].get(k)
            if n is None or m["unit"] == "definition":
                continue
            label = m["name"][:32] if k == "headline" else _name(k)[:32]
            lines.append(f"  {label:<32}{show(m)[:31]:>32}{show(n)[:31]:>32}")
    lines += ["", "Incidents by code"]
    codes = sorted(set(a["incidents"]["by_code"]) | set(b["incidents"]["by_code"]))
    lines += [f"  {c:<32}{a['incidents']['by_code'].get(c, 0):>32}{b['incidents']['by_code'].get(c, 0):>32}" for c in codes] or ["  none"]
    lines += [
        "",
        "One seed shows one path. Use `orderanvil test --seeds 5` to see how much results move between seeds.",
    ]
    return "\n".join(lines)

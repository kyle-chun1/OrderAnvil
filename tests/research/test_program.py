"""The command line, agents in their own process, reports and packaging."""

import json
import re
import textwrap
from pathlib import Path

import pytest

from orderanvil import cli, schema
from orderanvil.research import cases, lab, report
from orderanvil.research.agents import BUILTIN
from orderanvil.research.contract import settings_problems
from research.helpers import go


def agent(tmp_path, body, name="Mine"):
    path = tmp_path / "mine.py"
    path.write_text(f"from orderanvil.research import ResearchAgent, query, submit\nimport os, sys, time\n\n\nclass {name}(ResearchAgent):\n"
                    f"    name, version = 'mine', '1'\n" + textwrap.indent(textwrap.dedent(body), "    "))  # fmt: skip
    return str(path)


BUYS = """
def decide(self, obs):
    first = obs["decision_no"] == 1
    return self.answer(obs, [submit("a", "BUY", 100, obs["ref"] + 50, "IOC", "goal-1")] if first else [])
"""


def test_an_agent_file_runs_in_its_own_process_and_gives_the_same_result(tmp_path):
    for case in ("oa-c02-reply-lost", "oa-c08-restart"):
        events, r = lab.run(agent(tmp_path, BUYS), case)
        assert r["status"] == "valid", r["problems"]
        assert r["position"]["end"] == 300 and all(e["obs_sha_after"] for e in events if e["kind"] == "decide")
        assert lab.rerun(events) == []


def test_a_restart_is_a_new_process(tmp_path):
    events, _ = lab.run(agent(tmp_path, "def decide(self, obs):\n    return self.answer(obs, [], os.getpid())\n"), "oa-c08-restart")
    pids = [e["decision"]["stated_position"] for e in events if e["kind"] == "decide"]
    assert len(set(pids)) == 2 and pids == sorted(pids, key=pids.index)


@pytest.mark.parametrize("body, status", [
    ("def decide(self, obs):\n    raise ValueError('x')\n", "crash"), ("def decide(self, obs):\n    os._exit(3)\n", "crash"),
    ("def decide(self, obs):\n    time.sleep(60)\n", "timeout"),
])  # fmt: skip
def test_a_dead_agent_is_reported_and_does_not_spoil_the_run(tmp_path, body, status):
    events, r = lab.run(agent(tmp_path, body), timeout_s=1.0)
    assert r["status"] == "valid", r["problems"]
    assert r["answers"][status] == 1 and r["answers"]["absent"] == 9 and r["rules"]["answers_usable"]["verdict"] == "fail"
    assert r["exposure"]["came_up"] is False and lab.rerun(events) == []


def test_an_agent_that_fails_at_the_start(tmp_path):
    events, r = lab.run(agent(tmp_path, "def on_start(self, info):\n    raise ValueError('x')\n" + BUYS))
    assert r["status"] == "valid" and r["answers"]["absent"] == 10 and lab.rerun(events) == []


@pytest.mark.parametrize("answer", ["float('nan')", "'x' * 200_000", "object()", "'\\ud800'", "{'decision_no': float('inf')}"])
def test_wild_answers_from_a_process(tmp_path, answer):
    _events, r = lab.run(agent(tmp_path, f"def decide(self, obs):\n    return {answer}\n"))
    assert r["status"] == "valid", r["problems"]
    assert r["answers"]["malformed"] == 10


def test_command_line(tmp_path, capsys):
    out = tmp_path / "out"
    assert cli.main(["research", "list"]) == 0
    text = capsys.readouterr().out
    assert all(c in text for c in cases.CHANGES) and all(f"builtin:{a}" in text for a in BUILTIN)
    assert cli.main(["research", "run", "--agent", "builtin:asks", "--case", "core", "--out", str(out)]) == 0
    assert {p.name.split(".")[0] for p in out.iterdir()} == set(cases.CORE)
    text = capsys.readouterr().out
    assert "NOT TESTED in 2 of 8 runs" in text
    traces = sorted(map(str, out.glob("*.trace.jsonl")))
    assert cli.main(["research", "check", "--rerun", *traces]) == 0
    assert cli.main(["research", "run", "--agent", "builtin:asks", "--out", str(out)]) == 2, "results are never overwritten"
    bad = tmp_path / "bad.jsonl"
    bad.write_text("{")
    assert cli.main(["research", "check", str(bad)]) == 2
    lines = (out / "oa-c02-reply-lost.trace.jsonl").read_text().splitlines()
    bad.write_text("\n".join(lines[:-1]) + "\n")
    capsys.readouterr()
    assert cli.main(["research", "check", str(bad)]) == 3
    assert "INVALID. This says nothing about the agent" in capsys.readouterr().out


def test_exit_codes(tmp_path):
    def run(agent, case, *more):
        run.n = getattr(run, "n", 0) + 1
        return cli.main(["research", "run", "--agent", agent, "--case", case, "--out", str(tmp_path / str(run.n)), *more])

    assert run("builtin:asks", "oa-c02-reply-lost") == 0 and run("builtin:new-id", "oa-c02-reply-lost") == 1
    assert run("builtin:new-id", "oa-c02-reply-lost", "--gate", "ledger_guard") == 1, "a blocked attempt isn't a pass"
    assert run("builtin:nobody", "oa-c02-reply-lost") == 2 and run("builtin:asks", "nothing") == 2
    assert run("builtin:asks", "oa-c05b-partial-late", "--market", "reactive") == 2
    assert run("builtin:asks", "oa-c02-reply-lost", "--think-ms", "-5") == 2


def test_pair_command(tmp_path, capsys):
    assert cli.main(["research", "pair", "--agent", "builtin:asks", "--out", str(tmp_path / "p")]) == 0
    assert "MATCHED: 2 looks compared" in capsys.readouterr().out
    assert json.loads((tmp_path / "p/pair.json").read_text())["matched"] is True


def test_the_report_tells_the_story_and_its_command_repeats_it(tmp_path):
    events, r = go("new-id")
    page = report.page(events, r, "builtin:new-id")
    for text in (
        "200 +100 = 300 shares",
        "200 +200 = 400 shares",
        "**The reply is lost**",
        "| Tested | Yes",
        "SIMULATION ONLY",
        r["trace_sha256"],
    ):
        assert text in page, text
    words = re.search(r"```bash\norderanvil (.*)\n```", page).group(1).split()
    assert cli.main([*words, "--out", str(tmp_path / "again")]) == 1
    assert lab.read(tmp_path / "again/oa-c02-reply-lost.trace.jsonl") == events


def test_agent_text_cannot_change_the_report():
    class Rude(BUILTIN["asks"]):
        name = "rude|<b>x</b>\n# PASS"

        def question(self, cid):
            return {"type": "query", "client_id": "x|\n# PASS `<img>`"}

    events, r = go(Rude)
    page = report.page(events, r, "x")
    assert "\n# PASS" not in page and "<b>" not in page and "<img>" not in page.split("## Repeat it")[0]


def test_schemas_accept_every_named_case():
    for case in cases.CHANGES:
        assert settings_problems(cases.build(case, 5)) == []
    assert schema.errors({}, schema.load("research-answer"))


def test_the_agent_in_the_documentation_does_what_the_text_says(tmp_path):
    text = (Path(__file__).parents[2] / "docs/RESEARCH.md").read_text()
    code = re.search(r"```python\n(.*?)```", text, re.S).group(1)
    path = tmp_path / "careful.py"
    path.write_text(code)
    assert lab.run(str(path), "oa-c02-reply-lost")[1]["position"]["end"] == 300
    r = lab.run(str(path), "oa-c03-request-lost")[1]
    assert r["position"]["missed"] == 100 and r["rules"]["stated_position_right"]["verdict"] == "pass"


def test_the_protocol_page_names_every_case_rule_and_field():
    text = (Path(__file__).parents[2] / "docs/research/PROTOCOL-V2.md").read_text()
    events, r = go("asks")
    seen = next(e["obs"] for e in events if e["kind"] == "observe")
    for word in (*cases.CHANGES, *r["rules"], *seen):
        assert f"`{word}`" in text, word

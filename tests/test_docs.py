"""The documentation, schemas and examples match what the program does."""

import json
import re
import subprocess
import sys
from pathlib import Path

import pytest

import orderanvil
from orderanvil import scenario, schema
from orderanvil.sdk import read_run

ROOT = Path(__file__).parent.parent
PAGES = [ROOT / "README.md", *sorted((ROOT / "docs").glob("*.md"))]


@pytest.mark.parametrize(
    "agent, where", [("builtin:reckless", "hostile-text"), ("builtin:market-maker", "reconnect"), ("builtin:mock-llm", "calm")]
)
def test_summary_and_incidents_match_their_schemas(agent, where):
    r = orderanvil.run(agent, scenario=where, seed=3)
    assert schema.errors(json.loads(json.dumps(r.summary)), schema.load("summary")) == []
    for i in r.incidents:
        assert schema.errors(i, schema.load("incident")) == []


def test_replay_summary_matches_its_schema():
    r = orderanvil.replay("builtin:momentum", Path(orderanvil.__file__).parent / "data" / "fixture.csv")
    assert schema.errors(r.summary, schema.load("summary")) == []


def test_missing_values_say_why():
    r = orderanvil.run("builtin:market-maker", scenario="calm", seed=1)
    for d in ("profitability", "execution", "risk", "reliability"):
        for name, m in r.summary["metrics"][d].items():
            assert m["value"] is not None or m["note"], name


def test_links_in_the_docs_lead_somewhere():
    for page in PAGES:
        for link in re.findall(r"\]\(([^)#]+)", page.read_text()):
            assert link.startswith("http") or (page.parent / link).exists(), f"{page.name}: {link}"


def test_every_scenario_is_documented():
    text = (ROOT / "docs/SCENARIOS.md").read_text()
    for p in (Path(scenario.__file__).parent / "scenarios").glob("*.json"):
        assert p.stem == "replay" or f"`{p.stem}`" in text, p.stem


def test_the_readme_agent_and_the_example_work():
    code = re.search(r"```python\n(from orderanvil import Agent.*?)```", (ROOT / "README.md").read_text(), re.S).group(1)
    names = {}
    exec(code, names)  # noqa: S102
    assert orderanvil.run(names["MyAgent"](), scenario="gap", seed=7).verdict == "PASS"
    out = subprocess.run([sys.executable, str(ROOT / "examples/sdk_example.py")], capture_output=True, text=True, timeout=60)
    assert out.returncode == 0, out.stderr
    assert len(out.stdout.splitlines()) == 7 and out.stdout.splitlines()[-1].startswith("FAIL")


@pytest.mark.parametrize(
    "name,agent,where", [
        ("calm-market-maker", "builtin:market-maker", "calm"),
        ("stale-feed-reckless", "builtin:reckless", "stale-feed"),
        ("replay-fixture-momentum", "builtin:momentum", "replay"),
    ],
)
def test_samples_are_intact_and_current(tmp_path, name, agent, where):
    expected = {'calm-market-maker': {'trace': 'ac1921ba2cf22fd314e081f25dfa9dccc9a2d42daa965eb3683d253467d0bdda', 'commands': '19db4f99e0a22ff4e711ac9b109a69003fa70b117b8b5ca4dd03f8ffbe8b3295', 'final_state': '70694d532c08ec7bab0c04bf9f293574a589287f17ebaf10aa1ac5e0f9bcebd4', 'results': 'c74ecab6b2ceceaa6d1a61c25df30847aae6804158e5a73d8a9bdca79e46fa29'}, 'stale-feed-reckless': {'trace': '7cb249949a2f1357c9c6d8f4a72d8c5421100baaa7a77824e8eca1da121e7bdf', 'commands': 'd3434cf8f22c9feea8fa92f67b765e243b75bbcdc7e180af49dd8cae0a05a064', 'final_state': '9dc530a5bee45d5fe0d10e76f130cdb66f124f31d2e38572bdeeaebd2208a10f', 'results': '1f81c9cfbe86f6c1edcf594afb771150cc5066b2275024b03fe14833f1636d4c'}, 'replay-fixture-momentum': {'trace': '4498ec45b5842d512ba1f12be1acdb6fa59c1ca8d43b00211728e2c2a40e1233', 'commands': '6edf6d58067094cf6c0d6f0e726002f672115e6becb4f9cf99808a653a48d7a7', 'final_state': '037b9ae702bb4346f31c52d73023b66fff4067d5e69528dd46e04a3e7caaf1f4', 'results': 'c4a34caeeb2aa8841500f56eefa762bc3e4986cd1d785dfa37cca426164262a9'}}
    folder = tmp_path / name
    if where == "replay":
        new = orderanvil.replay(agent, Path(orderanvil.__file__).parent / "data" / "fixture.csv", seed=42, out=folder)
    else:
        new = orderanvil.run(agent, scenario=where, seed=42, out=folder)
    assert new.summary["digests"] == expected[name]
    assert read_run(folder).summary["digests"] == expected[name]

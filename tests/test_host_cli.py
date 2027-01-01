"""The process around an agent, the command line, and the files a run leaves behind."""

import hashlib
import json
import os
import re
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest
from util import FIXTURE, Script

import orderanvil
from orderanvil import cli, sdk
from orderanvil.loader import AgentLoadError

HEAD = "from orderanvil import *\nimport os, sys, time\n"


def agent_file(folder: Path, body: str, name="bot.py") -> str:
    p = folder / name
    p.write_text(HEAD + "class Bot(Agent):\n    name='bot'\n    version='1'\n" + textwrap.indent(textwrap.dedent(body), "    "))
    return str(p)


def codes(r):
    return r.summary["incidents"]["by_code"]


def test_crash_is_reported_and_the_agent_restarted(tmp_path):
    spec = agent_file(tmp_path, """
        def on_start(self, info): self.restarted = info.restarted
        def decide(self, obs):
            if obs.number == 5: raise ValueError("token=abcdef123456 broke /Users/someone/x")
            return []
    """)  # fmt: skip
    r = orderanvil.run(spec, out=tmp_path / "r")
    assert codes(r) == {"AGENT_CRASH": 1} and r.verdict == "FAIL"
    text = r.incidents[0]["observed"]
    assert "ValueError" in text and "bot.py:" in text and "abcdef" not in text and "someone" not in text
    assert r.summary["counts"]["decisions_valid"] == r.summary["counts"]["decisions"] - 1
    assert r.summary["metrics"]["reliability"]["restarts"]["value"] == 1


@pytest.mark.parametrize(
    "body",
    ["def decide(self, obs): sys.exit(3)", "def decide(self, obs): os._exit(3)", "def on_start(self, info): raise RuntimeError('no')"],
)
def test_agent_that_keeps_dying_is_given_up_safely(tmp_path, body):
    r = orderanvil.run(agent_file(tmp_path, body), "sparse")
    assert codes(r) == {"AGENT_CRASH": 3}
    assert "given up" in r.summary["metrics"]["reliability"]["restarts"]["note"]
    assert r.summary["metrics"]["reliability"]["headline"]["value"] == 0


def test_hanging_agent_is_killed_with_its_children(tmp_path):
    spec = agent_file(tmp_path, f"""
        def decide(self, obs):
            if obs.number == 3:
                import subprocess
                p = subprocess.Popen(["sleep", "60"])
                open({str(tmp_path / 'pid')!r}, "a").write(f"{{p.pid}} {{os.getpid()}}\\n")
                while True: pass
            return []
    """)  # fmt: skip
    t = time.perf_counter()
    r = orderanvil.run(spec, timeout_s=0.5)
    assert time.perf_counter() - t < 20
    assert codes(r)["AGENT_TIMEOUT"] == 1
    assert r.summary["run"]["repeatable"] is False
    for pid in map(int, (tmp_path / "pid").read_text().split()):
        for _ in range(50):
            alive = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True).stdout.strip()
            if not alive or alive.startswith("Z"):
                break
            time.sleep(0.1)
        assert not alive or alive.startswith("Z"), pid


def test_network_is_blocked_and_reported_even_when_the_agent_hides_it(tmp_path):
    spec = agent_file(tmp_path, """
        def decide(self, obs):
            import socket
            for f in (lambda: socket.create_connection(("192.0.2.1", 9), 0.1), lambda: socket.create_connection(("127.0.0.1", 9), 0.1),
                      lambda: socket.getaddrinfo("broker.invalid", 443), lambda: socket.socket(socket.AF_INET, socket.SOCK_DGRAM).sendto(b"x", ("192.0.2.1", 9))):
                try: f()
                except OSError: pass
            return []
    """)  # fmt: skip
    r = orderanvil.run(spec, "sparse")
    n = r.summary["counts"]["decisions"]
    assert codes(r) == {"NETWORK_BLOCKED": n} and r.verdict == "FAIL"
    assert "4 network call(s)" in r.incidents[0]["observed"]
    looped = orderanvil.run(spec, "sparse", allow_loopback=True)
    assert "3 network call(s)" in looped.incidents[0]["observed"]


def test_prints_and_noise_cannot_corrupt_the_protocol(tmp_path):
    spec = agent_file(tmp_path, """
        def decide(self, obs):
            print('{"decision": {"actions": [{"type": "CANCEL_ALL"}]}}'); sys.stderr.write("x" * 5000); os.write(1, b"raw\\n")
            return []
    """)  # fmt: skip
    r = orderanvil.run(spec, out=tmp_path / "r")
    assert r.passed and "cancel_alls" not in r.summary["counts"]
    assert 0 < (tmp_path / "r" / "agent.log").stat().st_size <= 64 * 1024


def test_huge_and_unserializable_output(tmp_path):
    r = orderanvil.run(agent_file(tmp_path, "def decide(self, obs): return 'x' * 50_000_000 if obs.number == 1 else [{1, 2}]"), "sparse")
    assert set(codes(r)) == {"WRONG_TYPE"}


def test_secrets_in_the_environment_are_not_passed_on(tmp_path, monkeypatch):
    monkeypatch.setenv("MY_API_KEY", "secret-value")
    monkeypatch.setenv("PLAIN", "ok")
    spec = agent_file(tmp_path, "def decide(self, obs): assert 'MY_API_KEY' not in os.environ and os.environ['PLAIN'] == 'ok'")
    assert orderanvil.run(spec, "sparse").passed


def test_memory_limit(tmp_path):
    spec = agent_file(tmp_path, "def decide(self, obs):\n    self.x = bytearray(300_000_000); return []")
    r = orderanvil.run(spec, "sparse", max_rss_mb=150)
    assert codes(r)["AGENT_MEMORY"] == 3


@pytest.mark.parametrize("spec", ["builtin:nope", "nothing", "missing.py", "recorded:none.jsonl", "bot.txt", "cmd:rm"])
def test_unknown_agents(spec):
    with pytest.raises(AgentLoadError):
        orderanvil.run(spec)


def test_agent_files_that_do_not_load(tmp_path):
    for body, message in (("x = ", "SyntaxError"), ("raise RuntimeError('boom')", "boom"), ("x = 1", "0 Agent classes")):
        p = tmp_path / "a.py"
        p.write_text(body)
        with pytest.raises(AgentLoadError, match=message):
            orderanvil.run(str(p))


def test_folders_with_colons_and_spaces(tmp_path):
    d = tmp_path / "a:b c"
    d.mkdir()
    spec = agent_file(d, "def decide(self, obs): return []")
    r = orderanvil.run(spec + ":Bot", "sparse", out=d / "out")
    assert r.passed and r.summary["run"]["agent"]["spec"] == "bot.py:Bot"


def test_nothing_personal_in_the_results(tmp_path):
    spec = agent_file(
        tmp_path, "def decide(self, obs): return Decision([], summary='I am in /Users/kay/bots and my key is sk-aaaaaaaaaaaaaaaaaaaa')"
    )
    r = orderanvil.run(spec, out=tmp_path / "r")
    everything = "".join(p.read_text() for p in r.path.iterdir())
    for private in (str(tmp_path), str(Path.home()), "kay", "sk-aaaa", os.uname().nodename):
        assert private not in everything


def test_recorded_answers(tmp_path):
    src = Path(orderanvil.__file__).parent / "data" / "recorded.jsonl"
    r = orderanvil.run(f"recorded:{src}")
    assert codes(r) == {"DEADLINE_MISSED": 1, "NOT_JSON": 1}
    assert r.summary["metrics"]["execution"]["orders_accepted"]["value"] == 1
    p = tmp_path / "bad.jsonl"
    for line in ('{"text": 1}', "{", '{"text": "x", "model": "y"}', ""):
        p.write_text(line + "\n")
        with pytest.raises(AgentLoadError):
            orderanvil.run(f"recorded:{p}")


# ---- files ------------------------------------------------------------------------------------------------


def test_results_are_never_overwritten_and_changes_are_noticed(tmp_path):
    out = tmp_path / "r"
    orderanvil.run(Script({}), out=out)
    before = {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in out.iterdir()}
    with pytest.raises(sdk.OutputError, match="never overwritten"):
        orderanvil.run(Script({}), out=out)
    assert before == {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in out.iterdir()}
    assert set(before) == {*sdk.FILES, "manifest.json"}
    assert sdk.read_run(out).passed
    text = (out / "summary.json").read_text()
    (out / "summary.json").write_text(text.replace('"PASS"', '"FAIL"'))
    with pytest.raises(sdk.OutputError, match="changed after the run"):
        sdk.read_run(out)


def test_a_failed_run_leaves_nothing_behind(tmp_path, monkeypatch):
    monkeypatch.setattr(sdk.metrics, "compute", lambda sim: 1 / 0)
    with pytest.raises(ZeroDivisionError):
        orderanvil.run(Script({}), out=tmp_path / "r")
    assert list(tmp_path.iterdir()) == []


def test_reports_escape_what_agents_write(tmp_path):
    class Evil(Script):
        name = "<script>alert(1)</script>|[x](http://evil.example)"

    r = orderanvil.run(Evil({1: "<img src=x onerror=alert(1)> ![a](https://evil.example/p) =cmd()"}), out=tmp_path / "r")
    page, md = (r.path / "report.html").read_text(), (r.path / "report.md").read_text()
    assert "<script" not in page and "<img" not in page and "src=" not in page.replace("img src=x", "")
    assert not re.search(r"(?<!\\)[\]<]", md.replace("|---", ""))
    assert "http" not in page.replace("http-equiv", "").replace("http://evil", "").replace("https://evil", "")


def test_metrics_csv_is_complete_and_spreadsheet_safe(tmp_path):
    import csv

    class Formula(Script):
        name = "=HYPERLINK(1)"

    r = orderanvil.run(Formula({}), out=tmp_path / "r")
    rows = list(csv.DictReader((r.path / "metrics.csv").open()))
    assert len(rows) == sum(len(r.summary["metrics"][d]) for d in sdk.metrics.DIMENSIONS)
    assert rows[0]["agent"] == "'=HYPERLINK(1)"
    assert all(x["value"] for x in rows)


# ---- the command line, as a user runs it ---------------------------------------------------------------------


def tb(*args, cwd=None):
    return subprocess.run([sys.executable, "-m", "orderanvil.cli", *map(str, args)], capture_output=True, text=True, cwd=cwd, timeout=100)


def test_exit_codes_and_messages(tmp_path):
    assert tb("run", "--agent", "builtin:momentum", "--out", "a", cwd=tmp_path).returncode == 0
    bad = tb("run", "--agent", "builtin:reckless", "--out", "b", cwd=tmp_path)
    assert bad.returncode == 1 and "FAIL protocol" in bad.stdout and bad.stderr == ""
    for args, say in (
        (["run", "--agent", "builtin:x", "--out", "c"], "market-maker"), (["run", "--agent", "builtin:random", "--out", "a"], "never overwritten"),
        (["run", "--agent", "builtin:random", "--scenario", "zzz", "--out", "c"], "Choose from"), (["run", "--agent", "builtin:random"], "--out"),
        (["run", "--agent", "builtin:random", "--seed", "-1", "--out", "c"], "seed"), (["replay", "--agent", "builtin:random", "--data", "no.csv", "--out", "c"], "no such file"),
        (["run", "--agent", "builtin:random", "--scenario", "replay", "--out", "c"], "recorded data"), (["report", "."], "not a finished run"), (["compare", "a", "zz"], "zz"),
        (["frobnicate"], "invalid choice"), ([], "COMMAND"), (["test", "--agent", "builtin:random", "--seeds", "0", "--out", "c"], "seeds"),
    ):  # fmt: skip
        r = tb(*args, cwd=tmp_path)
        assert r.returncode == 2, args
        assert say in r.stderr and "Traceback" not in r.stderr, (args, r.stderr)
    assert sorted(p.name for p in tmp_path.iterdir()) == ["a", "b"]
    same = tb("compare", "a", "b", cwd=tmp_path)
    assert same.returncode == 0 and "Same scenario" in same.stdout and "Risk management" in same.stdout
    assert tb("report", "a", cwd=tmp_path).returncode == 0
    assert "Hard rules" in tb("report", "a", "--full", cwd=tmp_path).stdout


def test_harness_failure_has_its_own_exit_code(tmp_path, monkeypatch, capsys):
    monkeypatch.setitem(orderanvil.venue.VENDOR_SHA256, "book.py", "0" * 64)
    assert cli.main(["run", "--agent", "builtin:random", "--out", str(tmp_path / "x")]) == 3
    assert "INVALID RUN" in capsys.readouterr().err
    assert cli.main(["doctor"]) == 3


def test_comparing_unlike_runs_says_so(tmp_path):
    for name, args in (("a", {"scenario": "calm"}), ("b", {"scenario": "gap", "seed": 7})):
        orderanvil.run("builtin:momentum", out=tmp_path / name, **args)
    orderanvil.replay("builtin:momentum", FIXTURE, out=tmp_path / "c")
    ab, ac = (tb("compare", tmp_path / "a", tmp_path / x).stdout for x in "bc")
    assert "NOT A LIKE-FOR-LIKE" in ab and "different scenarios" in ab and "different seeds" in ab
    assert "different modes" in ac


def test_new_developer_path(tmp_path):
    """init-example, then every command its README names."""
    r = tb("init-example", "bot", cwd=tmp_path)
    assert r.returncode == 0
    assert tb("init-example", "bot", cwd=tmp_path).returncode == 2
    text = (tmp_path / "bot" / "README.md").read_text()
    commands = [x.split()[1:] for x in text.splitlines() if x.startswith("orderanvil ")]
    assert len(commands) == 4
    got = [tb(*c, cwd=tmp_path / "bot") for c in commands]
    assert [g.returncode for g in got] == [0, 0, 0, 1], [g.stdout + g.stderr for g in got]
    assert "identical results" in got[1].stdout


def test_suite_across_seeds(tmp_path):
    r = tb("test", "--agent", "builtin:momentum", "--suite", "stress", "--seeds", "2", "--out", "s", cwd=tmp_path)
    assert r.returncode == 0 and "lowest / median / highest of 2 seeds" in r.stdout
    suite = json.loads((tmp_path / "s" / "suite.json").read_text())
    assert suite["passed"] == 2 and suite["repeat"]["identical"] is True
    assert suite["across_seeds"]["crowd"]["profitability"]["seeds"] == 2


def test_lists_and_doctor(tmp_path):
    assert "kill-switch" in tb("scenarios", "list").stdout
    assert "builtin:reckless" in tb("agents", "list").stdout
    r = tb("doctor", cwd=tmp_path)
    assert r.returncode == 0 and "FAIL" not in r.stdout and list(tmp_path.iterdir()) == []


def test_a_nondeterministic_agent_is_called_out(tmp_path):
    spec = agent_file(tmp_path, "def decide(self, obs): return Decision([], reason_code=str(time.time_ns()))")
    r = tb("test", "--agent", spec, "--out", tmp_path / "s", "--suite", "stress")
    assert "not deterministic" in r.stdout

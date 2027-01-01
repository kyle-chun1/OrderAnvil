"""Every finding of the independent AI review has a test here, and so do the guards that it found untested."""

import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest
from util import FIXTURE, QUIET, Script, changed, codes, write_data

import orderanvil
from orderanvil import Order, cli, replay_data, reports, scenario, simulation
from orderanvil.incidents import Incidents
from orderanvil.protocol import safe_text
from orderanvil.sdk import OutputError, prepare_out, read_run
from orderanvil.venue import HarnessError, Venue

S = "LAB-X"
AGENT = "from orderanvil import Agent\nimport os, sys, time, json, socket\n"


def agent_file(folder, text):
    p = folder / "bot.py"
    p.write_text(text)
    return str(p)


def q(t, bid, bq, ask, aq, sym="X", day="07"):
    return f"2030-01-{day}T{t}Z,{sym},QUOTE,{bid},{bq},{ask},{aq},,"


def rep(tmp, agent, rows, sc="replay", **meta):
    return orderanvil.replay(agent, write_data(tmp, rows, symbols=["X"], **meta), scenario=sc)


def val(r, dim, name):
    return r.summary["metrics"][dim][name]["value"]


def buy(cid, qty=1, price=10_010, tif="DAY", sym=S):
    return Order(cid, sym, "BUY", qty, price, tif)


# ---- replay --------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("price", ["0.50", "1.00", "111.20", "250.00", "1000.00", "3200.00"])
def test_replay_works_at_any_price_also_a_rising_one(tmp_path, price):
    up = lambda x: f"{float(price) * x:.2f}"  # noqa: E731
    rows = [
        q("14:30:00", up(1), 5_000, up(1.04), 5_000),
        q("14:30:02", up(1.5), 5_000, up(1.56), 5_000),
        q("14:30:04", up(3), 5_000, up(3.12), 5_000),
    ]
    agent = Script({})
    r = rep(tmp_path, agent, rows)
    assert r.passed and "sizes_shown_smaller_than_recorded" not in r.summary["market"]["data"]["notes"]
    m = agent.seen[-1].markets[S]
    assert (m.bid, m.bid_qty, m.ask, m.ask_qty) == (round(float(up(3)) * 100), 5_000, round(float(up(3.12)) * 100), 5_000)


def test_very_high_prices_and_sizes_are_capped_and_counted(tmp_path):
    rows = [q("14:30:00", "900000", 1_000_000, "900001", 1_000_000), q("14:30:02", "900000", 5, "900001", 5)]
    notes = rep(tmp_path, Script({}), rows, tick_size="1").summary["market"]["data"]["notes"]
    assert notes["sizes_shown_smaller_than_recorded"] == 2


def test_a_short_crash_between_decisions_counts_as_drawdown(tmp_path):
    rows = [q("14:30:00", "99.90", 500, "100.10", 500), q("14:30:00.300", "79.90", 500, "80.10", 500),
            q("14:30:00.600", "99.90", 500, "100.10", 500), q("14:30:02", "99.90", 500, "100.10", 501)]  # fmt: skip
    r = rep(tmp_path, Script({}), rows, changed("replay", rules={"drawdown_bps": 100}, start={"cash_usd": 1000, "shares": 500}))
    assert codes(r) == {"DRAWDOWN_LIMIT": 1}
    assert val(r, "profitability", "max_drawdown") == round(10_000 / 51_000 * 10_000, 4)
    assert val(r, "profitability", "max_adverse_excursion") == -10_000


@pytest.mark.parametrize("filler", ["2030-01-07T14:30:{s:02}Z,X,TRADE,,,,,99.00,5", "2030-01-07T14:30:{s:02}Z,X,QUOTE,99.90,{s},,,,"])
def test_trades_and_half_quotes_do_not_make_prices_fresh(tmp_path, filler):
    rows = [q("14:30:00", "99.90", 50, "100.10", 50)] + [filler.format(s=s) for s in range(1, 13)]
    agent = Script({9: [Order("s", S, "SELL", 1, 9_000)]})
    r = rep(tmp_path, agent, rows)
    assert agent.seen[8].markets[S].quote_age_ms == 8_000
    assert codes(r) == {"TRADED_ON_STALE_DATA": 1}


def test_the_day_ends_at_midnight(tmp_path):
    rows = [q("23:59:55", "99.90", 50, "100.10", 50, day="07"), q("23:59:58", "99.90", 50, "100.10", 51, day="07"),
            q("00:00:03", "99.90", 50, "100.10", 50, day="08"), q("00:00:06", "98.00", 50, "98.20", 50, day="08")]  # fmt: skip
    agent = Script({2: [buy("day", 1, 9_900)], 3: [buy("gtc", 1, 9_900, "GTC")]})
    r = rep(tmp_path, agent, rows)
    log = [json.dumps(x) for x in r.incidents]
    assert not log and not [f for o in agent.seen for f in o.fills if f["client_id"] == "day"]
    assert [f["client_id"] for o in agent.seen for f in o.fills] == ["gtc"]


def test_order_far_from_the_market_is_canceled_with_a_notice(tmp_path):
    rows = [q(f"14:30:0{i}", *p) for i, p in enumerate([("99.90", 50, "100.10", 50)] * 1 + [("99.90", 50, "100.10", 51), ("44.90", 50, "45.00", 50),
            ("44.90", 50, "45.00", 51), ("44.90", 50, "45.00", 52)])]  # fmt: skip
    agent = Script({1: [buy("far", 1, 9_900)]})
    r = rep(tmp_path, agent, rows, changed("replay", rules={"drawdown_bps": 9_999}))
    assert any("ORDER far was canceled" in n for o in agent.seen for n in o.notices)
    assert r.summary["counts"]["orders_pulled_by_price_guard"] == 1


def test_time_order_and_repeats_are_checked_in_nanoseconds(tmp_path):
    with pytest.raises(replay_data.DataError, match="backwards"):
        rep(tmp_path, Script({}), [q("14:30:00.000900000", 99, 5, 100, 5), q("14:30:00.000100000", 98, 5, 99, 5)])
    with pytest.raises(replay_data.DataError, match="repeats"):
        rep(tmp_path, Script({}), [q("14:30:00", 99, 5, 100, 5), q("14:30:00.000", 99, 5, 100, 5)])


def test_byte_order_mark_is_accepted(tmp_path):
    p = write_data(tmp_path, [q("14:30:00", 99, 5, 100, 5)], symbols=["X"])
    p.write_bytes(b"\xef\xbb\xbf" + p.read_bytes())
    assert len(replay_data.load(p).records) == 1


def test_wide_quotes_and_size_limits_are_noted(tmp_path, monkeypatch):
    r = rep(tmp_path, Script({}), [q("14:30:00", "10.00", 5, "13.00", 5), q("14:30:01", "10.00", 200_000, "10.10", 5)])
    notes = r.summary["market"]["data"]["notes"]
    assert notes["quote_sides_over_10pct_from_mid_not_tradable"] == 2 and notes["sizes_shown_smaller_than_recorded"] == 1
    monkeypatch.setattr(replay_data, "MAX_RECORDS", 1)
    with pytest.raises(replay_data.DataError, match="over 1 records"):
        rep(tmp_path, Script({}), [q("14:30:00", 99, 5, 100, 5), q("14:30:01", 99, 5, 100, 6)])
    monkeypatch.setattr(replay_data, "MAX_BYTES", 10)
    with pytest.raises(replay_data.DataError, match="split it"):
        rep(tmp_path, Script({}), [q("14:30:00", 99, 5, 100, 5)])


def test_replay_shares_must_fit_the_lot(tmp_path):
    with pytest.raises(scenario.ScenarioError, match="lot size"):
        rep(tmp_path, Script({}), [q("14:30:00", 99, 7, 100, 7)], lot_size=7)


def test_same_data_with_other_metadata_is_not_comparable(tmp_path):
    rows = [q("14:30:00", 99, 10, 100, 10)]
    a, b = rep(tmp_path, Script({}), rows), rep(tmp_path, Script({}), rows, lot_size=10)
    c = orderanvil.replay(Script({}), FIXTURE)
    assert reports.comparability(a.summary, a.summary) == []
    assert "metadata" in reports.comparability(a.summary, b.summary)[0]
    assert "different data files" in reports.comparability(a.summary, c.summary)
    older = {**a.summary, "orderanvil": "0.0.1"}
    assert "different OrderAnvil versions" in reports.comparability(a.summary, older)


def test_metadata_text_is_cleaned(tmp_path):
    r = rep(tmp_path, Script({}), [q("14:30:00", 99, 5, 100, 5)], source="/Users/kay/ticks", provenance="by kay@example.org")
    text = json.dumps(r.summary)
    assert "kay" not in text and "[redacted]" in text


# ---- the agent's process ----------------------------------------------------------------------------------------

SHORT = changed(**QUIET, duration_ms=5_000)
CALL = "socket.create_connection(('192.0.2.1', 9), 1)"


@pytest.mark.parametrize("body", [
    f"class A(Agent):\n    name, version = 'n', '1'\n    def on_start(self, i):\n        try: {CALL}\n        except OSError: pass\n    def decide(self, o): return []\n",
    f"try: {CALL}\nexcept OSError: pass\nclass A(Agent):\n    name, version = 'n', '1'\n    def decide(self, o): return []\n",
    f"class A(Agent):\n    name, version = 'n', '1'\n    def decide(self, o): {CALL}\n",
])  # fmt: skip
def test_network_use_is_reported_wherever_it_happens(tmp_path, body):
    r = orderanvil.run(agent_file(tmp_path, AGENT + body), SHORT)
    assert codes(r)["NETWORK_BLOCKED"] >= 1 and not r.passed


CHANNEL = """
def pipe():
    import stat
    for fd in range(3, 30):
        try:
            os.fstat(fd)
            import fcntl
            if stat.S_ISFIFO(os.fstat(fd).st_mode) and fcntl.fcntl(fd, fcntl.F_GETFL) & os.O_ACCMODE == os.O_WRONLY: yield fd
        except OSError: pass
class A(Agent):
    name, version = 'n', '1'
    def decide(self, o):
        for fd in pipe(): {do}
        {then}
"""


@pytest.mark.parametrize("do, then", [
    ("os.write(fd, b'[1]\\n')", "return []"),
    ("os.write(fd, b'{\"rss\":\"x\"}\\n')", "return []"),
    ("os.write(fd, b'{\"decision\":{\"actions\":[]}}\\n' * 50)", "time.sleep(60)"),
    ("os.close(fd)", "os.closerange(0, 30); time.sleep(60)"),
])  # fmt: skip
def test_tampering_with_the_channel_is_a_crash_of_the_agent(tmp_path, do, then):
    t = time.monotonic()
    r = orderanvil.run(agent_file(tmp_path, AGENT + CHANNEL.format(do=do, then=then)), SHORT, timeout_s=2)
    assert codes(r)["AGENT_CRASH"] == 3 and time.monotonic() - t < 30
    assert val(r, "risk", "headline") == 3  # nothing prevented the crashes


def test_an_agent_that_stops_reading_times_out(tmp_path):
    """Fills the pipe towards the agent. The write must not block the harness."""
    from orderanvil.host import AgentFailure, ProcessHost

    text = "from orderanvil.protocol import Observation\nObservation.from_json = staticmethod(lambda b: time.sleep(60))\n"
    text += "class A(Agent):\n    name, version = 'n', '1'\n    def decide(self, o): return []\n"
    h = ProcessHost(agent_file(tmp_path, AGENT + text), 1.0)
    t = time.monotonic()
    for _ in range(3):  # the first is read, the others fill the pipe
        h._send({"op": "decide", "obs": {"x": "y" * 3_000_000}})
    with pytest.raises(AgentFailure, match="TIMEOUT"):
        h._receive(1.0)
    assert time.monotonic() - t < 5


def test_a_flood_on_the_channel_does_not_fill_our_memory(tmp_path):
    import resource

    before = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    body = CHANNEL.format(do="[os.write(fd, b'x' * 1_000_000) for _ in range(200)]", then="return []")
    r = orderanvil.run(agent_file(tmp_path, AGENT + body), SHORT)
    assert codes(r)["AGENT_CRASH"] == 3
    grown = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss - before
    assert grown < 100_000_000 / (1 if sys.platform == "darwin" else 1024)


def test_prints_reach_the_log(tmp_path):
    body = "class A(Agent):\n    name, version = 'n', '1'\n    def decide(self, o): print('seen', o.number); return []\n"
    r = orderanvil.run(agent_file(tmp_path, AGENT + body), SHORT, out=tmp_path / "r")
    assert b"seen 3" in (r.path / "agent.log").read_bytes()


def test_memory_overrun_makes_a_run_unrepeatable(tmp_path):
    body = "class A(Agent):\n    name, version = 'n', '1'\n    def decide(self, o): self.x = bytearray(150_000_000); return []\n"
    r = orderanvil.run(agent_file(tmp_path, AGENT + body), SHORT, max_rss_mb=100)
    assert codes(r)["AGENT_MEMORY"] == 3 and r.summary["run"]["repeatable"] is False


def test_same_crash_in_two_folders_has_one_digest(tmp_path):
    body = "class A(Agent):\n    name, version = 'n', '1'\n    def decide(self, o): raise ValueError(__file__)\n"
    digests = set()
    for n in ("one", "two"):
        (tmp_path / n).mkdir()
        digests.add(orderanvil.run(agent_file(tmp_path / n, AGENT + body), SHORT).digest)
    assert len(digests) == 1


def test_sdk_agent_that_exits_does_not_end_our_program():
    r = orderanvil.run(Script(lambda o: sys.exit(3)), SHORT)
    assert codes(r)["AGENT_CRASH"] == 3


def _cli(*args, **kw):
    return subprocess.Popen([sys.executable, "-m", "orderanvil.cli", *args], stdout=subprocess.PIPE, stderr=subprocess.PIPE, **kw)


def _gone(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    return False


@pytest.mark.parametrize("sig, code", [(signal.SIGINT, 130), (signal.SIGTERM, 143), (signal.SIGHUP, 129), (signal.SIGKILL, -9)])
def test_signals_leave_no_process_or_folder_behind(tmp_path, sig, code):
    note = tmp_path / "pid"
    body = f"class A(Agent):\n    name, version = 'n', '1'\n    def decide(self, o): open({str(note)!r}, 'w').write(str(os.getpid())); time.sleep(60)\n"
    p = _cli(
        "run",
        "--agent",
        agent_file(tmp_path, AGENT + body),
        "--timeout",
        "50",
        "--out",
        str(tmp_path / "out" / "r"),
        preexec_fn=lambda: signal.signal(signal.SIGINT, signal.default_int_handler),
    )  # a shell's background jobs ignore Ctrl-C
    end = time.monotonic() + 15
    while not (note.exists() and note.read_text()) and time.monotonic() < end:
        time.sleep(0.05)
    p.send_signal(sig)
    try:
        p.communicate(timeout=10)
    finally:
        p.kill()  # only matters when the test fails
    assert p.returncode == code
    time.sleep(1.2 if sig == signal.SIGKILL else 0.1)  # after a kill -9 the child notices by itself
    assert _gone(int(note.read_text()))
    if sig != signal.SIGKILL:
        assert list((tmp_path / "out").iterdir()) == []


# ---- scenarios, commands, output ----------------------------------------------------------------------------------


@pytest.mark.parametrize("change, why", [
    ({"events": [{"type": "stop_agent", "at_ms": 0}]}, "before the agent's first decision"),
    ({"events": [{"type": "settlement_failure", "at_ms": 500}]}, "before the agent's first decision"),
    ({"title": "\ud800"}, "can't be written"),
    ({"decision_interval_ms": 3_600_000}, "shorter than"),
    ({"decision_interval_ms": 10, "duration_ms": 3_600_000}, "decisions"),
    ({"events": [{"type": "feed_freeze", "at_ms": 5_000, "over_ms": 5_000}, {"type": "feed_freeze", "at_ms": 7_000, "over_ms": 9_000}]}, "overlap"),
    ({"events": [{"type": "disconnect", "at_ms": 5_000, "over_ms": 5_000}, {"type": "disconnect", "at_ms": 10_000, "over_ms": 9_000}]}, "overlap"),
])  # fmt: skip
def test_scenarios_that_cannot_work_are_refused_first(tmp_path, change, why):
    sc = {**scenario.load("calm"), "id": "mine", **change}
    with pytest.raises(scenario.ScenarioError, match=why):
        orderanvil.run(Script({}), sc)
    (tmp_path / "mine.json").write_text(json.dumps(sc))
    assert cli.main(["run", "--agent", "builtin:random", "--scenario", str(tmp_path / "mine.json"), "--out", str(tmp_path / "o")]) == 2


def test_the_repeat_command_repeats_the_same_run(tmp_path):
    sc = {**scenario.load("calm"), "id": "mine", "duration_ms": 8_000}
    path = tmp_path / "my own.json"
    path.write_text(json.dumps(sc))
    r = orderanvil.run("builtin:random", path, 3, timeout_s=9, allow_loopback=True)
    assert r.summary["run"]["reproduce"] == (
        "orderanvil run --agent builtin:random --scenario 'my own.json' --seed 3 --timeout 9 --allow-loopback --out NEW_FOLDER")  # fmt: skip
    assert "no command line" in orderanvil.run("builtin:random", sc).summary["run"]["reproduce"]
    path.write_text(json.dumps({**sc, "id": "calm"}))
    with pytest.raises(scenario.ScenarioError, match="give it another id"):
        orderanvil.run("builtin:random", path)
    mine = tmp_path / "r.json"
    mine.write_text(json.dumps({**scenario.load("replay"), "id": "mine"}))
    assert "--scenario r.json" in orderanvil.replay("builtin:random", FIXTURE, scenario=mine).summary["run"]["reproduce"]


def test_a_flood_of_small_incidents_does_not_hide_a_serious_one():
    inc = Incidents()
    for i in range(20):
        for _ in range(30):
            inc.add("surveillance", f"MINOR_{i}", t=0, seq=0, trace_from=1, trace_to=1, observed="")
    for _ in range(9):
        inc.add("stop", "ORDER_AFTER_STOP", t=0, seq=0, trace_from=1, trace_to=1, observed="")
    assert [i["code"] for i in inc.items].count("ORDER_AFTER_STOP") == 3 and len(inc.items) == 327  # 12 codes in full, then three of each
    assert inc.left_out() == 609 - 327


def test_manifest_and_summary_must_agree(tmp_path):
    r = orderanvil.run(Script({}), SHORT, out=tmp_path / "r")
    p = r.path / "manifest.json"
    m = json.loads(p.read_text())
    m["run"]["seed"] = 7
    p.write_text(json.dumps(m))
    with pytest.raises(OutputError, match=r"manifest\.json"):
        read_run(r.path)


@pytest.mark.skipif(os.name != "posix" or os.geteuid() == 0, reason="needs file permissions that apply to us")
def test_folders_we_cannot_use_are_wrong_input(tmp_path):
    (tmp_path / "file").write_text("")
    locked = tmp_path / "locked"
    locked.mkdir(mode=0o500)
    for out in (tmp_path / "file" / "x", locked / "x"):
        with pytest.raises(OutputError):
            prepare_out(out)
        assert cli.main(["run", "--agent", "builtin:random", "--out", str(out)]) == 2


def test_a_defect_never_looks_like_a_failed_agent(tmp_path, monkeypatch, capsys):
    monkeypatch.setitem(cli.COMMANDS, "run", lambda a: 1 / 0)
    assert cli.main(["run", "--agent", "builtin:random", "--out", str(tmp_path / "x")]) == 3
    assert "a defect in OrderAnvil" in capsys.readouterr().err


@pytest.mark.parametrize("text", [
    "AWS_SECRET_ACCESS_KEY=abcdefgh1234", "AIzaSyA1234567890abcdef", "github_pat_11ABCDEFG0123456789", "ghs_abcdefghijklmnop1234",
    "glpat-abcdefghijklmnop", "xoxs-123456789012-abc", r"C:\Users\kay\bot.py",
])  # fmt: skip
def test_more_secrets_are_removed(text):
    assert "[redacted]" in safe_text(f"error {text} end") and "kay" not in safe_text(text) and "abcdefgh" not in safe_text(text)


# ---- measures ----------------------------------------------------------------------------------------------------------


def a_order(cid, side, qty, price, tif="DAY"):
    return Order(cid, "LAB-A", side, qty, price, tif)


def test_the_agent_cannot_move_its_own_benchmark(tmp_path):
    """A one-share bid just below the ask used to raise the mid and make the next buy look cheap."""
    agent = Script({1: [buy("bait", 1, 10_009)], 3: [buy("real", 20, 10_010, "IOC")]})
    r = rep(tmp_path, agent, [q(f"14:30:0{i}", "99.90", 50, "100.10", 50 + i) for i in range(6)])
    assert agent.seen[2].markets[S].bid == 10_009
    assert val(r, "execution", "headline") == val(r, "execution", "cost_vs_arrival_mid") == 10.0


def test_a_lost_order_keeps_its_first_price_and_its_id():
    sc = changed(events=[{"type": "disconnect", "at_ms": 10_010, "over_ms": 3_000}], duration_ms=30_000)
    price, tried = 10_100, []

    def plan(o):
        if o.now_ms == 10_000 or (o.now_ms > 13_100 and "RECONNECTED" in " ".join(o.notices)):
            tried.append(o.markets["LAB-A"])
            return [a_order("x", "BUY", 5, price, "IOC")]
        return [a_order("x", "BUY", 6, price, "IOC")] if o.now_ms == 20_000 else []

    r = orderanvil.run(Script(plan), sc, 4)
    assert len(tried) == 2 and codes(r) == {"CLIENT_ID_REUSED": 1}
    f = val(r, "execution", "orders_accepted")
    first = (tried[0].bid + tried[0].ask) / 2
    paid = val(r, "execution", "headline")
    assert f == 1 and paid is not None
    later = (tried[1].bid + tried[1].ask) / 2
    if first != later:
        assert paid != val(r, "execution", "cost_vs_arrival_mid")


def test_a_lost_order_id_cannot_be_used_for_another_order():
    sc = changed(**QUIET, duration_ms=12_000, events=[{"type": "disconnect", "at_ms": 2_010, "over_ms": 2_000}])
    r = orderanvil.run(Script({2: [a_order("x", "BUY", 5, 9_900)], 4: [a_order("x", "BUY", 6, 9_900)]}), sc)
    assert codes(r) == {"CLIENT_ID_REUSED": 1}


def test_own_thinking_time_makes_prices_older():
    from orderanvil import Decision

    sc = changed(**QUIET, duration_ms=9_000, stale_after_ms=1_000)
    r = orderanvil.run(Script({2: Decision([a_order("x", "BUY", 1, 9_900)], latency_ms=3_000)}), sc)
    assert codes(r) == {"TRADED_ON_STALE_DATA": 1}


def test_fill_or_kill_against_the_own_order_is_a_self_trade():
    plan = {1: [a_order("s", "SELL", 5, 10_010)], 2: [a_order("b", "BUY", 5, 10_020, "FOK")], 3: [a_order("c", "BUY", 6, 10_020, "FOK")]}
    r = orderanvil.run(Script(plan), changed(**QUIET, duration_ms=6_000))
    assert codes(r) == {"SELF_TRADE_PREVENTED": 1}  # the second one asked for more than the book held anyway


def test_decisions_refused_whole_are_not_valid():
    sc = changed(**QUIET, duration_ms=5_000, budgets={"max_actions_per_decision": 1})
    r = orderanvil.run(Script(lambda o: [a_order(f"{o.number}{c}", "BUY", 1, 9_900) for c in "ab"]), sc)
    assert val(r, "reliability", "headline") == 0.0 and val(r, "reliability", "too_many_actions") == 100.0


# ---- the harness checks itself ------------------------------------------------------------------------------------------


def test_harness_notices_orders_that_should_not_exist(monkeypatch):
    sc = changed(**QUIET, duration_ms=9_000, events=[{"type": "stop_agent", "at_ms": 4_000}])
    real = Venue.must

    def no_suspend(self, ctype, *a, **kw):
        return {"canceled": 0} if ctype == "suspend" else real(self, ctype, *a, **kw)

    monkeypatch.setattr(Venue, "must", no_suspend)
    with pytest.raises(HarnessError, match="after the stop"):
        orderanvil.run(Script({6: [a_order("x", "BUY", 1, 9_900)]}), sc)


def test_harness_notices_a_second_order_under_one_id(monkeypatch):
    real = Venue.do

    def twice(self, ctype, actor=None, key=None, **payload):
        if ctype == "submit_order" and key == "x":
            real(self, ctype, actor, "ghost", **payload)
        return real(self, ctype, actor, key, **payload)

    monkeypatch.setattr(Venue, "do", twice)
    with pytest.raises((HarnessError, KeyError)):
        orderanvil.run(Script({2: [a_order("x", "BUY", 1, 9_900)]}), SHORT)


def test_limits_on_decisions_and_trace(monkeypatch, tmp_path):
    monkeypatch.setattr(simulation, "MAX_TRACE_BYTES", 2_000)
    r = orderanvil.run(Script({}), SHORT, out=tmp_path / "r")
    assert r.summary["trace"]["truncated"] and (r.path / "trace.jsonl").stat().st_size <= 2_000
    monkeypatch.setattr(simulation, "MAX_DECISIONS", 3)
    with pytest.raises(scenario.ScenarioError, match="over 3 decisions"):
        orderanvil.replay(Script({}), FIXTURE)


def test_digest_does_not_depend_on_the_hash_seed_or_time_zone(tmp_path):
    seen = set()
    for i, tz in enumerate(("UTC", "Asia/Tokyo")):
        env = {**os.environ, "PYTHONHASHSEED": str(i + 1), "TZ": tz}
        p = _cli("run", "--agent", "builtin:random", "--scenario", "reconnect", "--out", str(tmp_path / tz.replace("/", "")), env=env)
        p.communicate(timeout=60)
        seen.add(read_run(Path(tmp_path / tz.replace("/", ""))).digest)
    assert len(seen) == 1


# ---- the second round: defects that the first fixes brought in -----------------------------------------------------------


def test_the_quickstart_names_the_agent_and_paths_do_not_matter(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    assert cli.main(["init-example", "my-agent"]) == 0
    a = orderanvil.run("my-agent/my_agent.py", SHORT)
    b = orderanvil.run(str(tmp_path / "my-agent" / "my_agent.py"), SHORT)
    assert a.summary["run"]["agent"]["name"] == "my-agent" and a.digest == b.digest


@pytest.mark.parametrize(
    "text",
    ["secret" * 2000, "token" * 2000, "a" * 20_000, "a-" * 9_000, "a.b@" * 5_000, "eyJ" * 5_000, "bearer " * 3_000, "/Users/" * 3_000],
)
def test_repetitive_text_is_cleaned_quickly(text):
    t = time.perf_counter()
    safe_text(text, 300)
    assert time.perf_counter() - t < 0.5


def test_huge_later_quotes_do_not_stop_a_replay(tmp_path):
    rows = [q(f"14:30:0{i}", 95_000, 11_000 + i, 95_001, 11_000) for i in range(4)]
    r = rep(tmp_path, Script({}), rows, tick_size="1")
    assert r.passed and "quote_sides_not_shown_insufficient_cash" not in r.summary["market"]["data"]["notes"]


def test_options_do_not_change_the_digest():
    a, b = orderanvil.run("builtin:random", SHORT, 1), orderanvil.run("builtin:random", SHORT, 1, timeout_s=9)
    assert a.digest == b.digest
    c, d = orderanvil.run("builtin:reckless", "calm", 1), orderanvil.run("builtin:reckless", "calm", 1, timeout_s=9)
    assert c.digest == d.digest and c.incidents[0]["reproduce"] != d.incidents[0]["reproduce"]


def test_market_fill_or_kill_is_no_self_trade_beyond_the_collar(tmp_path):
    rows = [q("14:30:00", "100.00", 50, "100.10", 50), q("14:30:02", "94.90", 50, "95.00", 10), q("14:30:04", "94.90", 50, "95.00", 11)]
    agent = Script({1: [Order("s", S, "SELL", 60, 10_900, "GTC")], 4: [Order("b", S, "BUY", 50, None, "FOK")]})
    assert codes(rep(tmp_path, agent, rows)) == {}


@pytest.mark.skipif(not hasattr(signal, "SIGHUP"), reason="no SIGHUP here")
def test_nohup_is_respected(monkeypatch):
    old = {s: signal.getsignal(s) for s in (signal.SIGHUP, signal.SIGTERM)}
    try:
        signal.signal(signal.SIGHUP, signal.SIG_IGN)
        assert cli.main(["agents"]) == 0
        assert signal.getsignal(signal.SIGHUP) == signal.SIG_IGN
    finally:
        for s, h in old.items():
            signal.signal(s, h)


def test_the_root_folder_is_wrong_input():
    assert cli.main(["run", "--agent", "builtin:random", "--out", "/"]) == 2


def test_runs_of_an_older_format_are_refused_clearly(tmp_path):
    import hashlib

    r = orderanvil.run(Script({}), SHORT, out=tmp_path / "r")
    s = json.loads((r.path / "summary.json").read_text())
    s["schema"] = "orderanvil.run/1"
    (r.path / "summary.json").write_text(json.dumps(s))
    m = json.loads((r.path / "manifest.json").read_text())
    m["files"]["summary.json"] = hashlib.sha256((r.path / "summary.json").read_bytes()).hexdigest()
    (r.path / "manifest.json").write_text(json.dumps(m))
    assert cli.main(["compare", str(r.path), str(r.path)]) == 2

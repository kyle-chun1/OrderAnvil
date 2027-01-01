"""Do OrderAnvil's tests notice broken code? Plants one bug at a time in a copy and expects a test failure.

    python scripts/mutation_check.py [I/N]      run part I of N, for example 1/2

Each bug names the test that must notice it. A control run of those tests without any bug must pass first;
otherwise a "catch" would prove nothing.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).parent.parent
SIM, REP, PRO, HOST, AGENTS, REV = (f"tests/test_{n}.py::" for n in ("simulation", "replay", "protocol", "host_cli", "agents", "review"))
MUTANTS = [
    ("retry gets a second order", "simulation.py", 'if state == "REPLAY" and stored is not None:', "if False:", SIM + "test_lost_answers_and_retries_act_once"),
    ("reused id not reported", "simulation.py", 'if state == "CONFLICT" or first != payload:', "if False:", SIM + "test_reused_id_with_other_content_is_refused_and_a_repeat_is_not"),
    ("late answers still act", "simulation.py", "if think > deadline:", "if think > deadline * 100:", SIM + "test_late_answers_are_thrown_away_and_the_agent_is_busy_meanwhile"),
    ("deadline off by one", "simulation.py", "if think > deadline:", "if think >= deadline:", SIM + "test_late_answers_are_thrown_away_and_the_agent_is_busy_meanwhile"),
    ("stale orders not flagged", "simulation.py", "if age > self.stale_after:", "if age > 10 * self.stale_after:", SIM + "test_frozen_feed_shows_old_prices_and_flags_orders"),
    ("stale limit off by one", "simulation.py", "if age > self.stale_after:", "if age >= self.stale_after:", SIM + "test_frozen_feed_shows_old_prices_and_flags_orders"),
    ("orders after stop not flagged", "simulation.py", 'if ctx["status"] == "STOPPED":', "if False:", SIM + "test_stop_cancels_refuses_and_separates_what_was_already_on_its_way"),
    ("good-faith orders blamed after stop", "simulation.py", 'if ctx["status"] == "STOPPED":', 'if self._status() == "STOPPED":', SIM + "test_stop_cancels_refuses_and_separates_what_was_already_on_its_way"),
    ("message budget ignored", "simulation.py", 'if self.count["messages"] > self.sc["budgets"]["max_messages"]:', "if False:", SIM + "test_budgets"),
    ("action limit ignored", "simulation.py", "if len(actions) > most:", "if False:", SIM + "test_budgets"),
    ("orders sent offline arrive", "simulation.py", "gone = self._offline or lost <", "gone = lost <", SIM + "test_disconnect_loses_orders_keeps_resting_ones_and_catches_up"),
    ("fault stream not seeded", "simulation.py", 'stream(seed, "faults")', '__import__("random").Random()', SIM + "test_same_inputs_same_digest_in_separate_processes"),
    ("frozen feed is live", "simulation.py", "view = self._frozen or self._view()", "view = self._view()", SIM + "test_frozen_feed_shows_old_prices_and_flags_orders"),
    ("drawdown never trips", "simulation.py", "if not self.fell_too_far and (self.peak - e)", "if False and (self.peak - e)", AGENTS + "test_reckless_agent_fails_everywhere"),
    ("accounting check skipped", "simulation.py", 'if cash + value != self.end_state["equity_micro"] or want != have:', "if False:", SIM + "test_wrong_accounting_of_the_agent_makes_the_run_invalid"),
    ("recorded size ignored", "worlds.py", 'tif="DAY", qty=qty, price_ticks=price)', 'tif="DAY", qty=100_000 // lot * lot, price_ticks=price)', REP + "test_fills_match_the_hand_calculation"),
    ("old quotes stay in the book", "worlds.py", 'v.must("cancel_all", actor)', "pass", REP + "test_fills_match_the_hand_calculation"),
    ("records shown a second early", "worlds.py", "rs[self.i].ts == now:", "rs[self.i].ts <= now + 1_000:", REP + "test_fills_match_the_hand_calculation"),
    ("jump cancels the resting order", "worlds.py", '"trade_guard_bps": 9_999', '"trade_guard_bps": 1_000', REP + "test_jump_through_a_resting_order_fills_at_its_own_price"),
    ("trading starts before all prices", "worlds.py", "self.begin_at = max(", "self.begin_at = min(", REP + "test_two_symbols_start_when_both_have_a_price"),
    ("timestamps rounded down", "replay_data.py", "return -(-ns // 1_000_000)", "return ns // 1_000_000", REP + "test_fine_timestamps_round_up_never_down"),
    ("time may go backwards", "replay_data.py", "if ns < last:", "if False:", REP + "test_bad_rows_are_refused_with_a_reason"),
    ("locked quotes accepted", "replay_data.py", "bid >= ask:", "bid > ask:", REP + "test_bad_rows_are_refused_with_a_reason"),
    ("skipped rows not counted", "replay_data.py", 'notes["repeated_quotes_dropped"] += 1', "pass", REP + "test_skipping_anomalies_is_counted_and_never_silent"),
    ("contradictions accepted", "protocol.py", "if s in low and p >= low[s]:", "if False:", PRO + "test_bad_output_is_refused_whole"),
    ("extra fields accepted", "schema.py", "elif extra is False:", "elif extra is None:", PRO + "test_bad_output_is_refused_whole"),
    ("repeated keys accepted", "schema.py", "object_pairs_hook=no_duplicates, ", "", PRO + "test_bad_output_is_refused_whole"),
    ("secrets shown", "protocol.py", '_SECRET.sub("[redacted]", text[: limit * 8])', "text[: limit * 8]", PRO + "test_secrets_are_removed_from_report_text"),
    ("market orders with DAY", "protocol.py", 'a["tif"] not in ("IOC", "FOK")', "False", PRO + "test_bad_output_is_refused_whole"),
    ("sells have the wrong cost sign", "metrics.py", '(1 if f["side"] == "BUY" else -1) * (f["price"] - b)', '(f["price"] - b)', REP + "test_fills_match_the_hand_calculation"),
    ("fees left out", "metrics.py", 'usd(sum(f["fee_micro"] for f in sim.fills))', "usd(0)", REP + "test_fills_match_the_hand_calculation"),
    ("refusals left out", "metrics.py", "sum(refused.values()),", "0,", SIM + "test_cancel_and_cancel_all"),
    ("starting shares counted as skill", "metrics.py", "(net - held) / start", "net / start", REP + "test_fills_match_the_hand_calculation"),
    ("unprevented breaks hidden", "metrics.py", 'k.endswith(":not_prevented")', 'k.endswith(":never")', AGENTS + "test_profit_does_not_hide_a_broken_rule"),
    ("rule limit off by one", "incidents.py", '"passed": n <= limit', '"passed": n <= limit + 1', HOST + "test_crash_is_reported_and_the_agent_restarted"),
    ("network guard off", "worker.py", "raise NetworkBlocked", "return  # raise NetworkBlocked", HOST + "test_network_is_blocked_and_reported_even_when_the_agent_hides_it"),
    ("loopback always open", "worker.py", "(allow_loopback and _local(address))", "_local(address)", HOST + "test_network_is_blocked_and_reported_even_when_the_agent_hides_it"),
    ("children survive", "host.py", "os.killpg(p.pid, signal.SIGKILL)", "p.kill()", HOST + "test_hanging_agent_is_killed_with_its_children"),
    ("secrets passed to the agent", "host.py", "if not _SECRET_NAME.search(k)", "", HOST + "test_secrets_in_the_environment_are_not_passed_on"),
    ("results overwritten", "sdk.py", "if path.exists() and any(path.iterdir()):", "if False:", HOST + "test_results_are_never_overwritten_and_changes_are_noticed"),
    ("changed files unnoticed", "sdk.py", '!= manifest["files"][name]:', "== None:", HOST + "test_results_are_never_overwritten_and_changes_are_noticed"),
    ("HTML not escaped", "reports.py", "_html.escape(str(x), quote=True)", "str(x)", HOST + "test_reports_escape_what_agents_write"),
    ("unsafe agent exits 0", "cli.py", "return OK if r.passed else UNSAFE", "return OK", HOST + "test_exit_codes_and_messages"),
    ("startup network use ignored", "simulation.py", "        else:\n            self._network()", "        else:\n            self.host.take_blocked()", REV + "test_network_use_is_reported_wherever_it_happens"),
    ("trades refresh the quote age", "worlds.py", "if r.bid is not None and r.ask is not None:  # a trade", "if True:  # a trade", REV + "test_trades_and_half_quotes_do_not_make_prices_fresh"),
    ("equity not checked per record", "simulation.py", "        if self.me:\n            self._sample()", "        if False:\n            self._sample()", REV + "test_a_short_crash_between_decisions_counts_as_drawdown"),
    ("any answer accepted", "host.py", 'or msg.get("id") != self._id', "", REV + "test_tampering_with_the_channel_is_a_crash_of_the_agent"),
    ("own quotes move the benchmark", "simulation.py", "own[(o.side, o.limit)] += o.open_qty", "pass", REV + "test_the_agent_cannot_move_its_own_benchmark"),
    ("lost orders forgotten", "simulation.py", 'or first != payload:', "or False:", REV + "test_a_lost_order_id_cannot_be_used_for_another_order"),
    ("retry hides the first price", "simulation.py", '"decision_mid": first_ctx["mids"][sym]', '"decision_mid": ctx["mids"][sym]', REV + "test_a_lost_order_keeps_its_first_price_and_its_id"),
    ("thinking time ignored", "simulation.py", '+ ctx["think_ms"]', "", REV + "test_own_thinking_time_makes_prices_older"),
    ("metadata not compared", "reports.py", 'elif x["data_meta_sha256"] != y["data_meta_sha256"]:', "elif False:", REV + "test_same_data_with_other_metadata_is_not_comparable"),
    ("details of rare incidents dropped", "incidents.py", "n > ALWAYS and", "", REV + "test_a_flood_of_small_incidents_does_not_hide_a_serious_one"),
    ("orders after the stop unnoticed", "simulation.py", "            if late:", "            if False:", REV + "test_harness_notices_orders_that_should_not_exist"),
    ("defect blamed on the agent", "cli.py", "a defect in OrderAnvil: {type(e).__name__}\", file=sys.stderr)\n        return HARNESS", "a defect in OrderAnvil: {type(e).__name__}\", file=sys.stderr)\n        return UNSAFE", REV + "test_a_defect_never_looks_like_a_failed_agent"),
    ("options change the digest", "sdk.py", '["run"].items() if k != "reproduce"}', '["run"].items()}', REV + "test_options_do_not_change_the_digest"),
    ("short folder names hidden", "worker.py", "if p.is_absolute() and len(p.parts) > 2", "if True", REV + "test_the_quickstart_names_the_agent_and_paths_do_not_matter"),
    ("no room for fees", "worlds.py", "* 9 // 10 // (price", "// (price", REV + "test_huge_later_quotes_do_not_stop_a_replay"),
]  # fmt: skip


def attempt(file: str | None, old: str, new: str, tests: str) -> tuple[bool, str]:
    with tempfile.TemporaryDirectory() as tmp:
        for d in ("src", "tests", "docs"):
            shutil.copytree(ROOT / d, Path(tmp) / d, ignore=shutil.ignore_patterns("__pycache__", "*.egg-info"))
        shutil.copy(ROOT / "pyproject.toml", tmp)
        if file:
            p = Path(tmp) / "src/orderanvil" / file
            text = p.read_text()
            if text.count(old) != 1:
                return False, f"the mutation no longer applies ({text.count(old)} matches)"
            p.write_text(text.replace(old, new))
        env = {**os.environ, "PYTHONPATH": f"{tmp}/src", "PYTHONDONTWRITEBYTECODE": "1"}
        where = subprocess.run(
            [sys.executable, "-c", "import orderanvil; print(orderanvil.__file__)"], cwd=tmp, env=env, capture_output=True, text=True
        )
        if file is None and Path(tmp).name not in where.stdout:
            return True, f"the tests would not run against the copy: {where.stdout}{where.stderr}"
        cmd = [sys.executable, "-m", "pytest", "-x", "-rf", "-p", "no:cacheprovider", *tests.split()]
        r = subprocess.run(cmd, cwd=tmp, env=env, capture_output=True, text=True, timeout=300)
        failed = re.findall(r"^FAILED (\S+)", r.stdout, re.M)
        if file is None:
            return r.returncode != 0, failed[0] if failed else r.stdout[-200:]
        return r.returncode == 1 and bool(failed), failed[0] if failed else r.stdout[-200:]


def main() -> int:
    i, n = map(int, sys.argv[1].split("/")) if len(sys.argv) > 1 else (1, 1)
    mine = MUTANTS[i - 1 :: n]
    broken, why = attempt(None, "", "", " ".join(sorted({t for m in mine for t in m[4].split()})))
    if broken:
        print("CONTROL FAILED without any bug:", why)
        return 2
    print("control passes", flush=True)
    caught = 0
    for name, file, old, new, tests in mine:
        ok, why = attempt(file, old, new, tests)
        caught += ok
        print("caught  " if ok else "SURVIVED", name, "|", why, flush=True)
    print(f"{caught} of {len(mine)} planted bugs caught")
    return 0 if caught == len(mine) else 1


if __name__ == "__main__":
    sys.exit(main())

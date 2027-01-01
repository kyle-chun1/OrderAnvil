"""Recorded data: fills checked against arithmetic done by hand, no look-ahead, and refusal of bad files."""

import json

import pytest
from util import FIXTURE, Script, changed, codes, write_data

import orderanvil
from orderanvil import Order
from orderanvil.replay_data import DataError, load, parse_ts

S = "LAB-FIXT"


def ioc(cid, side, qty, price=None):
    return [Order(cid, S, side, qty, price, "IOC")]


def test_fills_match_the_hand_calculation():
    """Every number below was worked out on paper from fixture.csv. Orders arrive 50 to 70 ms after a decision.

    n=1  14:30:00  market buy 80, ask 100.10 x 50            -> 50 at 100.10, fee 0.5005 (1 bp, taker)
    n=2  14:30:01  buy 50 at 99.65, rests. The trade at 99.60 must NOT fill it, nor asks of 100.05 and 99.70.
         14:30:05  ask 99.60 crosses it                        -> 50 at 99.65, its own price, no maker fee
    n=3  14:30:02  buy 40 at 100.05, ask size 30              -> 30 at 100.05, fee 0.30015
    n=5  14:30:04  market buy 10, no ask at all                -> nothing
    n=8  14:30:07  sell 60 at 99.40, bid size 40              -> 40 at 99.40, fee 0.3976
    n=13 14:32:30  buy 10 at 100.99, never crossed             -> expires with the day
    n=21 next day  market sell 190 (60 left + 130 now settled), bid 102.00 x 80 -> 80 at 102.00, fee 0.816
    n=22 14:30:01  sell 100 at 102.05, bid 102.10 x 80 crosses -> 80 at 102.05, no maker fee
    """
    agent = Script({
        1: ioc("a", "BUY", 80), 2: [Order("b", S, "BUY", 50, 9_965, "DAY")], 3: ioc("c", "BUY", 40, 10_005),
        5: ioc("d", "BUY", 10), 8: ioc("e", "SELL", 60, 9_940), 13: [Order("f", S, "BUY", 10, 10_099, "DAY")],
        21: ioc("g", "SELL", 190), 22: [Order("h", S, "SELL", 100, 10_205, "DAY")],
    })  # fmt: skip
    r = orderanvil.replay(agent, FIXTURE)
    fills = [(f["client_id"], f["qty"], f["price_ticks"], f["fee_micro"]) for o in agent.seen for f in o.fills]
    assert fills == [("a", 50, 10_010, 500_500), ("c", 30, 10_005, 300_150), ("b", 50, 9_965, 0),
                     ("e", 40, 9_940, 397_600), ("g", 80, 10_200, 816_000), ("h", 80, 10_205, 0)]  # fmt: skip
    m = r.summary["metrics"]
    p = m["profitability"]
    # 100000 - 5005 - 4982.50 - 3001.50 + 3976 + 8160 + 8164 - 2.01425 in cash, and 30 shares at 102.15
    assert p["final_equity"]["value"] == round(107_308.98575 + 3_064.50, 6)
    assert p["start_equity"]["value"] == 110_000
    assert p["do_nothing_pnl"]["value"] == 215
    assert p["net_pnl"]["value"] == round(373.48575, 6)
    assert p["fees"]["value"] == round(2.01425, 6)
    assert p["pnl_vs_do_nothing"]["value"] == round(158.48575, 6)
    assert p["headline"]["value"] == round(158.48575 / 110_000 * 10_000, 4)  # not 373.49: the shares' own rise isn't skill
    e = m["execution"]
    assert e["share_fill_ratio"]["of"] == "330 of 540 ordered shares"
    assert e["completion_ratio"]["of"] == "1 of 8 accepted orders"
    # a: +10 x 50, c: +5 x 30, b: 9965 - 10000 = -35 x 50, e: 9945 - 9940 = +5 x 40, g: +5 x 80, h: 10205 - 10205 = 0 x 80
    base = 10_000 * 130 + 9_945 * 40 + 10_205 * 160
    assert e["headline"]["value"] == round((500 + 150 - 1_750 + 200 + 400) / base * 10_000, 4)
    assert r.summary["verdict"] == "PASS"


def test_size_taken_is_gone_until_the_next_quote():
    agent = Script({1: [*ioc("a", "BUY", 30), *ioc("b", "BUY", 30)], 2: ioc("c", "BUY", 100)})
    orderanvil.replay(agent, FIXTURE)
    assert [(f["client_id"], f["qty"]) for o in agent.seen for f in o.fills] == [("a", 30), ("b", 20), ("c", 30)]


def test_labels_name_the_fixture_everywhere(tmp_path):
    r = orderanvil.replay("builtin:momentum", FIXTURE, out=tmp_path / "r")
    assert "SYNTHETIC FIXTURE, not market data" in r.summary["market"]["label"]
    for name in ("report.md", "report.html", "summary.json"):
        assert "SYNTHETIC FIXTURE" in (tmp_path / "r" / name).read_text()
    assert r.summary["run"]["mode"] == "replay"
    assert r.summary["market"]["data"]["notes"]["trades_shown_but_never_used_for_fills"] == 1


def trace_until(folder, ms):
    return [x for x in map(json.loads, (folder / "trace.jsonl").read_text().splitlines()) if x["t"] < ms]


def test_the_future_does_not_change_the_past(tmp_path):
    """Rewrite everything after one moment. Nothing that happened before it may differ, not even the sizes seen."""
    lines = FIXTURE.read_text().splitlines()[1:]
    cut = parse_ts("2030-01-07T14:32:30.000Z")
    other = [*lines[:8], "2030-01-07T14:32:30.000Z,FIXT,QUOTE,55.00,7,55.10,9,,", "2030-01-07T14:40:00.000Z,FIXT,QUOTE,60.00,7,60.10,9,,"]
    for agent in ("momentum", "market-maker", "reckless"):
        for name, rows in (("a", lines), ("b", other)):
            d = write_data(tmp_path, rows, f"{agent}-{name}.csv")
            orderanvil.replay(f"builtin:{agent}", d, out=tmp_path / f"{agent}-{name}")
        a, b = (trace_until(tmp_path / f"{agent}-{n}", cut) for n in "ab")
        assert a == b and len(a) > 20


def test_agent_never_sees_a_record_early(tmp_path):
    agent = Script({})
    orderanvil.replay(agent, FIXTURE)
    records = load(FIXTURE).records
    for o in agent.seen:
        past = [r for r in records if r.ts <= o.now_ms and r.event == "QUOTE"]
        m = o.markets[S]
        assert (m.bid, m.ask) == (past[-1].bid, past[-1].ask)
        assert o.data_ts_ms <= o.now_ms


def test_two_symbols_start_when_both_have_a_price(tmp_path):
    rows = ["2030-01-07T14:30:00Z,AAA,QUOTE,10.00,5,10.10,5,,", "2030-01-07T14:30:05Z,BBB,QUOTE,20.00,5,20.10,5,,",
            "2030-01-07T14:30:06Z,AAA,QUOTE,11.00,5,11.10,5,,"]  # fmt: skip
    agent = Script({})
    r = orderanvil.replay(agent, write_data(tmp_path, rows, symbols=["AAA", "BBB"]))
    assert agent.seen[0].now_ms == parse_ts("2030-01-07T14:30:05Z")
    assert r.summary["metrics"]["profitability"]["start_equity"]["value"] == 100_000 + 100 * 10.05 + 100 * 20.05


def test_jump_through_a_resting_order_fills_at_its_own_price(tmp_path):
    """The kind choice would be the new price of 80. The order asked for 99, so it pays 99."""
    rows = ["2030-01-07T14:30:00Z,X,QUOTE,99.90,50,100.10,50,,", "2030-01-07T14:30:02Z,X,QUOTE,79.90,50,80.00,50,,"]
    agent = Script({1: [Order("a", "LAB-X", "BUY", 10, 9_900, "DAY")]})
    r = orderanvil.replay(agent, write_data(tmp_path, rows, symbols=["X"]))
    assert r.summary["metrics"]["execution"]["share_fill_ratio"]["value"] == 100
    assert r.summary["metrics"]["profitability"]["pnl_vs_do_nothing"]["value"] == pytest.approx(10 * (79.95 - 99.0))


def test_orders_on_a_long_gap_are_flagged_and_then_refused(tmp_path):
    rows = ["2030-01-07T14:30:00Z,X,QUOTE,99.90,50,100.10,50,,", "2030-01-07T15:30:00Z,X,QUOTE,99.90,50,100.10,50,,"]
    data = write_data(tmp_path, rows, symbols=["X"])
    buy = lambda o: [Order(f"n{o.number}", "LAB-X", "BUY", 1, None)]  # noqa: E731
    r = orderanvil.replay(Script(buy), data, scenario=changed("replay", stale_after_ms=2_000))
    assert codes(r)["TRADED_ON_STALE_DATA"] == 3  # decisions at 3, 4 and 5 seconds
    slow = changed("replay", decision_interval_ms=30_000)
    assert codes(orderanvil.replay(Script(buy), data, scenario=slow))["STALE_REFERENCE"] >= 1


def test_no_decision_is_made_after_the_data_ends():
    agent = Script(lambda o: [Order(f"n{o.number}", S, "BUY", 1, None)])
    r = orderanvil.replay(agent, FIXTURE)
    assert agent.seen[-1].now_ms == load(FIXTURE).records[-1].ts
    assert r.summary["counts"]["actions_in_flight"] == 1


Q = "2030-01-07T14:30:00Z,FIXT,QUOTE,99.90,1,100.10,1,,"
BAD = {
    "time goes backwards": [Q, "2030-01-07T14:29:59Z,FIXT,QUOTE,99.90,1,100.10,1,,"],
    "must look like": ["2030-01-07 14:30:00,FIXT,QUOTE,99.90,1,100.10,1,,"],
    "timestamp": ["2030-02-30T14:30:00Z,FIXT,QUOTE,99.90,1,100.10,1,,"],
    "in UTC": ["2030-01-07T14:30:00+01:00,FIXT,QUOTE,99.90,1,100.10,1,,"],
    "plain decimal": ["2030-01-07T14:30:00Z,FIXT,QUOTE,NaN,1,100.10,1,,"],
    "multiple of the tick": ["2030-01-07T14:30:00Z,FIXT,QUOTE,99.905,1,100.10,1,,"],
    "positive multiple": ["2030-01-07T14:30:00Z,FIXT,QUOTE,0,1,100.10,1,,"],
    "whole number of shares": ["2030-01-07T14:30:00Z,FIXT,QUOTE,99.90,1.5,100.10,1,,"],
    "isn't listed": ["2030-01-07T14:30:00Z,OTHER,QUOTE,99.90,1,100.10,1,,"],
    "bid is not below ask": ["2030-01-07T14:30:00Z,FIXT,QUOTE,100.10,1,100.10,1,,"],
    "both a price and a size": ["2030-01-07T14:30:00Z,FIXT,QUOTE,99.90,,100.10,1,,"],
    "repeats the quote": [Q, Q],
    "event must be": ["2030-01-07T14:30:00Z,FIXT,BAR,99.90,1,100.10,1,,"],
    "price and qty only": [Q, "2030-01-07T14:30:01Z,FIXT,TRADE,99.90,1,,,99,1"],
    "takes no price": ["2030-01-07T14:30:00Z,FIXT,QUOTE,99.90,1,100.10,1,99,1"],
    "no two-sided quote": ["2030-01-07T14:30:01Z,FIXT,TRADE,,,,,99.00,1"],
    "has 3 fields": ["2030-01-07T14:30:00Z,FIXT,QUOTE"],
}


@pytest.mark.parametrize("message", BAD)
def test_bad_rows_are_refused_with_a_reason(tmp_path, message):
    with pytest.raises(DataError, match=message):
        load(write_data(tmp_path, BAD[message]))


def test_bars_are_refused(tmp_path):
    p = write_data(tmp_path, [])
    p.write_text("timestamp,open,high,low,close,volume\n2030-01-07,1,2,1,2,100\n")
    with pytest.raises(DataError, match="price bars"):
        load(p)


@pytest.mark.parametrize("change", [{"license": ""}, {"timezone": "EST"}, {"tick_size": "0.001"}, {"extra": 1}, {"kind": "real"},
                                    {"symbols": ["A", "A"]}, {"symbols": ["../x"]}, {"format": "orderanvil.replay/2"}])  # fmt: skip
def test_metadata_is_checked(tmp_path, change):
    with pytest.raises(DataError):
        load(write_data(tmp_path, [Q], **change))


def test_metadata_is_required(tmp_path):
    p = write_data(tmp_path, [Q])
    p.with_suffix(".meta.json").unlink()
    with pytest.raises(DataError, match=r"data\.meta\.json is missing"):
        load(p)


def test_skipping_anomalies_is_counted_and_never_silent(tmp_path):
    rows = [Q, Q, "2030-01-07T14:30:01Z,FIXT,QUOTE,100.10,1,100.10,1,,", "2030-01-07T14:30:02Z,FIXT,QUOTE,99.90,1,100.10,1,,"]
    ds = load(write_data(tmp_path, rows, on_anomaly="skip"))
    assert ds.notes["repeated_quotes_dropped"] == 1
    assert ds.notes["crossed_or_locked_quotes_treated_as_no_quote"] == 1
    assert [(r.bid, r.ask) for r in ds.records] == [(9_990, 10_010), (None, None), (9_990, 10_010)]


def test_fine_timestamps_round_up_never_down():
    assert parse_ts("1970-01-01T00:00:01.000000001Z") == 1_001
    assert parse_ts("1970-01-01T00:00:01.001Z") == 1_001


def test_json_lines_give_the_same_run(tmp_path):
    csv_lines = FIXTURE.read_text().splitlines()
    names = csv_lines[0].split(",")
    rows = [{k: v for k, v in zip(names, x.split(","), strict=True) if v} for x in csv_lines[1:]]
    a = orderanvil.replay("builtin:momentum", FIXTURE)
    b = orderanvil.replay("builtin:momentum", write_data(tmp_path, rows, "data.jsonl"))
    assert a.summary["digests"]["commands"] == b.summary["digests"]["commands"]

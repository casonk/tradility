"""Read-only option chains and straddle costs."""

from __future__ import annotations

from datetime import date

import pytest

from tests.test_trading import POLICY
from tradility import options
from tradility import trading as t


def contract(bid, ask, **kw):
    return [{"symbol": "AAPL X", "bid": bid, "ask": ask, "volatility": -999.0, **kw}]


CHAIN = {
    "underlyingPrice": 101.5,
    "callExpDateMap": {
        "2026-12-18:28": {"105.0": contract(1, 1.5), "100.0": contract(3, 3.5)},
        "2027-01-15:56": {"100.0": contract(4, 4.5)},
    },
    "putExpDateMap": {"2026-12-18:28": {"100.0": contract(1.9, 2.0), "105.0": contract(0, 0)}},
}


def trader(tmp_path, reply, status=200, policy=POLICY):
    seen = []

    def send(method, url, headers, body):
        seen.append((method, url))
        return status, {}, reply

    brokers = {"schwab": lambda: t.SchwabTrader("tok", send)}
    built = t.Trader(policy, brokers, t.Audit(tmp_path / "a.jsonl"))
    built.seen = seen
    return built


def test_the_chain_is_sorted_and_each_full_strike_prices_a_straddle(tmp_path):
    subject = trader(tmp_path, CHAIN)
    found = subject.option_chain("AAPL")
    assert [e["expiry"] for e in found["expiries"]] == ["2026-12-18", "2027-01-15"]
    low, high = found["expiries"][0]["strikes"]
    assert low["straddle"] == {
        "premium": 5.5,
        "cost": 550.0,
        "breakeven_low": 94.5,
        "breakeven_high": 105.5,
    }
    assert low["call"]["implied_volatility"] is None
    assert high["straddle"] is None  # the put has no ask
    assert found["expiries"][1]["strikes"][0]["straddle"] is None  # no put at all
    assert [m for m, _ in subject.seen] == ["GET"]


def test_the_request_is_bounded(tmp_path):
    seen = []

    def send(method, url, headers, body):
        seen.append(url)
        return 200, {}, CHAIN

    options.schwab_chain("AAPL", send, {}, date(2026, 11, 20))
    assert "fromDate=2026-11-20" in seen[0] and "toDate=2027-01-19" in seen[0]
    assert "strikeCount=8" in seen[0]


def test_refusals(tmp_path):
    with pytest.raises(t.TradingError, match="no option chain"):
        trader(tmp_path, {}, 200).option_chain("AAPL")
    with pytest.raises(t.TradingError, match="no option chain"):
        trader(tmp_path, CHAIN, 500).option_chain("AAPL")
    with pytest.raises(t.TradingError, match="coins"):
        trader(tmp_path, CHAIN).option_chain("BTC-USD")
    with pytest.raises(t.TradingError, match="turned off"):
        trader(tmp_path, CHAIN, policy=t.Policy()).option_chain("AAPL")

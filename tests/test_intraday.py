"""Session VWAP from intraday bars, through the trader service."""

from __future__ import annotations

from datetime import UTC, datetime
from urllib.error import URLError

import pandas as pd
import pytest

from tests.test_trading import POLICY
from tradility import intraday
from tradility import trading as t


def ms(text):
    return int(datetime.fromisoformat(text).replace(tzinfo=UTC).timestamp() * 1000)


def bar(when, price, volume):
    return {
        "datetime": ms(when),
        "open": price,
        "high": price + 3,
        "low": price - 3,
        "close": price,
        "volume": volume,
    }


def send_of(candles, status=200):
    seen = []

    def send(method, url, headers, body):
        seen.append((method, url))
        return status, {}, {"candles": candles}

    send.seen = seen
    return send


def trader(tmp_path, send, policy=POLICY):
    brokers = {"schwab": lambda: t.SchwabTrader("tok", send)}
    return t.Trader(policy, brokers, t.Audit(tmp_path / "a.jsonl"))


def test_only_the_newest_session_is_weighted_by_volume(tmp_path):
    send = send_of(
        [
            bar("2026-11-19T15:00", 500, 999),  # the day before
            bar("2026-11-20T15:00", 100, 100),
            bar("2026-11-20T15:05", 110, 300),
        ]
    )
    found = trader(tmp_path, send).session_vwap("aapl")
    assert found["vwap"] == 107.5 and found["session"] == "2026-11-20" and found["bars"] == 2
    assert found["signal"] == "above" and found["last_price"] == 110
    assert "frequencyType=minute" in send.seen[0][1] and all(m == "GET" for m, _ in send.seen)


def test_refusals_and_empty_replies(tmp_path):
    with pytest.raises(t.TradingError, match="turned off"):
        trader(tmp_path, send_of([]), t.Policy()).session_vwap("AAPL")
    with pytest.raises(t.TradingError, match="allowlist"):
        trader(tmp_path, send_of([])).session_vwap("MSFT")
    for send in (send_of([]), send_of([], 500), send_of([bar("2026-11-20T15:00", 1, 0)])):
        with pytest.raises(t.TradingError, match="no intraday bars"):
            trader(tmp_path, send).session_vwap("AAPL")
    assert intraday.session_vwap(pd.DataFrame()) is None


def test_a_coin_session_starts_at_midnight_utc(tmp_path, monkeypatch):
    urls = []

    def get(url):
        urls.append(url)
        return [[ms("2026-11-20T00:00"), "10", "10", "10", "10", "2"]]

    now = datetime(2026, 11, 20, 13, tzinfo=UTC)
    found = intraday.binance_session("BTC-USD", get, now)
    assert found["vwap"] == 10 and found["source"] == "binance"
    assert f"startTime={ms('2026-11-20T00:00')}" in urls[0] and "interval=5m" in urls[0]

    def fail(_ticker):
        raise URLError("offline")

    monkeypatch.setattr(intraday, "binance_session", fail)
    with pytest.raises(t.TradingError, match="unavailable"):
        trader(tmp_path, send_of([])).session_vwap("BTC-USD")

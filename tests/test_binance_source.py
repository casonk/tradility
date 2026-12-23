"""Binance.US candles: paging, the pairs that are refused, and the fallback to Yahoo."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from urllib.error import URLError
from urllib.parse import parse_qs, urlsplit

import pandas as pd

from tradility import fetch
from tradility.sources import binance

NOW = datetime(2026, 11, 20, 12, tzinfo=UTC)


def candle(when, close=10.0):
    ms = int(when.timestamp() * 1000)
    return [ms, str(close), str(close + 1), str(close - 1), str(close), "5", ms + 1]


def exchange(days, end=NOW, seen=None):
    """A fake klines endpoint holding one candle a day, served from startTime in pages."""
    candles = [candle(end - timedelta(days=i)) for i in range(days - 1, -1, -1)]

    def get(url):
        query = parse_qs(urlsplit(url).query)
        if seen is not None:
            seen.append(query)
        start, limit = int(query["startTime"][0]), int(query["limit"][0])
        return [c for c in candles if c[0] >= start][:limit]

    return get


def test_pages_are_read_until_one_comes_back_short():
    seen = []
    result = binance.fetch_binance_ohlcv(["BTC-USD"], "5y", get=exchange(2500, seen=seen), now=NOW)[
        "BTC-USD"
    ]
    assert result.ok and len(result.df) == 1827 and len(seen) == 2
    assert seen[0]["symbol"] == ["BTCUSD"] and seen[0]["interval"] == ["1d"]
    assert list(result.df.columns) == ["Open", "High", "Low", "Close", "Volume"]


def test_unlisted_stale_new_and_failing_pairs_are_errors():
    def run(get, period="5y"):
        return binance.fetch_binance_ohlcv(["X-USD"], period, get=get, now=NOW)["X-USD"]

    def fail(_url):
        raise URLError("offline")

    assert run(lambda _url: []).error == "no data returned"
    assert run(exchange(400, end=NOW - timedelta(days=10))).error.endswith("stale")
    assert run(exchange(50)).error.endswith("too short")
    assert run(exchange(50), "30d").ok
    assert run(fail).error == "Binance.US request failed"
    assert run(lambda _url: {"code": -1121}).error == "Binance.US request failed"
    assert binance.candles_to_frame([["x"], None, candle(NOW)]).shape == (1, 5)


def test_coins_come_from_binance_and_fall_back_to_yahoo(monkeypatch):
    frame = pd.DataFrame({"Close": [1.0]}, index=pd.DatetimeIndex(["2026-11-20"]))
    monkeypatch.setattr(
        fetch,
        "fetch_binance_ohlcv",
        lambda tickers, **_kw: {
            "BTC-USD": binance.BinanceOHLCVResult("BTC-USD", df=frame),
            "XYZ-USD": binance.BinanceOHLCVResult("XYZ-USD", error="no data returned"),
        },
    )
    asked = []
    monkeypatch.setattr(
        fetch,
        "_fetch_yfinance_ohlcv",
        lambda tickers, **_kw: (
            asked.extend(tickers)
            or {t: fetch.OHLCVResult(ticker=t, df=frame, source="yfinance") for t in tickers}
        ),
    )
    found = fetch.fetch_ohlcv(["BTC-USD", "XYZ-USD"], schwab_tickers=set())
    assert found["BTC-USD"].source == "binance" and found["BTC-USD"].dividend_adjusted
    assert asked == ["XYZ-USD"]
    assert found["XYZ-USD"].fallback_reason == "Binance.US fetch failed: no data returned"
    only = fetch.fetch_ohlcv(["BTC-USD", "AAPL"], source="binance")
    assert only["BTC-USD"].ok and only["AAPL"].error == "not a Binance.US coin"

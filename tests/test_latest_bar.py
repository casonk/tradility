"""Schwab posts the day's candle late; the finished session is filled from Yahoo."""

from __future__ import annotations

from datetime import date, datetime
from zoneinfo import ZoneInfo

import pandas as pd
import pytest

from tradility import fetch

NY = ZoneInfo("America/New_York")
FRIDAY_EVENING = datetime(2026, 11, 20, 16, 30, tzinfo=NY)


def frame(*days, close=10.0, hour=6):
    return pd.DataFrame(
        {"Open": close, "High": close, "Low": close, "Close": close, "Volume": 100},
        index=pd.DatetimeIndex([f"{d} {hour:02d}:00" for d in days]),
    )


@pytest.mark.parametrize(
    ("now", "expected"),
    [
        (FRIDAY_EVENING, date(2026, 11, 20)),
        (datetime(2026, 11, 20, 11, tzinfo=NY), date(2026, 11, 19)),
        (datetime(2026, 11, 22, 18, tzinfo=NY), date(2026, 11, 20)),
        (datetime(2026, 11, 23, 9, tzinfo=NY), date(2026, 11, 20)),
    ],
)
def test_the_last_completed_session(now, expected):
    assert fetch.last_completed_session(now) == expected


def results():
    return {
        "LATE": fetch.OHLCVResult("LATE", df=frame("2026-11-18", "2026-11-19"), source="schwab"),
        "CURRENT": fetch.OHLCVResult("CURRENT", df=frame("2026-11-20"), source="schwab"),
        "HALTED": fetch.OHLCVResult("HALTED", df=frame("2026-10-01"), source="schwab"),
        "COIN": fetch.OHLCVResult("COIN", df=frame("2026-11-18"), source="binance"),
    }


def test_only_a_lagging_schwab_series_gains_the_missing_sessions():
    found, asked = results(), []

    def recent(tickers):
        asked.extend(tickers)
        return {"LATE": frame("2026-11-19", "2026-11-20", "2026-11-23", close=12.0, hour=0)}

    fetch._fill_latest_bars(found, recent, FRIDAY_EVENING)
    assert asked == ["LATE"]
    late = found["LATE"]
    assert [d.date().day for d in late.df.index] == [18, 19, 20]
    assert late.df["Close"].tolist() == [10.0, 10.0, 12.0] and late.last_bar_source == "yfinance"
    assert not found["CURRENT"].last_bar_source and len(found["HALTED"].df) == 1


@pytest.mark.parametrize("reply", [{}, {"LATE": frame("2026-11-19", hour=0)}])
def test_nothing_newer_leaves_the_series_alone(reply):
    found = results()
    fetch._fill_latest_bars(found, lambda _t: reply, FRIDAY_EVENING)
    assert len(found["LATE"].df) == 2 and not found["LATE"].last_bar_source


def test_the_recent_bars_request_is_one_raw_batch(monkeypatch):
    seen = {}

    def download(tickers, **kwargs):
        seen.update(kwargs, tickers=tickers)
        return pd.concat({"AAPL": frame("2026-11-20", hour=0)}, axis=1)

    monkeypatch.setattr(fetch.yf, "download", download)
    assert list(fetch.fetch_yfinance_recent(["AAPL", "GONE"])) == ["AAPL"]
    assert seen["auto_adjust"] is False and seen["tickers"] == ["AAPL", "GONE"]

    def fail(*_args, **_kwargs):
        raise OSError("offline")

    monkeypatch.setattr(fetch.yf, "download", fail)
    assert fetch.fetch_yfinance_recent(["AAPL"]) == {}

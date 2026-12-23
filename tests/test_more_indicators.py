"""The later indicators: each against a hand-checkable series, and live matching the full history."""

from __future__ import annotations

import pandas as pd
import pytest

from tradility import indicators as ind
from tradility.analyze import indicator_fields, live_bars
from tradility.live import live_indicators


def bars(n=600):
    index = pd.date_range("2024-01-01", periods=n, freq="B")
    close = pd.Series([100 + (i % 37) * 0.7 + i * 0.05 for i in range(n)], index=index)
    return pd.DataFrame(
        {
            "Open": close,
            "High": close + 1,
            "Low": close - 1,
            "Close": close,
            "Volume": [1000.0 + i % 11 for i in range(n)],
        }
    )


def fields_of(df):
    return indicator_fields(df["Close"], df["High"], df["Low"], df["Volume"])


def live_of(df):
    """The live fields for df's last bar, from a record stored up to that bar."""
    record = {"live_bars": live_bars(df)}
    day = record["live_bars"]["date"]
    return live_indicators(record, float(df["Close"].iloc[-1]), today={day})


def test_ema_is_the_recursive_form():
    assert ind.ema(pd.Series([2.0, 4.0, 8.0]), 3).iloc[-1] == pytest.approx(5.5)


def test_moving_averages_are_exported_and_live_matches_the_full_history():
    df = bars()
    full, live = fields_of(df), live_of(df)
    for key in ("sma_20", "ema_20", "ema_50", "ema_200"):
        assert full[key] is not None
        assert live[key] == pytest.approx(full[key], abs=1e-3), key
    assert full["sma_20"] == pytest.approx(df["Close"].tail(20).mean(), abs=1e-4)
    assert fields_of(bars(30))["ema_50"] is None


def test_macd_names_the_side_and_the_crossover():
    assert ind.macd_signal(pd.Series([-1.0, 0.5])) == "bullish_cross"
    assert ind.macd_signal(pd.Series([0.5, -0.5])) == "bearish_cross"
    assert ind.macd_signal(pd.Series([0.5, 0.6])) == "bullish"
    assert ind.macd_signal(pd.Series([float("nan")])) == "unknown"
    rising = pd.Series([float(i * i) for i in range(1, 80)])
    line, average, histogram = ind.macd(rising)
    assert line.iloc[-1] > average.iloc[-1] > 0
    assert histogram.iloc[-1] == pytest.approx(line.iloc[-1] - average.iloc[-1])


def test_live_macd_matches_the_full_history():
    df = bars()
    for key in ("macd", "macd_signal_line", "macd_histogram"):
        assert live_of(df)[key] == pytest.approx(fields_of(df)[key], abs=1e-3), key


def test_bollinger_bands_are_two_population_deviations_about_the_mean():
    close = pd.Series([1.0, 3.0] * 10)
    upper, middle, lower = (band.iloc[-1] for band in ind.bollinger(close))
    assert (upper, middle, lower) == pytest.approx((4.0, 2.0, 0.0))
    assert ind.bollinger_signal(4.1, upper, lower) == "above"
    assert ind.bollinger_signal(-0.1, upper, lower) == "below"
    assert ind.bollinger_signal(2.0, upper, lower) == "inside"
    assert ind.bollinger_signal(2.0, None, lower) == "unknown"
    assert fields_of(bars())["bb_signal"] in {"above", "below", "inside"}


def test_atr_counts_the_gap_from_the_previous_close():
    close = pd.Series([10.0] * 14 + [20.0])
    high, low = close + 1, close - 1
    values = ind.atr(high, low, close)
    assert values.iloc[13] == pytest.approx(2.0)
    assert values.iloc[14] == pytest.approx(2.0 + (11.0 - 2.0) / 14)  # true range 21 - 10
    df = bars()
    full = fields_of(df)
    assert live_of(df)["atr_14"] == pytest.approx(full["atr_14"], rel=0.05)
    assert full["atr_14_pct"] == pytest.approx(
        full["atr_14"] / df["Close"].iloc[-1] * 100, abs=0.01
    )
    assert "atr_14" not in indicator_fields(df["Close"], None, None, None)


def test_obv_adds_up_days_and_takes_off_down_days():
    close = pd.Series([10.0, 11.0, 10.0, 10.0, 12.0])
    volume = pd.Series([5.0, 10.0, 4.0, 7.0, float("nan")])
    assert ind.obv(close, volume).tolist() == [0.0, 10.0, 6.0, 6.0, 6.0]
    assert ind.obv_trend(5.0, 1.0) == "confirms_up"
    assert ind.obv_trend(-5.0, -1.0) == "confirms_down"
    assert ind.obv_trend(5.0, -1.0) == "diverges_up"
    assert ind.obv_trend(-5.0, 1.0) == "diverges_down"
    assert ind.obv_trend(0.0, 1.0) == "flat"
    assert ind.obv_trend(None, 1.0) == "unknown"


def test_the_live_obv_change_matches_the_full_history():
    df = bars()
    full, live = fields_of(df), live_of(df)
    assert live["obv_change_20"] == pytest.approx(full["obv_change_20"])
    assert live["obv_signal"] == full["obv_signal"]

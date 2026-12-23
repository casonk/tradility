"""Technical indicator calculations: RSI, VWAP, and long-term trend."""

from __future__ import annotations

import pandas as pd


def sma(close: pd.Series, period: int) -> pd.Series:
    """Compute a simple moving average over closing prices."""
    return close.rolling(period, min_periods=period).mean()


def ema(close: pd.Series, period: int) -> pd.Series:
    """Exponential moving average (span ``period``, recursive form, as charting platforms draw it)."""
    return close.ewm(span=period, adjust=False, min_periods=period).mean()


def macd(
    close: pd.Series, fast: int = 12, slow: int = 26, signal: int = 9
) -> tuple[pd.Series, pd.Series, pd.Series]:
    """MACD line (fast EMA minus slow EMA), its signal line and the histogram between them."""
    line = ema(close, fast) - ema(close, slow)
    signal_line = line.ewm(span=signal, adjust=False, min_periods=signal).mean()
    return line, signal_line, line - signal_line


def macd_signal(histogram: pd.Series) -> str:
    """Which side of its signal line MACD is on, naming a crossover made on the last bar."""
    last = histogram.tail(2).tolist()
    if not last or pd.isna(last[-1]):
        return "unknown"
    side = "bullish" if last[-1] > 0 else "bearish" if last[-1] < 0 else "flat"
    previous = last[0] if len(last) == 2 else float("nan")
    crossed = (side == "bullish" and previous <= 0) or (side == "bearish" and previous >= 0)
    return f"{side}_cross" if crossed else side


def bollinger(
    close: pd.Series, period: int = 20, width: float = 2.0
) -> tuple[pd.Series, pd.Series, pd.Series]:
    """Upper, middle and lower Bollinger Bands: the SMA plus and minus ``width`` standard deviations."""
    middle = sma(close, period)
    spread = close.rolling(period, min_periods=period).std(ddof=0) * width
    return middle + spread, middle, middle - spread


def bollinger_signal(price: float | None, upper: float | None, lower: float | None) -> str:
    """Whether the price is above, below or inside the bands."""
    if any(value is None or pd.isna(value) for value in (price, upper, lower)):
        return "unknown"
    return "above" if price > upper else "below" if price < lower else "inside"


def atr(high: pd.Series, low: pd.Series, close: pd.Series, period: int = 14) -> pd.Series:
    """Wilder's Average True Range; the true range includes the gap from the previous close."""
    previous = close.shift()
    true_range = pd.concat(
        [high - low, (high - previous).abs(), (low - previous).abs()], axis=1
    ).max(axis=1)
    # a bar without a high and low has no range, even when there is a previous close
    true_range = true_range.where(high.notna() & low.notna())
    return true_range.ewm(alpha=1 / period, adjust=False, min_periods=period).mean()


def obv(close: pd.Series, volume: pd.Series) -> pd.Series:
    """On-Balance Volume: volume added on an up close and taken off on a down close."""
    direction = close.diff()
    sign = (direction > 0).astype(float) - (direction < 0).astype(float)
    return (sign * volume.fillna(0)).cumsum()


def obv_trend(change: float | None, price_change: float | None) -> str:
    """Whether volume confirms the price move over the same window, or diverges from it."""
    if change is None or price_change is None or change == 0 or price_change == 0:
        return "unknown" if change is None or price_change is None else "flat"
    if (change > 0) == (price_change > 0):
        return "confirms_up" if change > 0 else "confirms_down"
    return "diverges_up" if change > 0 else "diverges_down"


def long_term_trend_signal(
    last_price: float | None,
    sma_short: float | None,
    sma_long: float | None,
) -> str:
    """Classify price and the 50/200-day moving-average relationship."""
    values = (last_price, sma_short, sma_long)
    if any(value is None or pd.isna(value) for value in values):
        return "unknown"
    if sma_short > sma_long and last_price > sma_long:
        return "bullish"
    if sma_short < sma_long and last_price < sma_long:
        return "bearish"
    return "mixed"


def rsi(close: pd.Series, period: int = 14) -> pd.Series:
    """Compute Wilder's RSI over a closing price series.

    Uses exponential smoothing with com=period-1 to match the standard
    Wilder smoothing (equivalent to alpha=1/period).
    Returns a Series of the same index with values in [0, 100].
    """
    delta = close.diff()
    gain = delta.clip(lower=0)
    loss = -delta.clip(upper=0)
    avg_gain = gain.ewm(com=period - 1, min_periods=period).mean()
    avg_loss = loss.ewm(com=period - 1, min_periods=period).mean()
    # When avg_loss is 0 and avg_gain > 0 → RSI = 100 (all gains, no losses).
    # Replace 0 avg_loss with NaN only for the RS division; patch the result after.
    rs = avg_gain / avg_loss.replace(0, float("nan"))
    result = 100 - (100 / (1 + rs))
    all_gain_mask = (avg_loss == 0) & avg_gain.notna() & (avg_gain > 0)
    result = result.where(~all_gain_mask, other=100.0)
    all_loss_mask = (avg_gain == 0) & avg_loss.notna() & (avg_loss > 0)
    result = result.where(~all_loss_mask, other=0.0)
    return result


def rsi_signal(value: float | None) -> str:
    """Classify an RSI value into oversold / neutral / overbought."""
    if value is None or pd.isna(value):
        return "unknown"
    if value <= 30:
        return "oversold"
    if value >= 70:
        return "overbought"
    return "neutral"


def vwap(
    high: pd.Series,
    low: pd.Series,
    close: pd.Series,
    volume: pd.Series,
    period: int = 20,
) -> pd.Series:
    """Compute rolling VWAP over daily bars.

    True intraday VWAP resets each session; for daily bar data this is a
    rolling-window proxy: sum(typical_price * volume) / sum(volume) over
    the trailing `period` bars.

    typical_price = (High + Low + Close) / 3
    """
    typical_price = (high + low + close) / 3
    tp_vol = typical_price * volume
    return (
        tp_vol.rolling(period, min_periods=period).sum()
        / volume.rolling(period, min_periods=period).sum()
    )


def vwap_signal(last_price: float | None, vwap_value: float | None, tol: float = 0.005) -> str:
    """Classify price relative to VWAP.

    tol: fractional tolerance band around VWAP considered 'at' (default 0.5%).
    """
    if last_price is None or vwap_value is None:
        return "unknown"
    if pd.isna(last_price) or pd.isna(vwap_value):
        return "unknown"
    if vwap_value == 0:
        return "unknown"
    ratio = (last_price - vwap_value) / vwap_value
    if abs(ratio) <= tol:
        return "at"
    return "above" if ratio > 0 else "below"

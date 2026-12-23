"""Move a ticker's indicators with a live price, using the bars the analysis stored."""

from __future__ import annotations

from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

import pandas as pd

from tradility._compat import UTC
from tradility.analyze import indicator_fields
from tradility.fundamentals import repriced_fields

NEW_YORK = ZoneInfo("America/New_York")


def today_dates() -> set[str]:
    now = datetime.now(UTC)
    return {now.date().isoformat(), now.astimezone(NEW_YORK).date().isoformat()}


def _number(value: Any, default: float = float("nan")) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return default
    return number if number == number else default


def live_indicators(
    record: dict[str, Any],
    price: float,
    day: dict[str, float] | None = None,
    today: set[str] | None = None,
) -> dict[str, Any] | None:
    """Indicator fields as if today's bar closed at ``price``; None when the bars are missing.

    A last stored bar dated today is the market's own in-progress bar, so it is replaced, not
    followed by a second one. ``day`` may carry the session's ``high``, ``low`` and ``volume``;
    without them a new bar has no volume and VWAP keeps its stored values.
    """
    bars = record.get("live_bars")
    if not isinstance(bars, dict) or not bars.get("close") or not price > 0:
        return None
    close = [float(v) for v in bars["close"] if v is not None]
    high, low, volume = ([_number(v) for v in bars.get(k) or []] for k in ("high", "low", "volume"))
    # an exported bar may lack a high, low or volume (written as null): use its close, and no volume
    for arrays in (high, low):
        for i, value in enumerate(arrays):
            arrays[i] = _number(value, close[len(close) - len(arrays) + i])
    volume = [_number(v, 0.0) for v in volume]
    day = day or {}
    if bars.get("date") in (today if today is not None else today_dates()):
        close[-1] = price
        if high:
            high[-1] = max(float(day.get("high") or 0), high[-1], price)
            low[-1] = min(float(day.get("low") or price), low[-1], price)
            volume[-1] = max(float(day.get("volume") or 0), volume[-1])
        have_volume = bool(high)
    else:
        close.append(price)
        have_volume = bool(day.get("high") and day.get("low") and day.get("volume") and high)
        if have_volume:
            high.append(max(float(day["high"]), price))
            low.append(min(float(day["low"]), price))
            volume.append(float(day["volume"]))
    series = pd.Series(close, dtype="float64")
    seed = bars.get("ema_seed")
    if have_volume:
        n = len(high)
        # the OHLC arrays cover the latest bars only; align them to the end of the close series
        fields = indicator_fields(
            series,
            pd.Series([float("nan")] * (len(series) - n) + high),
            pd.Series([float("nan")] * (len(series) - n) + low),
            pd.Series([float("nan")] * (len(series) - n) + volume),
            ema_seed=seed,
        )
    else:
        stored = (record.get("indicator_variants") or {}).get("vwap") or {}
        fields = indicator_fields(series, None, None, None, fallback_vwap=stored, ema_seed=seed)
    return {"last_price": round(price, 4), **fields, **repriced_fields(record, price)}

"""Session VWAP from intraday bars.

The daily ``vwap_20`` is a rolling proxy. This is the figure a charting platform draws: typical
price times volume, summed from the start of the session. A stock's session is the newest regular
New York trading day Schwab has five-minute bars for; a coin trades all day, so its session starts
at midnight UTC (Binance.US bars).
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

import pandas as pd

from tradility.indicators import vwap_signal
from tradility.orders import SCHWAB_BASE
from tradility.sources import binance
from tradility.sources.schwab import _candles_to_frame

NEW_YORK = ZoneInfo("America/New_York")
BAR_MINUTES = 5

Send = Callable[[str, str, dict[str, str], bytes | None], tuple[int, dict[str, str], Any]]


def session_vwap(frame: pd.DataFrame) -> dict[str, Any] | None:
    """VWAP over every bar of one session; None when nothing traded."""
    if frame.empty:
        return None
    volume = frame["Volume"].fillna(0)
    total = float(volume.sum())
    if total <= 0:
        return None
    typical = (frame["High"] + frame["Low"] + frame["Close"]) / 3
    value = float((typical * volume).sum() / total)
    last = float(frame["Close"].iloc[-1])
    return {
        "vwap": round(value, 4),
        "last_price": round(last, 4),
        "signal": vwap_signal(last, value),
        "volume": total,
        "bars": len(frame),
        "bar_minutes": BAR_MINUTES,
    }


def schwab_session(ticker: str, send: Send, headers: dict[str, str]) -> dict[str, Any] | None:
    query = urlencode(
        {
            "symbol": ticker,
            "periodType": "day",
            "period": 1,
            "frequencyType": "minute",
            "frequency": BAR_MINUTES,
            "needExtendedHoursData": "false",
        }
    )
    status, _, payload = send(
        "GET", f"{SCHWAB_BASE}/marketdata/v1/pricehistory?{query}", headers, None
    )
    if status != 200:
        return None
    frame = _candles_to_frame(payload)
    if frame.empty:
        return None
    days = frame.index.tz_localize(UTC).tz_convert(NEW_YORK).date
    found = session_vwap(frame[days == days[-1]])
    return found and {**found, "session": days[-1].isoformat(), "source": "schwab"}


def binance_session(
    ticker: str, get: binance.GetJson = binance.get_json, now: datetime | None = None
) -> dict[str, Any] | None:
    midnight = (now or datetime.now(UTC)).replace(hour=0, minute=0, second=0, microsecond=0)
    candles = binance.klines(binance.symbol_for(ticker), f"{BAR_MINUTES}m", midnight, get)
    found = session_vwap(binance.candles_to_frame(candles))
    return found and {**found, "session": midnight.date().isoformat(), "source": "binance"}

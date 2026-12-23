"""Binance.US daily candles for coins, from the public market-data API (no key, read-only)."""

from __future__ import annotations

import json
import math
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

import pandas as pd

from tradility.orders import BINANCE_BASE

PAGE_LIMIT = 1000
# A pair whose newest candle is older than this has stopped trading there.
STALE_AFTER = timedelta(days=3)
# Fewer daily bars than this (for a longer lookback) means a recent listing with too little history.
MIN_BARS = 200

GetJson = Callable[[str], Any]


@dataclass
class BinanceOHLCVResult:
    ticker: str
    df: pd.DataFrame = field(default_factory=pd.DataFrame)
    error: str = ""

    @property
    def ok(self) -> bool:
        return not self.error and not self.df.empty


def get_json(url: str, timeout: int = 30) -> Any:
    request = Request(url, headers={"Accept": "application/json", "User-Agent": "tradility/0.2"})
    with urlopen(request, timeout=timeout) as response:  # noqa: S310
        return json.loads(response.read().decode("utf-8"))


def symbol_for(ticker: str) -> str:
    """``BTC-USD`` is the ``BTCUSD`` pair."""
    return ticker.strip().upper().removesuffix("-USD") + "USD"


def candles_to_frame(candles: list[Any]) -> pd.DataFrame:
    """Kline rows ``[open time ms, open, high, low, close, volume, ...]`` as a date-indexed frame."""
    rows, index = [], []
    for candle in candles:
        try:
            values = [float(v) for v in candle[1:6]]
            stamp = datetime.fromtimestamp(int(candle[0]) / 1000, UTC).replace(tzinfo=None)
        except (TypeError, ValueError, IndexError, OverflowError):
            continue
        if len(values) == 5 and all(math.isfinite(v) for v in values) and values[3] > 0:
            rows.append(values)
            index.append(stamp)
    if not rows:
        return pd.DataFrame()
    frame = pd.DataFrame(
        rows, index=pd.DatetimeIndex(index), columns=["Open", "High", "Low", "Close", "Volume"]
    )
    return frame[~frame.index.duplicated(keep="last")].sort_index()


def klines(symbol: str, interval: str, start: datetime, get: GetJson = get_json) -> list[Any]:
    """Every candle from ``start`` to now, a page at a time."""
    found: list[Any] = []
    since = int(start.timestamp() * 1000)
    while True:
        query = urlencode(
            {"symbol": symbol, "interval": interval, "startTime": since, "limit": PAGE_LIMIT}
        )
        page = get(f"{BINANCE_BASE}/api/v3/klines?{query}")
        if not isinstance(page, list):
            raise ValueError("unexpected klines reply")
        found.extend(page)
        if len(page) < PAGE_LIMIT:
            return found
        newest = int(page[-1][0])
        if newest < since:  # never loop on a reply that does not move forward
            return found
        since = newest + 1


def _lookback(history_period: str) -> timedelta:
    if history_period == "max":
        return timedelta(days=365 * 20)
    number = int(history_period[:-1])
    return timedelta(days=number if history_period.endswith("d") else round(number * 365.25))


def fetch_binance_ohlcv(
    tickers: list[str],
    history_period: str = "5y",
    get: GetJson = get_json,
    now: datetime | None = None,
) -> dict[str, BinanceOHLCVResult]:
    """Daily candles per ``XXX-USD`` ticker; a pair that is unlisted, stale or too new is an error."""
    now = now or datetime.now(UTC)
    lookback = _lookback(history_period)
    results: dict[str, BinanceOHLCVResult] = {}
    for ticker in tickers:
        try:
            frame = candles_to_frame(klines(symbol_for(ticker), "1d", now - lookback, get))
        except (HTTPError, URLError, OSError, ValueError, TypeError, IndexError) as exc:
            status = f" HTTP {exc.code}" if isinstance(exc, HTTPError) else ""
            results[ticker] = BinanceOHLCVResult(ticker, error=f"Binance.US request failed{status}")
            continue
        if frame.empty:
            error = "no data returned"
        elif now.replace(tzinfo=None) - frame.index[-1] > STALE_AFTER:
            error = "Binance.US candles are stale"
        elif lookback.days > MIN_BARS and len(frame) < MIN_BARS:
            error = "Binance.US history is too short"
        else:
            results[ticker] = BinanceOHLCVResult(ticker, df=frame)
            continue
        results[ticker] = BinanceOHLCVResult(ticker, error=error)
    return results

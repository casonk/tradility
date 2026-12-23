"""Market-data selection and yfinance fallback."""

from __future__ import annotations

import logging
import os
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pandas as pd
import yfinance as yf

from tradility.dividends import (
    DividendFn,
    adjust_for_dividends,
    fetch_yfinance_dividends,
    load_dividends,
)
from tradility.sources.binance import fetch_binance_ohlcv
from tradility.sources.schwab import fetch_schwab_ohlcv, resolve_access_token

LOGGER = logging.getLogger(__name__)

NEW_YORK = ZoneInfo("America/New_York")
MARKET_CLOSE_HOUR = 16
# A Schwab series further behind than this is halted or delisted, not merely missing today's candle.
MAX_FILL_GAP = timedelta(days=7)


@dataclass
class OHLCVResult:
    ticker: str
    df: pd.DataFrame = field(default_factory=pd.DataFrame)
    error: str = ""
    source: str = ""
    fallback_reason: str = ""
    # True when Close is a total-return series (dividends reinvested), as yfinance's is; False
    # for a raw Schwab close whose dividend history could not be applied.
    dividend_adjusted: bool = False
    adjustment_note: str = ""
    # Where the newest bar came from when it is not ``source``'s own.
    last_bar_source: str = ""

    @property
    def ok(self) -> bool:
        return not self.error and not self.df.empty


def fetch_ohlcv(
    tickers: list[str],
    period_days: int | None = None,
    history_period: str = "5y",
    interval: str = "1d",
    source: str = "auto",
    schwab_tickers: set[str] | None = None,
    schwab_access_token: str = "",
    schwab_token_command: str = "",
    dividend_cache_path: Path | None = None,
    dividends_fn: DividendFn = fetch_yfinance_dividends,
) -> dict[str, OHLCVResult]:
    """Download OHLCV bars, preferring Schwab when configured.

    Returns a dict keyed by uppercase ticker. Each value is an OHLCVResult
    with a DataFrame containing columns: Open, High, Low, Close, Volume.

    ``source=auto`` uses Schwab for eligible equity tickers when an access
    token is available and Binance.US for ``XXX-USD`` coins, then falls back
    ticker-by-ticker to yfinance.

    Schwab bars are raw closes, so with ``dividend_cache_path`` they are dividend-adjusted (see
    :mod:`tradility.dividends`) to match yfinance's total-return bars; without it they stay raw
    and ``dividend_adjusted`` is False.
    """
    normalized_source = source.strip().lower()
    if normalized_source not in {"auto", "schwab", "binance", "yfinance"}:
        raise ValueError("source must be auto, schwab, binance, or yfinance")
    if period_days is not None:
        history_period = f"{period_days}d"
    history_period = normalize_history_period(history_period)
    normalized_tickers = [ticker.strip().upper() for ticker in tickers if ticker.strip()]
    eligible = (
        {ticker.strip().upper() for ticker in schwab_tickers}
        if schwab_tickers is not None
        else set(normalized_tickers)
    )

    results: dict[str, OHLCVResult] = {}
    coins = [t for t in normalized_tickers if t.endswith("-USD")]
    if normalized_source in {"auto", "binance"} and interval == "1d" and coins:
        for ticker, found in fetch_binance_ohlcv(coins, history_period=history_period).items():
            results[ticker] = OHLCVResult(
                ticker=ticker,
                df=found.df,
                error=found.error,
                source="binance",
                dividend_adjusted=not found.error,  # a coin pays no dividends
            )
        eligible -= set(coins) if normalized_source == "auto" else set()
    if normalized_source == "binance":
        for ticker in normalized_tickers:
            results.setdefault(
                ticker,
                OHLCVResult(ticker=ticker, error="not a Binance.US coin", source="binance"),
            )
        return results

    schwab_failure = ""
    if normalized_source in {"auto", "schwab"} and eligible:
        token_resolution = resolve_access_token(
            explicit_token=schwab_access_token
            or os.environ.get("TRADILITY_SCHWAB_ACCESS_TOKEN", ""),
            token_command=schwab_token_command
            or os.environ.get("TRADILITY_SCHWAB_TOKEN_COMMAND", ""),
        )
        if token_resolution.token:
            schwab_results = fetch_schwab_ohlcv(
                sorted(eligible),
                access_token=token_resolution.token,
                history_period=history_period,
                interval=interval,
            )
            for ticker, schwab_result in schwab_results.items():
                results[ticker] = OHLCVResult(
                    ticker=ticker,
                    df=schwab_result.df,
                    error=schwab_result.error,
                    source="schwab",
                )
            if interval == "1d":
                _fill_latest_bars(results)
            if dividend_cache_path is not None:
                _adjust_schwab_bars(results, dividend_cache_path, dividends_fn)
        else:
            schwab_failure = token_resolution.error or "Schwab access token unavailable"

    if normalized_source == "schwab":
        for ticker in normalized_tickers:
            if ticker not in eligible:
                results[ticker] = OHLCVResult(
                    ticker=ticker,
                    error="ticker is not eligible for Schwab market data",
                    source="schwab",
                )
            elif ticker not in results:
                results[ticker] = OHLCVResult(
                    ticker=ticker,
                    error=schwab_failure,
                    source="schwab",
                )
        return results

    yahoo_tickers = [
        ticker for ticker in normalized_tickers if ticker not in results or not results[ticker].ok
    ]
    yahoo_results = _fetch_yfinance_ohlcv(
        yahoo_tickers,
        history_period=history_period,
        interval=interval,
    )
    for ticker, yahoo_result in yahoo_results.items():
        prior = results.get(ticker)
        if prior is not None and prior.error:
            name = "Binance.US" if prior.source == "binance" else "Schwab"
            yahoo_result.fallback_reason = f"{name} fetch failed: {prior.error}"
        elif schwab_failure and ticker in eligible:
            yahoo_result.fallback_reason = schwab_failure
        results[ticker] = yahoo_result
    return results


def last_completed_session(now: datetime) -> date:
    """The newest weekday whose regular session has closed. A holiday simply has no bar anywhere."""
    local = now.astimezone(NEW_YORK)
    day = local.date()
    if local.hour < MARKET_CLOSE_HOUR:
        day -= timedelta(days=1)
    while day.weekday() >= 5:
        day -= timedelta(days=1)
    return day


def fetch_yfinance_recent(tickers: list[str]) -> dict[str, pd.DataFrame]:
    """The last few raw (not dividend-adjusted) daily bars for many symbols in one request."""
    try:
        raw: Any = yf.download(
            tickers,
            period="5d",
            interval="1d",
            auto_adjust=False,
            group_by="ticker",
            progress=False,
        )
    except Exception as exc:  # network or Yahoo throttling: the Schwab bars stand
        LOGGER.warning("Yahoo's latest bars are unavailable: %s", exc)
        return {}
    found: dict[str, pd.DataFrame] = {}
    if raw is None or raw.empty or not isinstance(raw.columns, pd.MultiIndex):
        return found
    for ticker in tickers:
        if ticker in raw.columns.get_level_values(0):
            found[ticker] = _clean_bars(raw[ticker][["Open", "High", "Low", "Close", "Volume"]])
    return found


def _fill_latest_bars(
    results: dict[str, OHLCVResult],
    recent_fn: Callable[[list[str]], dict[str, pd.DataFrame]] | None = None,
    now: datetime | None = None,
) -> None:
    """Append from Yahoo the finished sessions Schwab has not posted yet.

    Schwab publishes a day's daily candle some time after the close, so a refresh soon afterwards
    ended a session behind. The appended bars are raw, like Schwab's, so the dividend adjustment
    that follows treats the series as one.
    """
    expected = last_completed_session(now or datetime.now(NEW_YORK))
    lagging = sorted(
        t
        for t, r in results.items()
        if r.source == "schwab"
        and r.ok
        and timedelta() < expected - r.df.index[-1].date() <= MAX_FILL_GAP
    )
    if not lagging:
        return
    recent = (recent_fn or fetch_yfinance_recent)(lagging)
    for ticker in lagging:
        bars = recent.get(ticker)
        if bars is None or bars.empty:
            continue
        result = results[ticker]
        last = result.df.index[-1].date()
        days = pd.DatetimeIndex(bars.index).date
        missing = bars.loc[(days > last) & (days <= expected)]
        if missing.empty:
            continue
        missing = missing.set_axis(pd.DatetimeIndex(missing.index).tz_localize(None).normalize())
        result.df = pd.concat([result.df, missing[result.df.columns]])
        result.last_bar_source = "yfinance"


def _adjust_schwab_bars(
    results: dict[str, OHLCVResult], cache_path: Path, dividends_fn: DividendFn
) -> None:
    """Make each good Schwab result a total-return series, noting any ticker left raw."""
    tickers = sorted(t for t, r in results.items() if r.source == "schwab" and r.ok)
    if not tickers:
        return
    dividends, errors = load_dividends(tickers, cache_path=cache_path, fetch_fn=dividends_fn)
    for ticker in tickers:
        result = results[ticker]
        if ticker in errors:
            result.adjustment_note = f"dividend history unavailable: {errors[ticker]}"
            continue
        result.df = adjust_for_dividends(result.df, dividends.get(ticker, []))
        result.dividend_adjusted = True


def normalize_history_period(value: str) -> str:
    """Normalize CLI/API lookback values while retaining legacy day counts."""
    period = str(value or "").strip().lower()
    if period.isdigit():
        period = f"{period}d"
    if period == "max":
        return period
    if len(period) < 2 or period[-1] not in {"d", "y"} or not period[:-1].isdigit():
        raise ValueError("history period must be DAYS, Nd, Ny, or max (for example 365, 5y)")
    if int(period[:-1]) <= 0:
        raise ValueError("history period must be positive")
    return period


def _clean_bars(raw: Any) -> pd.DataFrame:
    """Numeric, date-indexed, sorted bars; rows that are not real bars are dropped.

    yfinance has returned frames with leftover header rows ("Close", "Ticker", ...) inside the data,
    which made every later float() call fail and took the whole run down. Such rows have no numeric
    close, so they are removed here instead of reaching the analysis.
    """
    df = raw.copy().apply(pd.to_numeric, errors="coerce")
    df.index = pd.to_datetime(df.index, errors="coerce")
    df = df[df.index.notna() & df["Close"].notna()]
    return df.sort_index()


def _fetch_yfinance_ohlcv(
    tickers: list[str],
    history_period: str,
    interval: str,
) -> dict[str, OHLCVResult]:
    """Download OHLCV bars for each ticker via yfinance."""
    results: dict[str, OHLCVResult] = {}
    for ticker in tickers:
        t = ticker.strip().upper()
        try:
            raw: Any = yf.download(
                t,
                period=history_period,
                interval=interval,
                auto_adjust=True,
                progress=False,
            )
            if raw.empty:
                results[t] = OHLCVResult(ticker=t, error="no data returned", source="yfinance")
                continue
            # Flatten multi-level columns that yfinance may produce
            if isinstance(raw.columns, pd.MultiIndex):
                raw.columns = raw.columns.get_level_values(0)
            df = _clean_bars(raw[["Open", "High", "Low", "Close", "Volume"]])
            if df.empty:
                results[t] = OHLCVResult(ticker=t, error="no usable bars", source="yfinance")
                continue
            results[t] = OHLCVResult(ticker=t, df=df, source="yfinance", dividend_adjusted=True)
        except Exception as exc:
            results[t] = OHLCVResult(ticker=t, error=str(exc), source="yfinance")
    return results


def fetch_yfinance_profile(ticker: str) -> dict[str, Any]:
    """Return Yahoo Finance's general-information mapping for one symbol.

    Profile normalization and caching live in :mod:`tradility.profiles`; this
    small function keeps the network boundary alongside the other yfinance
    calls and gives tests one stable seam to replace.
    """
    return dict(yf.Ticker(ticker.strip().upper()).get_info() or {})

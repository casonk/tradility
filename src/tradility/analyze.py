"""Orchestration: load tickers → fetch OHLCV → compute indicators → serialize JSON."""

from __future__ import annotations

import json
import os
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pandas as pd

from tradility.benchmarks import load_benchmarks
from tradility.fetch import OHLCVResult, fetch_ohlcv, normalize_history_period
from tradility.fundamentals import fetch_schwab_fundamentals, record_fields
from tradility.indicators import (
    atr,
    bollinger,
    bollinger_signal,
    ema,
    long_term_trend_signal,
    macd,
    macd_signal,
    obv,
    obv_trend,
    rsi,
    rsi_signal,
    sma,
    vwap,
    vwap_signal,
)
from tradility.profiles import load_company_profiles
from tradility.sources import alpha_vantage
from tradility.sources.schwab import resolve_access_token

RSI_PERIOD = 14
VWAP_PERIOD = 20
SMA_SHORT_PERIOD = 50
SMA_LONG_PERIOD = 200
SMA_MONTH_PERIOD = 20
OBV_WINDOW = 20
EMA_PERIODS = (20, 50, 200)
# Other windows for each indicator, computed alongside the standard one so a consumer can offer
# them as settings (the standard RSI 14, VWAP 20 and SMA 50/200 keep their own fields).
RSI_VARIANTS = (7, 14, 21)
VWAP_VARIANTS = (10, 20, 50)
SMA_VARIANTS = (20, 50, 100, 200, 300)
RETURN_WINDOWS = {
    "1m": pd.DateOffset(months=1),
    "3m": pd.DateOffset(months=3),
    "1y": pd.DateOffset(years=1),
    "3y": pd.DateOffset(years=3),
    "5y": pd.DateOffset(years=5),
}


def _safe_float(value: Any, ndigits: int = 4) -> float | None:
    try:
        v = float(value)
        import math

        return None if math.isnan(v) or math.isinf(v) else round(v, ndigits)
    except (TypeError, ValueError):
        return None


def _period_return(close: pd.Series, offset: pd.DateOffset) -> float | None:
    """Return percentage performance from the last close at or before a calendar offset."""
    clean = close.dropna()
    if clean.empty:
        return None
    target = pd.Timestamp(clean.index[-1]) - offset
    prior = clean.loc[clean.index <= target]
    if prior.empty:
        first_date = pd.Timestamp(clean.index[0])
        if first_date - target > pd.Timedelta(days=7):
            return None
        start_value = clean.iloc[0]
    else:
        start_value = prior.iloc[-1]
    start = _safe_float(start_value, 8)
    end = _safe_float(clean.iloc[-1], 8)
    if start in {None, 0} or end is None:
        return None
    return _safe_float((end - start) / start * 100, 2)


def _return_windows(close: pd.Series) -> dict[str, float | None]:
    """Performance over every standard window (1m ... 5y) for one price series."""
    return {label: _period_return(close, offset) for label, offset in RETURN_WINDOWS.items()}


def _chart_history(close: pd.Series) -> list[dict[str, str | float]]:
    """Build a chart-ready series with daily recent data and weekly older data."""
    clean = close.dropna().sort_index()
    if clean.empty:
        return []
    cutoff = pd.Timestamp(clean.index[-1]) - pd.DateOffset(years=1)
    older = clean.loc[clean.index < cutoff]
    recent = clean.loc[clean.index >= cutoff]
    if not older.empty:
        older = older.resample("W-FRI").last().dropna()
    chart = pd.concat([older, recent])
    chart = chart.loc[~chart.index.duplicated(keep="last")]
    return [
        {"date": pd.Timestamp(index).date().isoformat(), "close": float(round(value, 4))}
        for index, value in chart.items()
    ]


def _technical_rating(
    rsi_value_signal: str,
    vwap_value_signal: str,
    trend_signal: str,
) -> tuple[str, int, dict[str, int]]:
    """Combine transparent trend, momentum, and mean-reversion components."""
    components = {
        "long_term_trend": {"bullish": 2, "bearish": -2}.get(trend_signal, 0),
        "vwap_momentum": {"above": 1, "below": -1}.get(vwap_value_signal, 0),
        "rsi_reversion": {"oversold": 1, "overbought": -1}.get(rsi_value_signal, 0),
    }
    score = sum(components.values())
    if score >= 3:
        rating = "strong_buy"
    elif score >= 1:
        rating = "buy"
    elif score <= -3:
        rating = "strong_sell"
    elif score <= -1:
        rating = "sell"
    else:
        rating = "hold"
    return rating, score, components


LIVE_BARS = 320  # enough for the longest SMA (300) and for Wilder smoothing to settle
LIVE_VWAP_BARS = max(VWAP_VARIANTS) + 10


def indicator_fields(
    close: pd.Series,
    high: pd.Series | None,
    low: pd.Series | None,
    volume: pd.Series | None,
    fallback_vwap: dict[str, float | None] | None = None,
    ema_seed: dict[str, float] | None = None,
) -> dict[str, Any]:
    """Every indicator field of a ticker record, from its bars (the last bar may be provisional).

    Used by the scheduled analysis on real bars and by the live view on stored bars plus the live
    price. Without high/low/volume the VWAP values come from ``fallback_vwap`` (the stored ones) and
    only the price side of the VWAP signal moves. ``ema_seed`` holds each long EMA as it stood
    before the first bar of a shortened series, so it matches the full-history value.
    """
    last_price = _safe_float(close.iloc[-1], 4)
    rsi_val = _safe_float(rsi(close, period=RSI_PERIOD).iloc[-1], 2)
    have_volume = high is not None and low is not None and volume is not None

    def vwap_at(period: int) -> float | None:
        if have_volume:
            return _safe_float(vwap(high, low, close, volume, period=period).iloc[-1], 4)
        return _safe_float((fallback_vwap or {}).get(str(period)), 4)

    def ema_at(period: int) -> float | None:
        seed = (ema_seed or {}).get(str(period))
        if seed is None:
            return _safe_float(ema(close, period).iloc[-1], 4)
        seeded = pd.concat([pd.Series([float(seed)]), close], ignore_index=True)
        return _safe_float(seeded.ewm(span=period, adjust=False).mean().iloc[-1], 4)

    vwap_val = vwap_at(VWAP_PERIOD)
    macd_line, macd_average, macd_histogram = macd(close)
    upper, middle, lower = (_safe_float(band.iloc[-1], 4) for band in bollinger(close))
    sma_short = _safe_float(sma(close, SMA_SHORT_PERIOD).iloc[-1], 4)
    sma_long = _safe_float(sma(close, SMA_LONG_PERIOD).iloc[-1], 4)
    rsi_value_signal = rsi_signal(rsi_val)
    vwap_value_signal = vwap_signal(last_price, vwap_val)
    trend_signal = long_term_trend_signal(last_price, sma_short, sma_long)
    technical_rating, technical_score, technical_components = _technical_rating(
        rsi_value_signal, vwap_value_signal, trend_signal
    )
    ranged: dict[str, Any] = {}
    # Without this bar's high, low and volume the range and volume reads are left as stored.
    if have_volume:
        atr_value = _safe_float(atr(high, low, close).iloc[-1], 4)
        ranged["atr_14"] = atr_value
        ranged["atr_14_pct"] = (
            _safe_float(atr_value / last_price * 100, 2) if atr_value and last_price else None
        )
        change = price_change = None
        if len(close) > OBV_WINDOW and not pd.isna(volume.iloc[-OBV_WINDOW]):
            balance = obv(close, volume)
            # the change over the window does not depend on where the running total started
            change = _safe_float(balance.iloc[-1] - balance.iloc[-OBV_WINDOW - 1], 2)
            price_change = _safe_float(close.iloc[-1] - close.iloc[-OBV_WINDOW - 1], 4)
        ranged["obv_change_20"] = change
        ranged["obv_signal"] = obv_trend(change, price_change)
    return {
        **ranged,
        f"rsi_{RSI_PERIOD}": rsi_val,
        f"rsi_{RSI_PERIOD}_signal": rsi_value_signal,
        f"vwap_{VWAP_PERIOD}": vwap_val,
        f"vwap_{VWAP_PERIOD}_signal": vwap_value_signal,
        f"sma_{SMA_SHORT_PERIOD}": sma_short,
        f"sma_{SMA_LONG_PERIOD}": sma_long,
        "long_term_trend": trend_signal,
        f"sma_{SMA_MONTH_PERIOD}": _safe_float(sma(close, SMA_MONTH_PERIOD).iloc[-1], 4),
        **{f"ema_{n}": ema_at(n) for n in EMA_PERIODS},
        "macd": _safe_float(macd_line.iloc[-1], 4),
        "macd_signal_line": _safe_float(macd_average.iloc[-1], 4),
        "macd_histogram": _safe_float(macd_histogram.iloc[-1], 4),
        "macd_signal": macd_signal(macd_histogram),
        "bb_upper": upper,
        "bb_middle": middle,
        "bb_lower": lower,
        "bb_signal": bollinger_signal(last_price, upper, lower),
        "indicator_variants": {
            "rsi": {str(n): _safe_float(rsi(close, period=n).iloc[-1], 2) for n in RSI_VARIANTS},
            "vwap": {str(n): vwap_at(n) for n in VWAP_VARIANTS},
            "sma": {str(n): _safe_float(sma(close, n).iloc[-1], 4) for n in SMA_VARIANTS},
        },
        "technical_rating": technical_rating,
        "technical_score": technical_score,
        "technical_components": technical_components,
    }


def live_bars(df: pd.DataFrame) -> dict[str, Any]:
    """The recent bars the live view needs to move the indicators with a live price."""
    tail = df.tail(LIVE_BARS)
    recent = df.tail(LIVE_VWAP_BARS)
    # Some sources leave a bar's high, low or volume empty; JSON has no NaN, so a missing high or low
    # falls back to that bar's close and a missing volume counts as none.
    high = recent["High"].fillna(recent["Close"])
    low = recent["Low"].fillna(recent["Close"])
    volume = recent["Volume"].fillna(0)
    bars: dict[str, Any] = {}
    if len(df) > len(tail):
        before = df["Close"].iloc[: -len(tail)]
        seeds = {
            str(n): _safe_float(ema(df["Close"], n).iloc[len(before) - 1]) for n in EMA_PERIODS
        }
        bars["ema_seed"] = {k: v for k, v in seeds.items() if v is not None}
    return {
        **bars,
        "date": tail.index[-1].date().isoformat(),
        "close": [round(float(v), 4) for v in tail["Close"]],
        "high": [round(float(v), 4) for v in high],
        "low": [round(float(v), 4) for v in low],
        "volume": [round(float(v), 2) for v in volume],
    }


def _ticker_record(
    ticker: str,
    result: OHLCVResult,
    meta: dict[str, str],
    profile: dict[str, Any] | None = None,
    fundamentals: dict[str, Any] | None = None,
) -> dict[str, Any]:
    base: dict[str, Any] = {
        "ticker": ticker,
        "name": meta.get("name", ""),
        "asset_class": meta.get("asset_class", ""),
        "data_source": result.source or "unknown",
        "dividend_adjusted": result.dividend_adjusted,
    }
    if profile:
        base["company_profile"] = profile
        if not base["name"] and profile.get("canonical_name"):
            base["name"] = profile["canonical_name"]

    if fundamentals:
        base.update(record_fields(fundamentals))

    if not result.ok:
        base["fetch_status"] = "error"
        base["fetch_error"] = result.error
        return base

    df = result.df
    last_price = _safe_float(df["Close"].iloc[-1], 4)
    period_start = df.index[0].date().isoformat()
    period_end = df.index[-1].date().isoformat()
    indicators = indicator_fields(df["Close"], df["High"], df["Low"], df["Volume"])

    range_start = pd.Timestamp(df.index[-1]) - pd.DateOffset(years=1)
    range_frame = df.loc[df.index >= range_start]
    high_52w = _safe_float(range_frame["High"].max(), 4)
    low_52w = _safe_float(range_frame["Low"].min(), 4)
    range_position = None
    if (
        last_price is not None
        and high_52w is not None
        and low_52w is not None
        and high_52w != low_52w
    ):
        range_position = _safe_float((last_price - low_52w) / (high_52w - low_52w) * 100, 2)

    base.update(
        {
            "fetch_status": "ok",
            "last_price": last_price,
            "period_start": period_start,
            "period_end": period_end,
            **indicators,
            "obv": _safe_float(obv(df["Close"], df["Volume"]).iloc[-1], 2),
            "returns": _return_windows(df["Close"]),
            "high_52w": high_52w,
            "low_52w": low_52w,
            "range_position_52w": range_position,
            "price_history": _chart_history(df["Close"]),
            "live_bars": live_bars(df),
        }
    )
    if result.fallback_reason:
        base["fallback_reason"] = result.fallback_reason
    if result.last_bar_source:
        base["last_bar_source"] = result.last_bar_source
    if result.adjustment_note:
        base["adjustment_note"] = result.adjustment_note
    return base


def load_tickers_from_holdings(holdings_path: Path) -> dict[str, dict[str, str]]:
    """Read tickers from a holdings-aggregate.json file.

    Returns a dict of ticker → {name, asset_class}.
    """
    data = json.loads(holdings_path.read_text(encoding="utf-8"))
    holdings = [h for h in data.get("holdings", []) if str(h.get("ticker", "")).strip()]
    # A symbol can be two assets (T is AT&T and a Binance coin). The coin is then shown as T-USD so it
    # can never be mistaken for, or overwrite, the stock or fund that owns the plain symbol.
    plain = {
        str(h["ticker"]).strip().upper()
        for h in holdings
        if str(h.get("asset_class", "")) != "Crypto"
    }
    result: dict[str, dict[str, str]] = {}
    for h in holdings:
        ticker = str(h.get("ticker", "")).strip().upper()
        # Map Binance crypto tickers to Yahoo Finance format (e.g. BTC → BTC-USD)
        asset_class = str(h.get("asset_class", ""))
        yf_ticker = _to_yf_ticker(ticker, asset_class)
        result[yf_ticker] = {
            "name": str(h.get("description", "") or ""),
            "asset_class": asset_class,
            "original_ticker": yf_ticker if asset_class == "Crypto" and ticker in plain else ticker,
        }
    return result


def _to_yf_ticker(ticker: str, asset_class: str) -> str:
    """Convert an internal ticker to its yfinance symbol.

    Crypto tickers from Binance (asset_class='Crypto') need a '-USD' suffix
    unless they are already in Yahoo Finance format.
    """
    if asset_class == "Crypto" and "-" not in ticker:
        return f"{ticker}-USD"
    return ticker


def analyze_tickers(
    tickers: list[str] | None = None,
    holdings_path: Path | None = None,
    period_days: int | None = None,
    history_period: str = "5y",
    source: str = "auto",
    schwab_access_token: str = "",
    schwab_token_command: str = "",
    include_profiles: bool = False,
    profile_cache_path: Path | None = None,
    profile_max_age_days: int = 30,
    profile_workers: int = 4,
    include_fundamentals: bool = True,
    benchmark_cache_path: Path | None = None,
    dividend_cache_path: Path | None = None,
    alpha_vantage_cache_path: Path | None = None,
) -> dict[str, Any]:
    """Run full analysis pipeline.

    Accepts either an explicit ticker list or a path to holdings-aggregate.json.
    Returns the structured payload suitable for JSON serialization.
    """
    if holdings_path is not None:
        meta_by_ticker = load_tickers_from_holdings(holdings_path)
        ticker_list = list(meta_by_ticker.keys())
    elif tickers:
        ticker_list = [t.strip().upper() for t in tickers]
        meta_by_ticker = {t: {"name": "", "asset_class": ""} for t in ticker_list}
    else:
        raise ValueError("Provide either tickers or holdings_path.")

    resolved_period = f"{period_days}d" if period_days is not None else history_period
    resolved_period = normalize_history_period(resolved_period)
    schwab_tickers = {
        ticker
        for ticker, meta in meta_by_ticker.items()
        if str(meta.get("asset_class", "")).strip().lower() != "crypto"
    }
    ohlcv = fetch_ohlcv(
        ticker_list,
        history_period=resolved_period,
        source=source,
        schwab_tickers=schwab_tickers,
        schwab_access_token=schwab_access_token,
        schwab_token_command=schwab_token_command,
        dividend_cache_path=dividend_cache_path,
    )

    profiles: dict[str, dict[str, Any]] = {}
    profile_summary: dict[str, Any] = {"enabled": False}
    if include_profiles:
        if profile_cache_path is None:
            raise ValueError("profile_cache_path is required when profiles are enabled")
        profile_tickers = [
            ticker
            for ticker, meta in meta_by_ticker.items()
            if str(meta.get("asset_class", "")).strip().lower() not in {"cash", "crypto"}
        ]
        profile_result = load_company_profiles(
            profile_tickers,
            cache_path=profile_cache_path,
            max_age_days=profile_max_age_days,
            workers=profile_workers,
        )
        profiles = profile_result.profiles
        profile_summary = {
            "enabled": True,
            "source": "yfinance/yahoo-finance",
            "max_age_days": profile_max_age_days,
            "requested": profile_result.requested,
            "cache_hits": profile_result.cache_hits,
            "refreshed": profile_result.refreshed,
            "errors": profile_result.errors,
        }

    benchmarks: dict[str, Any] = {}
    if benchmark_cache_path is not None and profiles:
        benchmarks = load_benchmarks(
            [p.get("sector", "") for p in profiles.values()],
            [p.get("industry", "") for p in profiles.values()],
            cache_path=benchmark_cache_path,
            returns_fn=_return_windows,
        )

    fundamentals: dict[str, dict[str, Any]] = {}
    fundamentals_summary: dict[str, Any] = {"enabled": False}
    # the same environment fallback the price fetch uses, so the scheduled run (which passes no flags) works
    access_token = schwab_access_token or os.environ.get("TRADILITY_SCHWAB_ACCESS_TOKEN", "")
    token_command = schwab_token_command or os.environ.get("TRADILITY_SCHWAB_TOKEN_COMMAND", "")
    if include_fundamentals and schwab_tickers and (access_token or token_command):
        resolution = resolve_access_token(access_token, token_command)
        if resolution.token:
            fundamentals = fetch_schwab_fundamentals(sorted(schwab_tickers), resolution.token)
            fundamentals_summary = {
                "enabled": True,
                "source": "schwab",
                "requested": len(schwab_tickers),
                "found": len(fundamentals),
            }
        else:
            fundamentals_summary = {"enabled": False, "error": resolution.error}

    key = alpha_vantage.api_key() if include_fundamentals and alpha_vantage_cache_path else ""
    if key:
        missing = sorted(
            ticker
            for ticker in schwab_tickers - set(fundamentals)
            if str(meta_by_ticker[ticker].get("asset_class", "")).lower() not in {"cash", "options"}
        )
        found = alpha_vantage.load_overviews(missing, key=key, cache_path=alpha_vantage_cache_path)
        fundamentals.update(found)
        fundamentals_summary["alpha_vantage"] = {"requested": len(missing), "found": len(found)}

    records = []
    for yf_ticker, meta in meta_by_ticker.items():
        result = ohlcv.get(yf_ticker, OHLCVResult(ticker=yf_ticker, error="not fetched"))
        rec = _ticker_record(
            yf_ticker, result, meta, profiles.get(yf_ticker), fundamentals.get(yf_ticker)
        )
        # Restore original ticker label for crypto (strip -USD suffix in output)
        rec["ticker"] = meta.get("original_ticker", yf_ticker) or yf_ticker
        records.append(rec)

    records.sort(key=lambda r: r["ticker"])

    ok_count = sum(1 for r in records if r.get("fetch_status") == "ok")
    err_count = len(records) - ok_count
    source_counts: dict[str, int] = {}
    for record in records:
        data_source = str(record.get("data_source", "unknown"))
        source_counts[data_source] = source_counts.get(data_source, 0) + 1

    schwab_rows = [
        r for r in records if r.get("data_source") == "schwab" and r.get("fetch_status") == "ok"
    ]
    dividend_adjustment = {
        "enabled": dividend_cache_path is not None,
        "schwab_adjusted": sum(1 for r in schwab_rows if r.get("dividend_adjusted")),
        "schwab_raw": sum(1 for r in schwab_rows if not r.get("dividend_adjusted")),
    }

    return {
        "generated_at": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "history_period": resolved_period,
        "period_days": int(resolved_period[:-1]) if resolved_period.endswith("d") else None,
        "rsi_period": RSI_PERIOD,
        "vwap_period": VWAP_PERIOD,
        "sma_periods": [SMA_SHORT_PERIOD, SMA_LONG_PERIOD],
        "requested_source": source,
        "data_source": next(iter(source_counts)) if len(source_counts) == 1 else "mixed",
        "data_sources": source_counts,
        "dividend_adjustment": dividend_adjustment,
        "ticker_count": len(records),
        "fetch_ok": ok_count,
        "fetch_errors": err_count,
        "company_profiles": profile_summary,
        "fundamentals": fundamentals_summary,
        "benchmarks": benchmarks,
        "tickers": records,
    }

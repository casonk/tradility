"""Restate filled orders into today's shares using split history.

A broker fill from before a split is in the old share count and the old price. Holdings and
split-adjusted prices are in today's shares. Multiplying the quantity by every later split ratio
(and dividing the price by the same factor) keeps the cash amount and puts the fill in current
shares. A fill on the ex-date is already in the new shares, so that split does not apply to it.

What this cannot see is how the broker treated a fraction. Some pay cash for it, so the holding
is just under the restated count; some round it up to the next whole share, so the holding is
just over. Either way the gap is under one share per account per split. A wider gap is a
transfer or a trade the order history does not show, and the position stays unreconciled.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable, Iterable
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import pandas as pd

LOGGER = logging.getLogger(__name__)

SPLIT_CACHE_SCHEMA = 1
DEFAULT_MAX_AGE_HOURS = 24.0
# One new share per account per split: the most a cash-in-lieu payment or a round-up can move.
SHARE_SLACK = 1.0

# ticker -> [(ex-date, ratio)], where 2.0 is a 2-for-1 and 0.1 is a 1-for-10
SplitFn = Callable[[str], list[tuple[str, float]]]


def fetch_yfinance_splits(ticker: str) -> list[tuple[str, float]]:
    """Split ratios for one symbol from Yahoo, as (ISO ex-date, ratio). Raises on failure."""
    import yfinance as yf

    series = yf.Ticker(ticker).splits
    if series is None or len(series) == 0:
        return []
    index = pd.DatetimeIndex(series.index)
    if index.tz is not None:
        index = index.tz_localize(None)
    found: list[tuple[str, float]] = []
    for stamp, ratio in zip(index, series.to_numpy(), strict=True):
        if pd.isna(ratio):
            continue
        value = float(ratio)
        if value > 0:
            found.append((stamp.strftime("%Y-%m-%d"), value))
    return found


def split_events(raw: Iterable[tuple[str, float]] | None) -> list[tuple[date, float]]:
    """Dated ratios, dropping blanks and non-positive ratios. A ratio of 1 changes nothing."""
    events: list[tuple[date, float]] = []
    for item in raw or []:
        try:
            day_text, ratio = item
            day = datetime.fromisoformat(str(day_text)[:10]).date()
            value = float(ratio)
        except (TypeError, ValueError):
            continue
        if value > 0 and value != 1:
            events.append((day, value))
    return events


def split_factor(events: Iterable[tuple[date, float]], day: date) -> tuple[float, int]:
    """Product of ratios whose ex-date is after ``day``, and how many of them applied."""
    factor = 1.0
    applied = 0
    for ex_date, ratio in events:
        if day < ex_date:
            factor *= ratio
            applied += 1
    return factor, applied


def restate_fills(
    fills: Iterable[dict[str, Any]],
    events: Iterable[tuple[date, float]],
) -> tuple[list[dict[str, Any]], float]:
    """Copies of ``fills`` in current shares, and the share slack their splits allow.

    The slack is one share per account for each split that changed one of that account's fills.
    Fills are not mutated.
    """
    dated = list(events)
    if not dated:
        return list(fills), 0.0
    restated: list[dict[str, Any]] = []
    splits_by_account: dict[str, int] = {}
    for order in fills:
        day = None
        try:
            day = datetime.fromisoformat(str(order.get("date"))[:10]).date()
        except ValueError:
            day = None
        factor, applied = (1.0, 0) if day is None else split_factor(dated, day)
        if applied == 0 or factor <= 0:
            restated.append(order)
            continue
        try:
            quantity = float(order.get("quantity"))
        except (TypeError, ValueError):
            restated.append(order)
            continue
        updated = dict(order)
        updated["quantity"] = quantity * factor
        price = order.get("price")
        try:
            scaled = None if price is None else float(price) / factor
        except (TypeError, ValueError):
            scaled = None
        if scaled is not None:
            updated["price"] = scaled
        restated.append(updated)
        account = str(order.get("account") or "")
        splits_by_account[account] = max(splits_by_account.get(account, 0), applied)
    return restated, SHARE_SLACK * sum(splits_by_account.values())


def _load_cache(path: Path) -> dict[str, dict[str, Any]]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    entries = payload.get("entries") if isinstance(payload, dict) else None
    if not isinstance(entries, dict) or payload.get("schema_version") != SPLIT_CACHE_SCHEMA:
        return {}
    return {k: v for k, v in entries.items() if isinstance(v, dict)}


def _save_cache(path: Path, entries: dict[str, dict[str, Any]]) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps({"schema_version": SPLIT_CACHE_SCHEMA, "entries": entries}, indent=1),
            encoding="utf-8",
        )
    except OSError as exc:
        LOGGER.warning("could not write the split cache %s: %s", path, exc)


def load_splits(
    tickers: list[str],
    *,
    cache_path: Path,
    fetch_fn: SplitFn = fetch_yfinance_splits,
    max_age_hours: float = DEFAULT_MAX_AGE_HOURS,
    now: datetime | None = None,
) -> tuple[dict[str, list[tuple[str, float]]], dict[str, str]]:
    """Split history per ticker, from the cache or Yahoo, and the errors for tickers with none.

    A failed download reuses a stale cached entry. An empty history is cached too: most symbols
    never split, and that is a real answer.
    """
    now = now or datetime.now(UTC)
    cache = _load_cache(cache_path)
    found: dict[str, list[tuple[str, float]]] = {}
    errors: dict[str, str] = {}
    changed = False
    for ticker in tickers:
        entry = cache.get(ticker)
        fresh = False
        if entry is not None:
            try:
                fresh = now - datetime.fromisoformat(entry["fetched_at"]) < timedelta(
                    hours=max_age_hours
                )
            except (KeyError, TypeError, ValueError):
                entry = None
        if entry is not None and fresh:
            found[ticker] = [(str(d), float(a)) for d, a in entry.get("splits") or []]
            continue
        try:
            splits = fetch_fn(ticker)
        except Exception as exc:  # network, parsing or Yahoo throttling: never fail the run
            LOGGER.warning("split history for %s unavailable: %s", ticker, exc)
            if entry is not None:
                found[ticker] = [(str(d), float(a)) for d, a in entry.get("splits") or []]
            else:
                errors[ticker] = str(exc)
            continue
        found[ticker] = splits
        cache[ticker] = {"fetched_at": now.isoformat(), "splits": [[d, a] for d, a in splits]}
        changed = True
    if changed:
        _save_cache(cache_path, cache)
    return found, errors

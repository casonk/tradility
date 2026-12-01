"""Actual performance of the positions held, rebuilt from the broker order history.

The benchmark tables compare a window's market return with what the *current* holdings would have
returned had they been held throughout. This module answers the other question: what did the money
actually in those positions earn, given the trades made along the way.

For each held ticker and window ``[start, end]``::

    shares at start = shares now - bought in the window + sold in the window
    gain            = value now - value at start - (cost of buys - proceeds of sells)
    base            = value at start + sum(cash put in, weighted by the share of the window left)

so ``gain / base`` is a Modified Dietz return, and gains and bases add across any set of positions.
Only ``[gain, base]`` is stored per ticker; the page sums them for the portfolio or a sector.

Dividends received (from the income export, see :mod:`tradility.income`) are added to each
ticker's gain but not to its base. Fills from before a split are restated into today's shares
when split history is supplied (see :mod:`tradility.splits`); a fraction the broker cashed out or
rounded up still reconciles. What it does not capture: interest on cash, fees, options, positions
fully sold before today, and transfers. Those are left out and counted in ``coverage``. A
reinvested dividend is the buy of the shares it purchased: the shares count from that date, and
the cash is not added again on top. The dollars it spent are taken back out of that ticker's
dividends, so the payout is not counted twice. A window that reaches back past a broker's order
history is not computed.
"""

from __future__ import annotations

import argparse
import json
import os
import tempfile
from collections.abc import Iterable
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

import pandas as pd

from tradility.analyze import RETURN_WINDOWS
from tradility.income import LOOKBACK_DAYS as INCOME_LOOKBACK_DAYS
from tradility.income import (
    attribute,
    default_overrides_path,
    load_overrides,
    unattributed_payments,
)
from tradility.splits import load_splits, restate_fills, split_events

INSTITUTION_SOURCE = {"cs": "schwab", "bin": "binance"}
HISTORY_SLACK_DAYS = 7  # the same tolerance the price returns allow at the start of a series
SHARE_TOLERANCE = 1e-6
_QTY_MATCH = 1e-4  # a reinvest lot and an order of the same size on the same day are one buy


def _num(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if number == number and abs(number) != float("inf") else None


def _day(value: Any) -> date | None:
    try:
        return datetime.fromisoformat(str(value)[:10]).date()
    except ValueError:
        return None


def analysis_ticker(row: dict[str, Any], plain: set[str]) -> str:
    """The ticker the analysis uses: a coin that shares a symbol with a stock is shown as ``T-USD``."""
    ticker = str(row.get("ticker", "")).strip().upper()
    if str(row.get("asset_class", "")) == "Crypto" and ticker in plain:
        return f"{ticker}-USD"
    return ticker


def history_starts(orders: dict[str, Any]) -> dict[str, date]:
    """The earliest order date each broker's history reaches back to."""
    starts: dict[str, date] = {}
    for rows in (orders.get("orders") or {}).values():
        for order in rows:
            day = _day(order.get("date"))
            source = str(order.get("source", ""))
            if day and source and (source not in starts or day < starts[source]):
                starts[source] = day
    return starts


def _fills(orders: dict[str, Any]) -> dict[tuple[str, str], list[dict[str, Any]]]:
    """Filled orders by (source, symbol), with Binance's ``BTC-USD`` read as ``BTC``."""
    found: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for key, rows in (orders.get("orders") or {}).items():
        for order in rows:
            if order.get("status") != "filled":
                continue
            source = str(order.get("source", ""))
            symbol = str(key).upper()
            if source == "binance" and symbol.endswith("-USD"):
                symbol = symbol[: -len("-USD")]
            found.setdefault((source, symbol), []).append(order)
    return found


def _same_schwab_buy(order: dict[str, Any], day: str, quantity: float) -> bool:
    if order.get("side") != "buy" or str(order.get("source", "")) != "schwab":
        return False
    if str(order.get("date", ""))[:10] != day:
        return False
    have = _num(order.get("quantity"))
    return have is not None and abs(have - quantity) <= _QTY_MATCH


def reinvest_buys(
    lots: Iterable[dict[str, Any]],
    existing: Iterable[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[tuple[str, float]]]:
    """Buys for reinvested dividends the order history does not already contain.

    Each buy has ``reinvested`` set, so its cash is not new money. The paired amounts are the
    original dollars spent (they are not restated for a later split) and are subtracted from the
    dividends attributed to the ticker. A second copy of the same lot is ignored.
    """
    have = list(existing)
    fills: list[dict[str, Any]] = []
    amounts: list[tuple[str, float]] = []
    seen: set[tuple[str, str, float, float]] = set()
    for lot in lots:
        day = str(lot.get("date") or "")[:10]
        quantity, price = _num(lot.get("quantity")), _num(lot.get("price"))
        if len(day) != 10 or not quantity or quantity <= 0 or price is None or price <= 0:
            continue
        amount = _num(lot.get("amount"))
        if amount is None or amount < 0:
            amount = quantity * price
        key = (str(lot.get("account") or ""), day, round(quantity, 6), round(amount, 2))
        if key in seen or any(_same_schwab_buy(order, day, quantity) for order in have):
            continue
        seen.add(key)
        fills.append(
            {
                "date": day,
                "side": "buy",
                "quantity": quantity,
                "price": price,
                "source": "schwab",
                "status": "filled",
                "reinvested": True,
                "account": str(lot.get("account") or ""),
            }
        )
        amounts.append((day, amount))
    return fills, amounts


def position(
    quantity_now: float,
    price_now: float,
    window_return: float | None,
    fills: Iterable[dict[str, Any]],
    start: date,
    end: date,
    share_slack: float = 0.0,
) -> tuple[float, float] | None:
    """``(gain, base)`` for one position over one window, or None when it cannot be worked out.

    ``share_slack`` is extra shares the count may be short by, used for the fraction a split pays
    out in cash or rounds up. It does not cover a transfer or a missing trade.
    """
    span = (end - start).days
    if span <= 0:
        return None
    shares = quantity_now
    flows: list[tuple[float, float]] = []  # (cash put in, share of the window remaining)
    for order in fills:
        day = _day(order.get("date"))
        quantity, price = _num(order.get("quantity")), _num(order.get("price"))
        if day is None or not quantity or price is None or not start < day <= end:
            continue
        sign = 1 if order.get("side") == "buy" else -1
        shares -= sign * quantity
        # a reinvested dividend buys shares with the dividend itself, so it is not new money
        cash = 0.0 if order.get("reinvested") else sign * quantity * price
        flows.append((cash, (end - day).days / span))
    shortfall = SHARE_TOLERANCE * max(1.0, quantity_now) + max(share_slack, 0.0)
    if shares < -shortfall:
        return None  # more bought than is now held: a transfer or missing history
    shares = max(shares, 0.0)
    if shares > SHARE_TOLERANCE and (window_return is None or window_return <= -100):
        return None  # held at the start but there is no start price to value it at
    start_value = 0.0
    if shares > SHARE_TOLERANCE:
        start_value = shares * price_now / (1 + window_return / 100)  # type: ignore[operator]
    gain = quantity_now * price_now - start_value - sum(cash for cash, _ in flows)
    base = start_value + sum(cash * left for cash, left in flows)
    if base <= 0:
        return None
    return round(gain, 2), round(base, 2)


def _schwab_names(
    holdings: list[dict[str, Any]],
    records: dict[Any, Any],
    plain: set[str],
) -> tuple[dict[str, str], dict[str, str]]:
    """Canonical names for Schwab holdings, and the broker description when it says something else.

    The description is a fallback only. Using it in place of the canonical name false-matches a
    short company name that also appears inside a longer fund name.
    """
    names: dict[str, str] = {}
    descriptions: dict[str, str] = {}
    for row in holdings:
        if row.get("asset_class") in ("Crypto", "Options"):
            continue
        accounts = row.get("accounts") or []
        if not any(account.get("institution") == "cs" for account in accounts):
            continue
        key = analysis_ticker(row, plain)
        record = records.get(key) or {}
        profile = record.get("company_profile") or {}
        canonical = str(profile.get("canonical_name") or record.get("name") or "").strip()
        broker = str(row.get("description") or "").strip()
        if not broker:
            shown = str(record.get("name") or "").strip()
            if shown.casefold() != canonical.casefold():
                broker = shown
        label = canonical or broker
        if label:
            names[key] = label
        if broker and broker.casefold() != label.casefold():
            descriptions[key] = broker
    return names, descriptions


def compute_actuals(
    analysis: dict[str, Any],
    holdings: list[dict[str, Any]],
    orders: dict[str, Any],
    windows: Iterable[str] | None = None,
    income: dict[str, Any] | None = None,
    splits: dict[str, list[tuple[str, float]]] | None = None,
    overrides: dict[str, str] | None = None,
) -> dict[str, Any]:
    """The ``actuals`` section: per-ticker ``[gain, base, income]`` for each window the history allows.

    ``gain`` already includes the ``income`` (dividends received) when an income export is given.
    Reinvested dividends in that export are buys of the shares they purchased: the shares count
    from that date, and the dollars spent are removed from the ticker's dividends. ``splits`` maps
    a holding's ticker to ``(ex-date, ratio)`` pairs; fills before each ex-date are restated into
    current shares. With no history, a split still leaves the ticker unreconciled. ``overrides``
    maps an exact Schwab payment description to a held ticker.
    """
    end = _day(analysis.get("generated_at")) or date.today()
    labels = [w for w in (windows or RETURN_WINDOWS) if w in RETURN_WINDOWS]
    starts = history_starts(orders)
    fills = _fills(orders)
    plain = {
        str(r.get("ticker", "")).strip().upper()
        for r in holdings
        if r.get("asset_class") != "Crypto"
    }
    records = {t.get("ticker"): t for t in analysis.get("tickers", []) if isinstance(t, dict)}

    window_start = {w: (pd.Timestamp(end) - RETURN_WINDOWS[w]).date() for w in labels}
    payments: list[dict[str, Any]] = []
    unattributed: list[dict[str, Any]] = []
    income_from: date | None = None
    if income and (income.get("sources") or {}).get("schwab", {}).get("ok"):
        names, descriptions = _schwab_names(holdings, records, plain)
        payments = attribute(
            list(income.get("income") or []),
            names,
            descriptions=descriptions,
            overrides=overrides,
        )
        unattributed = unattributed_payments(payments)
        generated = _day(income.get("generated_at"))
        income_from = generated - timedelta(days=INCOME_LOOKBACK_DAYS) if generated else None

    reinvest_index: dict[str, list[dict[str, Any]]] = {}
    if income and (income.get("sources") or {}).get("schwab", {}).get("ok"):
        for lot in income.get("reinvested") or []:
            if isinstance(lot, dict):
                symbol_key = str(lot.get("symbol") or "").upper()
                if symbol_key:
                    reinvest_index.setdefault(symbol_key, []).append(lot)

    def received(w: str, name: str | None = None, kind: str = "dividend") -> float:
        return sum(
            p["amount"]
            for p in payments
            if p.get("kind") == kind
            and (name is None or p.get("ticker") == name)
            and window_start[w] < (_day(p.get("date")) or date.min) <= end
        )

    def income_covers(w: str) -> bool:
        return income_from is not None and window_start[w] >= income_from - timedelta(
            days=HISTORY_SLACK_DAYS
        )

    tickers: dict[str, dict[str, list[float]]] = {}
    value_all = dict.fromkeys(labels, 0.0)
    value_ok = dict.fromkeys(labels, 0.0)
    counts_all = dict.fromkeys(labels, 0)
    counts_ok = dict.fromkeys(labels, 0)
    unreconciled: set[str] = set()
    splits_restated: set[str] = set()
    reinvested_count = 0
    netted = dict.fromkeys(labels, 0.0)

    for row in holdings:
        name = analysis_ticker(row, plain)
        record = records.get(name)
        if not record or record.get("asset_class") == "Options":
            continue
        quantity, price = _num(row.get("total_quantity")), _num(record.get("last_price"))
        if not quantity or quantity <= 0 or price is None or price <= 0:
            continue  # a price rounded to zero (a very small coin) cannot value the position
        sources = {
            INSTITUTION_SOURCE.get(str(a.get("institution", "")), "")
            for a in row.get("accounts", [])
        } - {""}
        symbol = str(row.get("ticker", "")).strip().upper()
        own = [o for source in sources for o in fills.get((source, symbol), [])]
        events = split_events((splits or {}).get(symbol))
        # before restatement, so a later ex-date scales the new shares and the original cost is kept
        extras, spent = reinvest_buys(
            reinvest_index.get(symbol, []) if "schwab" in sources else [], own
        )
        reinvested_count += len(extras)
        own, share_slack = restate_fills([*extras, *own], events)
        if share_slack:
            splits_restated.add(name)
        for w in labels:
            value_all[w] += quantity * price
            counts_all[w] += 1
            earliest = max((starts[s] for s in sources if s in starts), default=None)
            if (
                not sources
                or earliest is None
                or window_start[w] < earliest - timedelta(days=HISTORY_SLACK_DAYS)
            ):
                continue  # this window reaches back past what the broker reports
            result = position(
                quantity,
                price,
                (record.get("returns") or {}).get(w),
                own,
                window_start[w],
                end,
                share_slack=share_slack,
            )
            if result is None:
                unreconciled.add(name)
                continue
            gain, base = result
            if income_covers(w):
                gross = received(w, name)
                drip = sum(
                    amount
                    for day, amount in spent
                    if window_start[w] < (_day(day) or date.min) <= end
                )
                # the reinvested part of the payout bought the shares, so it is not added again
                dividends = round(max(0.0, gross - drip), 2)
                netted[w] += min(gross, drip)
                tickers.setdefault(name, {})[w] = [round(gain + dividends, 2), base, dividends]
            else:
                tickers.setdefault(name, {})[w] = [gain, base]
            value_ok[w] += quantity * price
            counts_ok[w] += 1

    return {
        "as_of": end.isoformat(),
        "windows": {
            w: {
                "start": window_start[w].isoformat(),
                "available": counts_ok[w] > 0,
                "positions": counts_ok[w],
                "of": counts_all[w],
                "value_share": round(value_ok[w] / value_all[w], 4) if value_all[w] else None,
            }
            for w in labels
        },
        "income": {
            w: {
                "included": round(
                    sum(v[w][2] for v in tickers.values() if w in v and len(v[w]) > 2), 2
                ),
                "left_out": round(
                    received(w)
                    - sum(v[w][2] for v in tickers.values() if w in v and len(v[w]) > 2)
                    - netted[w],
                    2,
                ),
                "interest": round(received(w, kind="interest"), 2),
            }
            for w in labels
            if income_covers(w)
        },
        "history_starts": {k: v.isoformat() for k, v in starts.items()},
        "unreconciled": sorted(unreconciled),
        "unattributed": unattributed,
        "splits_restated": sorted(splits_restated),
        "reinvested": reinvested_count,
        "tickers": tickers,
        "note": (
            "Gain on the shares held, rebuilt from filled orders, plus the dividends received on "
            "them when an income export is available. A dividend that was reinvested counts as the "
            "shares it bought, and those dollars are not added again. A dividend Schwab reports "
            "without a ticker is matched by the company name, then by the position's description, "
            "then by a local override. Fills are restated for stock splits when split history is "
            "available. Excludes interest on cash, fees, options and positions fully sold."
        ),
    }


def _write_json(path: Path, payload: dict[str, Any]) -> None:
    """Replace ``path`` atomically, keeping its permissions (the export is owner-only)."""
    mode = path.stat().st_mode & 0o777 if path.exists() else 0o600
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=path.name, suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, indent=1, allow_nan=False)
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Add actual (trade-based) performance to the analysis export."
    )
    parser.add_argument("--analysis", default="exports/tradility-analysis.json", metavar="PATH")
    parser.add_argument("--orders", default="exports/tradility-orders.json", metavar="PATH")
    parser.add_argument("--holdings", required=True, metavar="PATH", help="holdings-aggregate.json")
    parser.add_argument(
        "--income", default=None, metavar="PATH", help="dividend and interest export (optional)"
    )
    parser.add_argument(
        "--split-cache",
        default=None,
        metavar="PATH",
        help="Yahoo split-history cache (default: tradility-split-cache.json beside the analysis)",
    )
    parser.add_argument(
        "--dividend-names",
        default=None,
        metavar="PATH",
        help=(
            "exact payment-description overrides "
            "(default: dividend-names.json in the Tradility state directory)"
        ),
    )
    args = parser.parse_args(argv)
    analysis_path = Path(args.analysis)
    analysis = json.loads(analysis_path.read_text(encoding="utf-8"), parse_constant=lambda _n: None)
    orders = json.loads(Path(args.orders).read_text(encoding="utf-8"))
    holdings = json.loads(Path(args.holdings).read_text(encoding="utf-8")).get("holdings", [])
    income = None
    if args.income:
        try:
            income = json.loads(Path(args.income).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            income = None  # no income export yet: the price gain alone
    split_tickers = sorted(
        {
            str(row.get("ticker", "")).strip().upper()
            for row in holdings
            if row.get("asset_class") not in ("Crypto", "Options")
            and str(row.get("ticker", "")).strip()
        }
    )
    cache_path = (
        Path(args.split_cache)
        if args.split_cache
        else analysis_path.parent / "tradility-split-cache.json"
    )
    split_history, split_errors = load_splits(split_tickers, cache_path=cache_path)
    if split_errors:
        print(f"actuals splits: {len(split_errors)} tickers without split history")
    names_path = Path(args.dividend_names) if args.dividend_names else default_overrides_path()
    analysis["actuals"] = compute_actuals(
        analysis,
        holdings,
        orders,
        income=income,
        splits=split_history,
        overrides=load_overrides(names_path),
    )
    _write_json(analysis_path, analysis)
    for window, info in analysis["actuals"]["windows"].items():
        share = info["value_share"]
        print(
            f"actuals {window}: {info['positions']}/{info['of']} positions"
            + (
                f", {share:.0%} of value"
                if share is not None and info["available"]
                else ", not available"
            )
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

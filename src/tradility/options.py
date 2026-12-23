"""Read-only Schwab option chains and what a straddle would cost. Nothing here can place an order."""

from __future__ import annotations

import math
from collections.abc import Callable
from datetime import date, timedelta
from typing import Any
from urllib.parse import urlencode

from tradility.orders import SCHWAB_BASE

WINDOW_DAYS = 60
STRIKES = 8

Send = Callable[[str, str, dict[str, str], bytes | None], tuple[int, dict[str, str], Any]]


def _number(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    # Schwab writes -999 for a figure it does not have
    return number if math.isfinite(number) and number != -999 else None


def _contract(raw: dict[str, Any]) -> dict[str, Any]:
    fields = {
        "bid": "bid",
        "ask": "ask",
        "mark": "mark",
        "delta": "delta",
        "implied_volatility": "volatility",
        "open_interest": "openInterest",
        "volume": "totalVolume",
    }
    return {
        "symbol": str(raw.get("symbol", "")),
        "multiplier": _number(raw.get("multiplier")) or 100.0,
        **{name: _number(raw.get(source)) for name, source in fields.items()},
    }


def straddle(strike: float, call: dict[str, Any], put: dict[str, Any]) -> dict[str, Any] | None:
    """Buying one call and one put at ``strike`` at the asks: cost and the two breakeven prices."""
    asks = (call.get("ask"), put.get("ask"))
    if not all(ask and ask > 0 for ask in asks):
        return None
    premium = sum(asks)
    return {
        "premium": round(premium, 4),
        "cost": round(premium * call["multiplier"], 2),
        "breakeven_low": round(strike - premium, 4),
        "breakeven_high": round(strike + premium, 4),
    }


def parse_chain(payload: Any) -> list[dict[str, Any]]:
    """Expiries, each with its strikes, the call and put at each and the straddle cost."""
    expiries: dict[str, dict[float, dict[str, Any]]] = {}
    for kind, key in (("call", "callExpDateMap"), ("put", "putExpDateMap")):
        for expiry_key, strikes in (payload.get(key) or {}).items():
            expiry = str(expiry_key).split(":")[0]
            for strike_text, contracts in (strikes or {}).items():
                strike = _number(strike_text)
                if strike is None or not contracts:
                    continue
                row = expiries.setdefault(expiry, {}).setdefault(strike, {"strike": strike})
                row[kind] = _contract(contracts[0])
    return [
        {
            "expiry": expiry,
            "strikes": [
                {
                    **row,
                    "straddle": (
                        straddle(strike, row["call"], row["put"])
                        if "call" in row and "put" in row
                        else None
                    ),
                }
                for strike, row in sorted(rows.items())
            ],
        }
        for expiry, rows in sorted(expiries.items())
    ]


def schwab_chain(
    ticker: str, send: Send, headers: dict[str, str], today: date | None = None
) -> dict[str, Any] | None:
    """Calls and puts near the money expiring within WINDOW_DAYS; None when there is no chain."""
    today = today or date.today()
    query = urlencode(
        {
            "symbol": ticker,
            "contractType": "ALL",
            "strikeCount": STRIKES,
            "includeUnderlyingQuote": "true",
            "fromDate": today.isoformat(),
            "toDate": (today + timedelta(days=WINDOW_DAYS)).isoformat(),
        }
    )
    status, _, payload = send("GET", f"{SCHWAB_BASE}/marketdata/v1/chains?{query}", headers, None)
    if status != 200 or not isinstance(payload, dict):
        return None
    expiries = parse_chain(payload)
    if not expiries:
        return None
    return {"underlying_price": _number(payload.get("underlyingPrice")), "expiries": expiries}

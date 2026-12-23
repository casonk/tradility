"""Alpha Vantage company overviews, for companies Schwab gave no fundamentals.

Opt-in: it needs a free API key (``TRADILITY_ALPHA_VANTAGE_API_KEY``, or a command that prints one
in ``TRADILITY_ALPHA_VANTAGE_KEY_COMMAND``). The free tier allows very few calls (five a minute and
a small daily number), so each run asks for at most a few symbols, spaced apart, and every answer is
cached for a week; coverage builds up over successive runs. The key is only ever in the request URL,
which is never logged.
"""

from __future__ import annotations

import json
import logging
import os
import shlex
import subprocess
import time
from collections.abc import Callable, Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urlencode
from urllib.request import Request, urlopen

LOGGER = logging.getLogger(__name__)

BASE_URL = "https://www.alphavantage.co/query"
SOURCE = "alpha_vantage"
MAX_CALLS_PER_RUN = 25
SECONDS_BETWEEN_CALLS = 12.5
CACHE_DAYS = 7
CACHE_SCHEMA = 1

GetJson = Callable[[str], Any]

# Tradility figure -> (Alpha Vantage field, multiplier). Ratios Alpha Vantage gives as fractions
# become percent points. Its growth figures are quarter-on-quarter-year, unlike Schwab's yearly
# ones, so they are not mapped under those labels.
FIELDS = {
    "pe": ("PERatio", 1),
    "peg": ("PEGRatio", 1),
    "pb": ("PriceToBookRatio", 1),
    "roe": ("ReturnOnEquityTTM", 100),
    "net_margin": ("ProfitMargin", 100),
    "dividend_yield": ("DividendYield", 100),
    "beta": ("Beta", 1),
    "market_cap": ("MarketCapitalization", 1),
    "eps_ttm": ("EPS", 1),
}


class Unavailable(Exception):
    """The service refused (rate limit, bad key) or could not be reached; stop asking this run."""


def api_key(env: Mapping[str, str] | None = None) -> str:
    env = os.environ if env is None else env
    key = env.get("TRADILITY_ALPHA_VANTAGE_API_KEY", "").strip()
    command = env.get("TRADILITY_ALPHA_VANTAGE_KEY_COMMAND", "").strip()
    if key or not command:
        return key
    try:
        done = subprocess.run(  # noqa: S603
            shlex.split(command), check=True, capture_output=True, text=True, timeout=30
        )
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        LOGGER.warning("Alpha Vantage key command failed: %s", type(exc).__name__)
        return ""
    return done.stdout.strip()


def get_json(url: str, timeout: int = 30) -> Any:
    request = Request(url, headers={"Accept": "application/json", "User-Agent": "tradility/0.2"})
    with urlopen(request, timeout=timeout) as response:  # noqa: S310
        return json.loads(response.read().decode("utf-8"))


def normalize(raw: Mapping[str, Any]) -> dict[str, float]:
    """The known figures of one OVERVIEW reply; "None", "-" and zero placeholders are left out."""
    out: dict[str, float] = {}
    for key, (field, scale) in FIELDS.items():
        try:
            number = float(raw.get(field))
        except (TypeError, ValueError):
            continue
        if number != number or abs(number) == float("inf"):
            continue
        if number == 0 and key != "dividend_yield":
            continue
        out[key] = round(number * scale, 4)
    try:
        gross = float(raw["GrossProfitTTM"]) / float(raw["RevenueTTM"]) * 100
    except (KeyError, TypeError, ValueError, ZeroDivisionError):
        gross = 0.0
    if 0 < gross <= 100:
        out["gross_margin"] = round(gross, 4)
    return out


def fetch_overview(symbol: str, key: str, get: GetJson = get_json) -> dict[str, float]:
    """Figures for one company; empty when Alpha Vantage has none (an ETF or unknown symbol)."""
    url = f"{BASE_URL}?{urlencode({'function': 'OVERVIEW', 'symbol': symbol, 'apikey': key})}"
    try:
        reply = get(url)
    except (OSError, ValueError) as exc:  # HTTPError and URLError are OSErrors
        raise Unavailable(f"request failed ({type(exc).__name__})") from exc
    if not isinstance(reply, dict) or {"Note", "Information", "Error Message"} & set(reply):
        raise Unavailable("rate limited or refused")
    return normalize(reply)


def load_overviews(
    symbols: list[str],
    *,
    key: str,
    cache_path: Path,
    max_calls: int = MAX_CALLS_PER_RUN,
    get: GetJson = get_json,
    sleep: Callable[[float], None] = time.sleep,
    now: datetime | None = None,
) -> dict[str, dict[str, Any]]:
    """Fundamentals entries per symbol, from the cache and a few new requests."""
    now = now or datetime.now(UTC)
    try:
        payload = json.loads(cache_path.read_text(encoding="utf-8"))
        cache = dict(payload["entries"]) if payload["schema_version"] == CACHE_SCHEMA else {}
    except (OSError, ValueError, KeyError, TypeError):
        cache = {}

    def age(symbol: str) -> datetime:
        try:
            return datetime.fromisoformat(cache[symbol]["fetched_at"])
        except (KeyError, TypeError, ValueError):
            return datetime.min.replace(tzinfo=UTC)

    stale = [s for s in symbols if now - age(s) >= timedelta(days=CACHE_DAYS)]
    calls = 0
    for symbol in sorted(stale, key=age)[:max_calls]:  # never-seen and oldest first
        if calls:
            sleep(SECONDS_BETWEEN_CALLS)
        calls += 1
        try:
            figures = fetch_overview(symbol, key, get)
        except Unavailable as exc:
            LOGGER.warning("Alpha Vantage stopped at %s: %s", symbol, exc)
            break
        cache[symbol] = {"fetched_at": now.isoformat(), "figures": figures}
    if calls:
        try:
            cache_path.parent.mkdir(parents=True, exist_ok=True)
            cache_path.write_text(
                json.dumps({"schema_version": CACHE_SCHEMA, "entries": cache}), encoding="utf-8"
            )
        except OSError as exc:
            LOGGER.warning("could not write the Alpha Vantage cache: %s", exc)
    return {
        symbol: {"asset_type": "EQUITY", "figures": entry["figures"], "source": SOURCE}
        for symbol, entry in cache.items()
        if symbol in symbols and entry.get("figures")
    }

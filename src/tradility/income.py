"""Read-only dividend and interest history from Schwab, and attributing it to holdings.

GET requests only. Schwab reports a dividend or interest payment as a ``DIVIDEND_OR_INTEREST``
transaction whose only item is the dollar amount: it carries no ticker symbol, just the security's
name abbreviated the way Schwab prints it (``TEXAS INSTRS INC``, ``AIR PRODS & CHEMS INC``).
:func:`match_ticker` matches that name against the company names Tradility already has, and says
so (``None``) rather than guessing when the name fits no holding or fits several. A unique
canonical name wins. When it fits nothing, the broker's own position description is tried. An
exact line in a local override file names the ticker when two funds still share the words
(Vanguard's S&P 500 ETF and its S&P 500 Value fund).

Interest on cash and money-market funds belongs to no position and is kept apart as ``interest``.
A dividend Schwab reinvests is not in that feed, and it is not in the order history either. It is a
``TRADE`` with no order id. Older rows are labeled ``Dividend Reinvest``; current rows name the
security instead, and those are kept only when a dividend for that name posts to the same account
within a few days. The share purchases sit beside the payments (``reinvested``) so actual
performance can count the shares without counting the cash again.
Account numbers are cut to their last four digits and credentials never leave the token command.
"""

from __future__ import annotations

import argparse
import json
import os
import re
from collections.abc import Callable
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode

from tradility._compat import UTC
from tradility.orders import SCHWAB_BASE, GetJson, http_get_json, write_private
from tradility.sources.schwab import resolve_access_token

LOOKBACK_DAYS = 365
INTEREST_MARKERS = ("MONEY", "SCHWAB1 INT", "BANK INT", "CREDIT INT", "INTEREST")
REINVEST_MARK = (
    "DIVIDEND REINVEST"  # the label older Schwab rows use for a dividend that buys shares
)
REINVEST_WINDOW_DAYS = 90
REINVEST_SPLIT_AT = 2500  # a fuller page may be truncated, so the window is split
REINVEST_MATCH_DAYS = 4  # a reinvestment can post a few days after the dividend it spends
_NOT_A_REINVEST = {None, "", "CURRENCY", "MUTUAL_FUND", "OPTION", "CRYPTO"}

# words that tell a company's name nothing: legal forms, share-class and depositary boilerplate
NOISE = {
    "INC", "CORP", "CORPORATION", "CO", "COMPANY", "LTD", "LIMITED", "CLASS", "CL", "COM", "THE",
    "PLC", "NEW", "DEL", "NV", "SA", "AG", "ADR", "ADS", "ORD", "SHS", "SHARES", "SHARE", "OF",
    "AND", "LLC", "LP", "HLDG", "SPONSORED", "REPS", "EQUIT", "EQUITY", "STOCK", "COMMON",
    "TRUST", "FUND", "ETF", "INDEX", "F", "UNSPONSORED", "FD", "FDS",
}  # fmt: skip
MIN_MARGIN = 0.5  # the best match must beat the runner-up by this much to be believed
# Schwab glues a trailing word onto the one before it: AVERAGEETF, FSPONSORED, TREASINDEX.
_GLUED_SUFFIXES = (
    "UNSPONSORED",
    "SPONSORED",
    "SHARES",
    "INDEX",
    "CLASS",
    "TRUST",
    "FUND",
    "ETF",
    "ADR",
    "ADS",
)
_TICKER = re.compile(r"[A-Z0-9][A-Z0-9.^=-]{0,19}")


def _num(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if number == number and abs(number) != float("inf") else None


def kind_of(description: str) -> str:
    """``interest`` for cash and money-market interest, else ``dividend``."""
    upper = description.upper()
    return "interest" if any(marker in upper for marker in INTEREST_MARKERS) else "dividend"


def schwab_income(raw: dict[str, Any], account: str) -> dict[str, Any] | None:
    amount = _num(raw.get("netAmount"))
    if amount is None or str(raw.get("status", "VALID")).upper() != "VALID":
        return None
    description = str(raw.get("description", "")).strip()
    symbol = ""
    for item in raw.get("transferItems") or []:
        instrument = item.get("instrument") or {}
        if instrument.get("assetType") not in (None, "CURRENCY") and instrument.get("symbol"):
            symbol = str(instrument["symbol"]).upper()
            break
    return {
        "broker": "schwab",
        "account": account,
        "date": str(raw.get("tradeDate") or raw.get("time") or "")[:10],
        "amount": amount,
        "kind": kind_of(description),
        "description": description[:80],
        "symbol": symbol,
        "qualified": bool(raw.get("qualifiedDividend")),
    }


def fetch_schwab(token: str, get: GetJson, now: datetime) -> list[dict[str, Any]]:
    headers = {"Authorization": f"Bearer {token}"}
    accounts = get(f"{SCHWAB_BASE}/trader/v1/accounts/accountNumbers", headers)
    out: list[dict[str, Any]] = []
    for account in accounts if isinstance(accounts, list) else []:
        digest = str(account.get("hashValue", ""))
        if not digest:
            continue
        query = urlencode(
            {
                "startDate": (now - timedelta(days=LOOKBACK_DAYS)).strftime(
                    "%Y-%m-%dT%H:%M:%S.000Z"
                ),
                "endDate": now.strftime("%Y-%m-%dT%H:%M:%S.000Z"),
                "types": "DIVIDEND_OR_INTEREST",
            }
        )
        page = get(f"{SCHWAB_BASE}/trader/v1/accounts/{digest}/transactions?{query}", headers)
        mask = str(account.get("accountNumber", ""))[-4:]
        for raw in page if isinstance(page, list) else []:
            if isinstance(raw, dict) and (row := schwab_income(raw, mask)):
                out.append(row)
    return sorted(out, key=lambda r: (r["date"], r["description"]))


def _norm_desc(text: str) -> str:
    return " ".join(str(text).upper().split())


def reinvest_lots(raw: dict[str, Any], account: str) -> list[dict[str, Any]]:
    """Share purchases from one dividend reinvestment, or nothing for any other trade.

    Older rows are labeled ``Dividend Reinvest``. Current rows name the security, carry no order
    id and no commission, and are confirmed against the dividend itself by :func:`confirmed_reinvested`.
    A money-market sweep is not one of these.
    """
    if str(raw.get("status", "VALID")).upper() != "VALID":
        return []
    items = [item for item in (raw.get("transferItems") or []) if isinstance(item, dict)]
    description = _norm_desc(raw.get("description") or "")
    legacy = description == REINVEST_MARK
    if not legacy and (
        raw.get("orderId")
        or any(item.get("feeType") for item in items)
        or not description
        or kind_of(description) == "interest"
    ):
        return []
    day = str(raw.get("tradeDate") or raw.get("time") or "")[:10]
    lots: list[dict[str, Any]] = []
    for item in items:
        instrument = item.get("instrument") or {}
        symbol = str(instrument.get("symbol") or "").upper()
        if instrument.get("assetType") in _NOT_A_REINVEST or item.get("feeType") or not symbol:
            continue
        effect = str(item.get("positionEffect") or "OPENING").upper()
        if effect not in ("OPENING", ""):
            continue
        quantity = _num(item.get("amount"))
        if quantity is None or quantity <= 0:
            continue
        cost = _num(item.get("cost"))
        amount = abs(cost) if cost else None
        price = _num(item.get("price"))
        if price is None or price <= 0:
            price = amount / quantity if amount else None
        if price is None or price <= 0:
            continue
        if amount is None:
            amount = quantity * price
        lots.append(
            {
                "broker": "schwab",
                "account": account,
                "date": day,
                "symbol": symbol,
                "quantity": quantity,
                "price": price,
                "amount": round(amount, 2),
                "description": description or REINVEST_MARK,
            }
        )
    return lots


def _same_payout(lot: dict[str, Any], payment: dict[str, Any]) -> bool:
    """True when this purchase is the dividend named on the payment."""
    if str(lot.get("account", "")) != str(payment.get("account", "")):
        return False
    try:
        bought = date.fromisoformat(str(lot.get("date", ""))[:10])
        paid = date.fromisoformat(str(payment.get("date", ""))[:10])
    except ValueError:
        return False
    if not paid <= bought <= paid + timedelta(days=REINVEST_MATCH_DAYS):
        return False
    symbol = str(payment.get("symbol") or "").upper()
    if symbol and symbol == str(lot.get("symbol") or "").upper():
        return True
    trade_name = _norm_desc(lot.get("description") or "")
    paid_name = _norm_desc(payment.get("description") or "")
    if len(trade_name) < 3 or len(paid_name) < 3:
        return False
    return trade_name == paid_name or trade_name in paid_name or paid_name in trade_name


def confirmed_reinvested(
    lots: list[dict[str, Any]], payments: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Keep labeled reinvestments, and company-named ones that match a dividend payment."""
    dividends = [row for row in payments if row.get("kind") == "dividend"]
    kept: list[dict[str, Any]] = []
    for lot in lots:
        if _norm_desc(lot.get("description") or "") == REINVEST_MARK or any(
            _same_payout(lot, payment) for payment in dividends
        ):
            kept.append(lot)
    return kept


def _date_windows(start: date, stop: date, span_days: int) -> list[tuple[date, date]]:
    """Inclusive ``[start, stop]`` cut into pieces of at most ``span_days``."""
    windows: list[tuple[date, date]] = []
    cursor = start
    while cursor <= stop:
        end = min(cursor + timedelta(days=span_days - 1), stop)
        windows.append((cursor, end))
        cursor = end + timedelta(days=1)
    return windows


def fetch_reinvested(token: str, get: GetJson, now: datetime) -> list[dict[str, Any]]:
    """Dividend reinvestments over the same year as the cash dividends, read with GET only.

    These are trades, not orders, so the order history does not have them. The transactions
    endpoint can stop after a few thousand rows, so the year is read in short windows and a
    window that comes back full is split.
    """
    headers = {"Authorization": f"Bearer {token}"}
    accounts = get(f"{SCHWAB_BASE}/trader/v1/accounts/accountNumbers", headers)
    floor = (now - timedelta(days=LOOKBACK_DAYS)).date()
    end_day = now.date()
    out: list[dict[str, Any]] = []
    for account in accounts if isinstance(accounts, list) else []:
        digest = str(account.get("hashValue", ""))
        if not digest:
            continue
        mask = str(account.get("accountNumber", ""))[-4:]
        pending = _date_windows(floor, end_day, REINVEST_WINDOW_DAYS)
        while pending:
            start, stop = pending.pop()
            query = urlencode(
                {
                    "startDate": f"{start.isoformat()}T00:00:00.000Z",
                    "endDate": f"{stop.isoformat()}T23:59:59.000Z",
                    "types": "TRADE",
                }
            )
            page = get(f"{SCHWAB_BASE}/trader/v1/accounts/{digest}/transactions?{query}", headers)
            rows = page if isinstance(page, list) else []
            if len(rows) >= REINVEST_SPLIT_AT and (stop - start).days >= 1:
                middle = start + (stop - start) // 2
                pending.append((start, middle))
                pending.append((middle + timedelta(days=1), stop))
                continue
            for raw in rows:
                if isinstance(raw, dict):
                    out.extend(reinvest_lots(raw, mask))
    return sorted(out, key=lambda row: (row["date"], row["symbol"], row["account"]))


def collect(
    get: GetJson = http_get_json,
    env: dict[str, str] | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """The income export; a failing source is recorded by class name only."""
    env = os.environ if env is None else env
    now = now or datetime.now(UTC)
    token = resolve_access_token(
        env.get("TRADILITY_SCHWAB_ACCESS_TOKEN", ""),
        env.get("TRADILITY_SCHWAB_TOKEN_COMMAND", ""),
    )
    if token.error:
        return {
            "version": 1,
            "generated_at": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "sources": {"schwab": {"ok": False, "error": token.error}},
            "income": [],
            "reinvested": [],
        }
    try:
        rows = fetch_schwab(token.token, get, now)
        source: dict[str, Any] = {"ok": True, "rows": len(rows)}
    except (HTTPError, URLError, OSError, ValueError) as exc:
        rows, source = [], {"ok": False, "error": f"request failed: {type(exc).__name__}"}
    reinvested: list[dict[str, Any]] = []
    if source["ok"]:
        try:
            reinvested = confirmed_reinvested(fetch_reinvested(token.token, get, now), rows)
            source["reinvested"] = len(reinvested)
        except (HTTPError, URLError, OSError, ValueError) as exc:
            source["reinvest_error"] = f"request failed: {type(exc).__name__}"
    return {
        "version": 1,
        "generated_at": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "sources": {"schwab": source},
        "income": rows,
        "reinvested": reinvested,
    }


# ── attributing a payment to a holding ───────────────────────────────────────────────────────


def _unglue(word: str) -> list[str]:
    """Split a suffix Schwab printed with no space, and ``CORPORATEBD`` into corporate bond."""
    for suffix in _GLUED_SUFFIXES:
        if word.endswith(suffix) and len(word) > len(suffix):
            return [word[: -len(suffix)], suffix]
    if len(word) >= 6 and word.endswith("BD"):
        return [word[:-2], "BOND"]
    return [word]


def name_tokens(text: str) -> list[str]:
    """The meaningful upper-case words of a company or fund name."""
    cleaned = str(text).upper().replace("&", " ")
    cleaned = cleaned.replace("U.S.A.", "USA").replace("U.S.A", "USA")
    cleaned = cleaned.replace("U.S.", "US").replace("U.S", "US")
    words = re.sub(r"[^A-Z0-9 ]", " ", cleaned).split()
    out: list[str] = []
    for word in words:
        for part in _unglue(word):
            if part not in NOISE and not part.isdigit() and len(part) > 1:
                out.append(part)
    return out


def _abbreviates(short: str, full: str) -> bool:
    """``SVC`` for ``SERVICE``, ``INSTRS`` for ``INSTRUMENTS``: same first letter, letters in order."""
    if short == full or (len(short) >= 3 and full.startswith(short)):
        return True
    if len(short) < 3 or short[0] != full[0] or len(short) > len(full):
        return False
    letters = iter(full)
    return all(c in letters for c in short)


def _take_join(word: str, pool: list[str], name: list[str]) -> list[str] | None:
    """Consecutive name words Schwab printed as one, such as ``SIRIUS`` and ``XM``."""
    for start in range(len(name)):
        available = list(pool)
        built, taken = "", []
        for token in name[start:]:
            if token not in available:
                break
            built += token
            taken.append(token)
            available.remove(token)
            if built == word and len(taken) >= 2:
                return taken
            if len(built) > len(word):
                break
    return None


def match_score(description: list[str], name: list[str]) -> float | None:
    """How well a Schwab description fits a name, or None when a word of it has no home there."""
    if not description or not name:
        return None
    pool, total = list(name), 0.0
    initials = "".join(n[0] for n in name)
    for word in description:
        hit = next((n for n in pool if n == word), None)
        joined: list[str] | None = None
        if hit is not None:
            total += 2
        elif (hit := next((n for n in pool if _abbreviates(word, n)), None)) is not None:
            total += 1
        elif len(word) >= 2 and word == initials[: len(word)]:
            total += 1.5  # an acronym: IBM, or MS for Morgan Stanley
            continue
        elif (joined := _take_join(word, pool, name)) is not None:
            total += 2
            for token in joined:
                pool.remove(token)
            continue
        else:
            return None
        pool.remove(hit)
    return total - 0.3 * len(pool)  # words of the name left unexplained count against it


def _scored(description: str, names: dict[str, str]) -> list[tuple[float, str]]:
    words = name_tokens(description)
    return sorted(
        (
            (score, ticker)
            for ticker, name in names.items()
            if (score := match_score(words, name_tokens(name))) is not None
        ),
        reverse=True,
    )


def _winner(scored: list[tuple[float, str]]) -> str | None:
    if not scored or (len(scored) > 1 and scored[0][0] - scored[1][0] < MIN_MARGIN):
        return None
    return scored[0][1]


def match_ticker(description: str, names: dict[str, str]) -> str | None:
    """The one ticker whose name fits ``description`` clearly better than any other, else None."""
    return _winner(_scored(description, names))


def _description_confirms(
    description: str, scored: list[tuple[float, str]], fallback: dict[str, str]
) -> str | None:
    """The canonical leader, when position descriptions agree by a clear margin.

    One canonical name can lead by less than :data:`MIN_MARGIN`. The position descriptions may
    confirm that leader. They may not hand the payment to a different holding.
    """
    if len(scored) < 2 or not fallback or scored[0][0] <= scored[1][0]:
        return None
    leader = scored[0][1]
    rivals = {ticker: fallback[ticker] for _, ticker in scored if ticker in fallback}
    if leader not in rivals:
        return None
    if _winner(_scored(description, rivals)) == leader:
        return leader
    return None


def default_overrides_path(env: dict[str, str] | None = None) -> Path:
    """Where exact payment-description overrides live. ``TRADILITY_DIVIDEND_NAMES_FILE`` wins."""
    env = os.environ if env is None else env
    chosen = env.get("TRADILITY_DIVIDEND_NAMES_FILE", "")
    if chosen:
        return Path(chosen).expanduser()
    root = env.get("XDG_STATE_HOME", "")
    base = Path(root).expanduser() if root else Path.home() / ".local" / "state"
    return base / "tradility" / "dividend-names.json"


def load_overrides(path: Path) -> dict[str, str]:
    """Exact Schwab payment description to ticker. A missing or unreadable file is no overrides."""
    try:
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    pairs = raw.get("names") if isinstance(raw, dict) else None
    if not isinstance(pairs, dict):
        return {}
    found: dict[str, str] = {}
    for key, ticker in pairs.items():
        description = _norm_desc(key)
        symbol = str(ticker).strip().upper()
        if description and _TICKER.fullmatch(symbol):
            found[description] = symbol
    return found


def _override_ticker(
    description: str, overrides: dict[str, str] | None, names: dict[str, str]
) -> str | None:
    if not overrides:
        return None
    ticker = overrides.get(_norm_desc(description))
    if ticker and ticker in names:
        return ticker
    return None


def attribute(
    rows: list[dict[str, Any]],
    names: dict[str, str],
    lookup: Callable[[str, dict[str, str]], str | None] = match_ticker,
    descriptions: dict[str, str] | None = None,
    overrides: dict[str, str] | None = None,
) -> list[dict[str, Any]]:
    """Each dividend row with a ``ticker`` (or None); interest rows are left for the caller.

    A symbol Schwab did send is used as-is. An exact override wins next, then a canonical name
    that leads clearly. A canonical leader that is only barely ahead is kept when the position
    descriptions agree. The position description is used on its own only when no canonical name
    fits, so a short name inside a longer fund name keeps its own match. A tie stays unattributed.
    """
    fallback = {k: v for k, v in (descriptions or {}).items() if v}
    cache: dict[str, str | None] = {}

    def resolve(description: str) -> str | None:
        chosen = _override_ticker(description, overrides, names)
        if chosen:
            return chosen
        if lookup is not match_ticker:
            return lookup(description, names)
        scored = _scored(description, names)
        if (hit := _winner(scored)) is not None:
            return hit
        if (hit := _description_confirms(description, scored, fallback)) is not None:
            return hit
        if scored or not fallback:
            return None
        return match_ticker(description, fallback)

    out = []
    for row in rows:
        if row.get("kind") == "interest":
            out.append({**row, "ticker": None})
            continue
        symbol = str(row.get("symbol", "")).upper()
        if symbol and symbol in names:
            out.append({**row, "ticker": symbol})
            continue
        description = str(row.get("description", ""))
        if description not in cache:
            cache[description] = resolve(description)
        out.append({**row, "ticker": cache[description]})
    return out


def unattributed_payments(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Dividend descriptions that matched no holding, with how many payments used each."""
    counts: dict[str, int] = {}
    for row in rows:
        if row.get("kind") != "dividend" or row.get("ticker"):
            continue
        description = " ".join(str(row.get("description") or "").split())
        if description:
            counts[description] = counts.get(description, 0) + 1
    return [
        {"description": description, "count": counts[description]}
        for description in sorted(counts, key=lambda item: (-counts[item], item))
    ]


def _previous_reinvested(path: Path) -> list[dict[str, Any]]:
    """Lots already saved, kept when a new reinvest fetch fails so the file is not wiped."""
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    rows = payload.get("reinvested") if isinstance(payload, dict) else None
    if not isinstance(rows, list):
        return []
    return [row for row in rows if isinstance(row, dict)]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Fetch read-only dividend and interest history.")
    parser.add_argument("--output", default="exports/tradility-income.json", metavar="PATH")
    args = parser.parse_args(argv)
    result = collect()
    info = result["sources"]["schwab"]
    if not info["ok"]:
        print(f"schwab: {info['error']}")
        return 1  # keep the previous export rather than replacing it with an empty one
    if info.get("reinvest_error"):
        kept = _previous_reinvested(Path(args.output))
        if kept:
            result["reinvested"] = kept
        print(f"schwab reinvest: {info['reinvest_error']}")
    write_private(Path(args.output), result)
    print(
        f"schwab: {info['rows']} dividend and interest payments, "
        f"{len(result.get('reinvested') or [])} reinvested"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

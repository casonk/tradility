"""Place and cancel orders at Schwab and Binance.US, behind a policy, a preview and a confirmation.

Nothing here runs unless the owner-only policy file says ``enabled = true`` (the default is off),
and nothing is ever sent without the two steps a person completes:

1. ``Trader.preview`` checks the order against the policy (broker and ticker allowlists, a
   per-order and a daily dollar cap, a price band around the last price), asks the broker to
   validate it without placing it (Schwab ``previewOrder``, Binance.US ``order/test``) and returns
   a single-use preview token plus the exact phrase to type back, such as ``BUY AAPL``.
2. ``Trader.confirm`` takes that token and phrase, re-checks the policy (including the day's total
   from the audit log), writes the attempt to the audit log, and only then sends the order. The
   order is the one that was previewed; the token cannot be reused or changed.

Every step is appended to an owner-only audit log. An order whose outcome is unknown (a timeout)
is counted against the daily cap and reported as unknown, never retried. Credentials come from the
same hand-off commands as the order reader (``TRADILITY_SCHWAB_TOKEN_COMMAND``) plus a separate
trade-enabled Binance.US pair (``TRADILITY_BINANCE_TRADE_CREDENTIAL_COMMAND``); no value is ever
logged, audited or returned.
"""

from __future__ import annotations

import dataclasses
import hashlib
import hmac
import json
import math
import os
import re
import secrets
import shlex
import subprocess
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from tradility import intraday, options
from tradility._compat import UTC, tomllib
from tradility.orders import BINANCE_BASE, SCHWAB_BASE
from tradility.sources.schwab import resolve_access_token

SIDES = ("buy", "sell")
KINDS = ("market", "limit")
# Schwab's trading sessions: regular hours, pre-market only (AM), after-hours only (PM) and the
# extended session that spans all three (SEAMLESS); and its order durations.
SESSIONS = ("normal", "extended", "am", "pm")
SESSION_API = {"normal": "NORMAL", "extended": "SEAMLESS", "am": "AM", "pm": "PM"}
TIFS = ("day", "gtc", "fok", "ioc", "end_of_week", "end_of_month", "next_end_of_month")
TIF_API = {
    "day": "DAY",
    "gtc": "GOOD_TILL_CANCEL",
    "fok": "FILL_OR_KILL",
    "ioc": "IMMEDIATE_OR_CANCEL",
    "end_of_week": "END_OF_WEEK",
    "end_of_month": "END_OF_MONTH",
    "next_end_of_month": "NEXT_END_OF_MONTH",
}
TICKER = re.compile(r"[A-Z0-9][A-Z0-9.^=-]{0,19}")
PREVIEW_TTL_SECONDS = 120
MAX_PREVIEWS = 50

Send = Callable[[str, str, dict[str, str], bytes | None], tuple[int, dict[str, str], Any]]


class TradingError(Exception):
    """A refusal or failure whose message is safe to show (it never holds a credential)."""


def default_policy_path() -> Path:
    base = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config"))
    return Path(os.environ.get("TRADILITY_TRADING_POLICY", base / "tradility" / "trading.toml"))


def default_audit_path() -> Path:
    base = Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local" / "state"))
    return Path(os.environ.get("TRADILITY_TRADE_AUDIT", base / "tradility" / "trade-audit.jsonl"))


# -- policy -------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Policy:
    enabled: bool = False
    per_order_usd: float = 0.0
    daily_usd: float = 0.0
    price_band_pct: float = 0.0
    brokers: tuple[str, ...] = ()
    tickers: frozenset[str] = frozenset()
    schwab_accounts: tuple[str, ...] = ()  # last digits of each Schwab account that may be traded
    # Fidelity has no order API: these accounts only get a prepared ticket you submit yourself
    fidelity_accounts: tuple[str, ...] = ()
    # "off": a ticket you submit yourself; "stage": fill Fidelity's ticket and check its preview, never
    # submit; "submit": the final button may also be pressed (after a verified stage and your confirmation)
    fidelity_automation: str = "off"
    buy_offset_pct: float = -2.5  # the order form's default limit price relative to the mark
    sell_offset_pct: float = 2.5
    default_session: str = "normal"  # what the order form starts with: "normal" or "extended"
    default_tif: str = "gtc"  # "gtc" or "day"
    # How an order is confirmed after its preview: "phrase" (type BUY AAPL) or "button" (a click).
    # Withdrawals and cancels always need their typed phrase.
    confirmation: str = "phrase"
    # The most orders one ladder (batch) may send; each still obeys the per-order cap, the price band
    # and the daily total.
    max_batch_orders: int = 10
    # One-click order shapes: (name, side, offset_pct from the mark, tif or "", session or "")
    templates: tuple[tuple[str, str, float, str, str], ...] | None = None  # None: the built-in set
    # Withdrawals are off unless this section turns them on, and only go to listed addresses.
    withdrawals_enabled: bool = False
    withdraw_per_usd: float = 0.0
    withdraw_daily_usd: float = 0.0
    # (label, coin, network, address) for each pre-approved destination
    withdraw_addresses: tuple[tuple[str, str, str, str], ...] = ()

    def check_ticker(self, ticker: str) -> None:
        if "*" not in self.tickers and ticker not in self.tickers:
            raise TradingError(f"{ticker} is not on the trading allowlist")

    def allows(self, ticker: str) -> bool:
        return "*" in self.tickers or ticker in self.tickers


DEFAULT_TEMPLATES = tuple(
    (
        f"{'Buy' if side == 'buy' else 'Sell'} {pct}% {'under' if side == 'buy' else 'over'}",
        side,
        sign * pct,
        "",
        "",
    )
    for side, sign in (("buy", -1), ("sell", 1))
    for pct in (1, 2, 4, 8)
)


def _templates(raw: Any) -> tuple[tuple[str, str, float, str, str], ...] | None:
    """The policy's ``[[templates]]``; None when absent, which means the built-in 1/2/4/8% set."""
    if raw is None:
        return None
    if not isinstance(raw, list) or len(raw) > 24:
        raise TradingError("trading policy templates: a list of at most 24")
    out = []
    for item in raw:
        name = str(item["name"]).strip()
        side = str(item["side"]).lower()
        offset = float(item["offset_pct"])
        tif = str(item.get("tif", "")).lower()
        session = str(item.get("session", "")).lower()
        if (
            not name
            or len(name) > 32
            or side not in SIDES
            or not math.isfinite(offset)
            or abs(offset) > 50
        ):
            raise TradingError(
                "trading policy template needs a name, a side and an offset within 50%"
            )
        if (tif and tif not in TIFS) or (session and session not in SESSIONS):
            raise TradingError("trading policy template has an unknown duration or session")
        out.append((name, side, offset, tif, session))
    return tuple(out)


def load_policy(path: Path | None = None) -> Policy:
    """The policy, or a disabled one when the file is missing; an unreadable file refuses to trade."""
    path = path or default_policy_path()
    try:
        raw = tomllib.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return Policy()
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise TradingError(f"trading policy is unreadable ({type(exc).__name__})") from exc
    if path.stat().st_mode & 0o077:
        raise TradingError("trading policy must be owner-only (chmod 600)")
    try:
        policy = Policy(
            enabled=raw.get("enabled") is True,
            per_order_usd=float(raw.get("per_order_usd", 0)),
            daily_usd=float(raw.get("daily_usd", 0)),
            price_band_pct=float(raw.get("price_band_pct", 0)),
            brokers=tuple(str(b) for b, on in (raw.get("brokers") or {}).items() if on is True),
            tickers=frozenset(str(t).upper() for t in raw.get("tickers", [])),
            schwab_accounts=tuple(
                str(a).strip()
                for a in (raw.get("schwab") or {}).get("accounts", [])
                if str(a).strip()
            ),
            fidelity_accounts=tuple(
                str(a).strip()
                for a in (raw.get("fidelity") or {}).get("accounts", [])
                if str(a).strip()
            ),
            fidelity_automation=str((raw.get("fidelity") or {}).get("automation", "off")).lower(),
            buy_offset_pct=float((raw.get("defaults") or {}).get("buy_offset_pct", -2.5)),
            sell_offset_pct=float((raw.get("defaults") or {}).get("sell_offset_pct", 2.5)),
            default_session=str((raw.get("defaults") or {}).get("session", "normal")).lower(),
            default_tif=str((raw.get("defaults") or {}).get("time_in_force", "gtc")).lower(),
            confirmation=str((raw.get("defaults") or {}).get("confirmation", "phrase")).lower(),
            max_batch_orders=int(raw.get("max_batch_orders", 10)),
            templates=_templates(raw.get("templates")),
            withdrawals_enabled=(raw.get("withdrawals") or {}).get("enabled") is True,
            withdraw_per_usd=float((raw.get("withdrawals") or {}).get("per_withdrawal_usd", 0)),
            withdraw_daily_usd=float((raw.get("withdrawals") or {}).get("daily_withdrawal_usd", 0)),
            withdraw_addresses=tuple(
                (
                    str(a["label"]).strip(),
                    str(a["coin"]).upper(),
                    str(a.get("network", "")),
                    str(a["address"]).strip(),
                )
                for a in (raw.get("withdrawals") or {}).get("addresses", [])
            ),
        )
    except (TypeError, ValueError, KeyError, AttributeError) as exc:
        raise TradingError("trading policy has a bad value") from exc
    if policy.fidelity_automation not in ("off", "stage", "submit"):
        raise TradingError("trading policy [fidelity] automation is off, stage or submit")
    if not 1 <= policy.max_batch_orders <= 50:
        raise TradingError("trading policy max_batch_orders is between 1 and 50")
    if policy.confirmation not in ("phrase", "button"):
        raise TradingError("trading policy defaults: confirmation is phrase or button")
    if policy.default_session not in SESSIONS or policy.default_tif not in TIFS:
        raise TradingError(
            "trading policy defaults: session is normal or extended, time_in_force is gtc or day"
        )
    if not all(
        math.isfinite(v) and v >= 0 for v in (policy.withdraw_per_usd, policy.withdraw_daily_usd)
    ):
        raise TradingError("withdrawal limits must be finite and not negative")
    if not all(math.isfinite(v) for v in (policy.buy_offset_pct, policy.sell_offset_pct)):
        raise TradingError("trading policy default offsets must be finite")
    if not all(
        math.isfinite(v) and v >= 0
        for v in (policy.per_order_usd, policy.daily_usd, policy.price_band_pct)
    ):
        raise TradingError("trading policy limits must be finite and not negative")
    return policy


# -- the order ----------------------------------------------------------------------------------


@dataclass(frozen=True)
class Order:
    ticker: str
    side: str
    kind: str
    quantity: float
    price: float | None = None
    account: str = ""  # a Schwab account's last digits; Binance.US has one account
    session: str = "normal"  # "extended" also trades pre-market and after hours (Schwab SEAMLESS)
    tif: str = "gtc"  # "gtc" rests until filled or cancelled; "day" expires at the close
    venue: str = ""  # "fidelity" for a ticket prepared for Fidelity (nothing is ever sent there)
    replaces: str = ""  # an open Schwab order id this one takes the place of

    @property
    def broker(self) -> str:
        if self.venue:
            return self.venue
        return "binance" if self.ticker.endswith("-USD") else "schwab"

    @property
    def phrase(self) -> str:
        if self.replaces:
            return f"REPLACE {self.replaces}"
        return f"{self.side.upper()} {self.ticker}"


def parse_order(raw: Any) -> Order:
    if not isinstance(raw, dict):
        raise TradingError("an order is an object")
    ticker = str(raw.get("ticker", "")).strip().upper()
    if not TICKER.fullmatch(ticker):
        raise TradingError("a ticker is required")
    side, kind = raw.get("side"), raw.get("kind", "limit")
    if side not in SIDES:
        raise TradingError("side must be buy or sell")
    if kind not in KINDS:
        raise TradingError("kind must be market or limit")
    try:
        quantity = float(raw.get("quantity"))
    except (TypeError, ValueError) as exc:
        raise TradingError("quantity must be a number") from exc
    if not math.isfinite(quantity) or quantity <= 0:
        raise TradingError("quantity must be positive")
    price: float | None = None
    if kind == "limit":
        try:
            price = float(raw.get("price"))
        except (TypeError, ValueError) as exc:
            raise TradingError("a limit order needs a price") from exc
        if not math.isfinite(price) or price <= 0:
            raise TradingError("price must be positive")
    session = str(raw.get("session", "normal")).strip().lower()
    tif = str(raw.get("tif", "gtc")).strip().lower()
    if session not in SESSIONS:
        raise TradingError("hours must be one of " + ", ".join(SESSIONS))
    if tif not in TIFS:
        raise TradingError("duration must be one of " + ", ".join(TIFS))
    if kind == "market" and session != "normal":
        raise TradingError("a market order can only trade in regular hours; use a limit order")
    if kind == "market" and tif in {"gtc", "end_of_week", "end_of_month", "next_end_of_month"}:
        raise TradingError(
            "a market order cannot rest; choose day, fill or kill or immediate or cancel"
        )
    if session != "normal" and tif not in {"day", "gtc"}:
        raise TradingError(
            "extended, pre-market and after-hours orders can be day or good till cancelled"
        )
    replaces = str(raw.get("replaces") or "").strip()
    if replaces:
        if ticker.endswith("-USD"):
            raise TradingError("only a Schwab order can be replaced")
        if not re.fullmatch(r"\d{1,20}", replaces):
            raise TradingError("that is not a Schwab order id")
    account = str(raw.get("account", "")).strip()
    return Order(ticker, side, kind, quantity, price, account, session, tif, replaces=replaces)


@dataclass(frozen=True)
class Batch:
    """A ladder: several limit orders on one ticker, previewed and confirmed together.

    A ladder is one side (buys below the price or sells above it) or both at once (a straddle of
    orders around the price, buys below and sells above)."""

    ticker: str
    orders: tuple[Order, ...]

    @property
    def counts(self) -> dict[str, int]:
        return {side: sum(1 for o in self.orders if o.side == side) for side in SIDES}

    @property
    def side(self) -> str:
        counts = self.counts
        return "both" if counts["buy"] and counts["sell"] else ("buy" if counts["buy"] else "sell")

    @property
    def phrase(self) -> str:
        counts = self.counts
        if self.side == "both":
            return f"BUY {counts['buy']} SELL {counts['sell']} {self.ticker}"
        return f"{self.side.upper()} {len(self.orders)} {self.ticker}"


# -- audit --------------------------------------------------------------------------------------


class Audit:
    """An append-only owner-only JSON Lines log; the day's placed total is read back from it."""

    def __init__(self, path: Path | None = None) -> None:
        self.path = path or default_audit_path()

    def write(self, event: str, **fields: Any) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        entry = {"ts": datetime.now(UTC).isoformat(timespec="seconds"), "event": event, **fields}
        fd = os.open(self.path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        with os.fdopen(fd, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(entry, sort_keys=True) + "\n")

    def entries(self) -> list[dict[str, Any]]:
        """Every readable entry, oldest first; a damaged line is skipped."""
        try:
            lines = self.path.read_text(encoding="utf-8").splitlines()
        except OSError:
            return []
        found = []
        for line in lines:
            try:
                entry = json.loads(line)
            except ValueError:
                continue
            if isinstance(entry, dict):
                found.append(entry)
        return found

    def spent_today(
        self, now: datetime | None = None, events: frozenset[str] = frozenset({"placed", "unknown"})
    ) -> float:
        """Notional of every order sent today (UTC), including ones whose outcome is unknown."""
        day = (now or datetime.now(UTC)).date().isoformat()
        total = 0.0
        try:
            lines = self.path.read_text(encoding="utf-8").splitlines()
        except OSError:
            return 0.0
        for line in lines:
            try:
                entry = json.loads(line)
            except ValueError:
                continue
            if entry.get("event") in events and str(entry.get("ts", "")).startswith(day):
                total += float(entry.get("notional", 0) or 0)
        return total


# -- HTTP ---------------------------------------------------------------------------------------


def _positive(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) and number > 0 else None


def http_send(
    method: str, url: str, headers: dict[str, str], body: bytes | None
) -> tuple[int, dict[str, str], Any]:
    request = Request(
        url,
        data=body,
        method=method,
        headers={"Accept": "application/json", "User-Agent": "tradility/0.2", **headers},
    )
    try:
        with urlopen(request, timeout=30) as response:  # noqa: S310
            raw = response.read().decode("utf-8")
            return response.status, dict(response.headers), json.loads(raw) if raw.strip() else {}
    except HTTPError as exc:
        raw = exc.read().decode("utf-8", "replace")
        try:
            payload = json.loads(raw)
        except ValueError:
            payload = {"message": raw[:200]}
        return exc.code, dict(exc.headers), payload


def run_credential_command(command: str) -> dict[str, Any]:
    try:
        done = subprocess.run(  # noqa: S603
            shlex.split(command), check=True, capture_output=True, text=True, timeout=30
        )
        payload = json.loads(done.stdout)
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        raise TradingError(f"credential command failed ({type(exc).__name__})") from exc
    if not isinstance(payload, dict):
        raise TradingError("credential command returned an unexpected value")
    return payload


# -- brokers ------------------------------------------------------------------------------------


@dataclass
class FidelityPending:
    """An order staged on Fidelity's page, waiting to be submitted (or to expire)."""

    order: Order


@dataclass
class Placed:
    broker_order_id: str
    detail: dict[str, Any] = field(default_factory=dict)


def _validation_text(item: dict[str, Any], fallback: str) -> str:
    """The words of one Schwab validation entry (its text is in ``activityMessage``)."""
    return str(item.get("activityMessage") or item.get("message") or fallback)


# Schwab's statuses for an order that is still working and may be changed
REPLACEABLE = frozenset(
    {"WORKING", "QUEUED", "ACCEPTED", "PENDING_ACTIVATION", "AWAITING_CONDITION"}
)


class SchwabTrader:
    name = "schwab"

    def __init__(self, token: str, send: Send) -> None:
        self.headers = {"Authorization": f"Bearer {token}"}
        self._send, self._hashes = send, {}

    def send(self, method: str, url: str, headers: dict[str, str], body: bytes | None):
        """Schwab answers 400 to a GET that declares a JSON body, so only requests with one do."""
        sent = {**headers, "Content-Type": "application/json"} if body is not None else headers
        return self._send(method, url, sent, body)

    def _account_hash(self, mask: str) -> str:
        if mask in self._hashes:
            return self._hashes[mask]
        if not mask:
            raise TradingError("choose which Schwab account to trade in")
        status, _, payload = self.send(
            "GET", f"{SCHWAB_BASE}/trader/v1/accounts/accountNumbers", self.headers, None
        )
        if status != 200 or not isinstance(payload, list):
            raise TradingError(f"Schwab accounts lookup failed (HTTP {status})")
        matches = [a for a in payload if str(a.get("accountNumber", "")).endswith(mask)]
        if len(matches) != 1:
            raise TradingError("that account did not match exactly one Schwab account")
        self._hashes[mask] = str(matches[0]["hashValue"])
        return self._hashes[mask]

    def last_quotes(self, tickers: list[str], chunk: int = 100) -> dict[str, dict[str, float]]:
        """Price (and the session's high, low and volume when given) for many symbols.

        A few requests for all of them; symbols with no usable price are omitted."""
        found: dict[str, dict[str, float]] = {}
        for start in range(0, len(tickers), chunk):
            query = urlencode(
                {"symbols": ",".join(tickers[start : start + chunk]), "fields": "quote"}
            )
            status, _, payload = self.send(
                "GET", f"{SCHWAB_BASE}/marketdata/v1/quotes?{query}", self.headers, None
            )
            if status != 200 or not isinstance(payload, dict):
                continue
            for symbol, entry in payload.items():
                quote = entry.get("quote", {}) if isinstance(entry, dict) else {}
                for field_name in ("mark", "lastPrice", "nAV"):  # funds report a NAV, not a mark
                    price = _positive(quote.get(field_name))
                    if price is not None:
                        row = {"price": price}
                        for key, source in (
                            ("high", "highPrice"),
                            ("low", "lowPrice"),
                            ("volume", "totalVolume"),
                        ):
                            value = _positive(quote.get(source))
                            if value is not None:
                                row[key] = value
                        found[str(symbol).upper()] = row
                        break
        return found

    def last_prices(self, tickers: list[str], chunk: int = 100) -> dict[str, float]:
        return {t: q["price"] for t, q in self.last_quotes(tickers, chunk).items()}

    def last_price(self, ticker: str) -> float:
        query = urlencode({"symbols": ticker, "fields": "quote"})
        status, _, payload = self.send(
            "GET", f"{SCHWAB_BASE}/marketdata/v1/quotes?{query}", self.headers, None
        )
        quote = (payload.get(ticker) or {}).get("quote", {}) if isinstance(payload, dict) else {}
        price = 0.0
        for field_name in ("mark", "lastPrice"):  # the mark first, then the last trade
            try:
                price = float(quote[field_name])
            except (KeyError, TypeError, ValueError):
                continue
            if math.isfinite(price) and price > 0:
                break
        if status != 200 or not math.isfinite(price) or price <= 0:
            raise TradingError("no current price was available for that ticker")
        return price

    @staticmethod
    def body(order: Order) -> bytes:
        payload: dict[str, Any] = {
            "orderType": "MARKET" if order.kind == "market" else "LIMIT",
            "session": SESSION_API[order.session],
            "duration": TIF_API[order.tif],
            "orderStrategyType": "SINGLE",
            "orderLegCollection": [
                {
                    "instruction": order.side.upper(),
                    "quantity": order.quantity,
                    "instrument": {"symbol": order.ticker, "assetType": "EQUITY"},
                }
            ],
        }
        if order.price is not None:
            payload["price"] = f"{order.price:.2f}"
        return json.dumps(payload).encode()

    def preview(self, order: Order) -> dict[str, Any]:
        url = f"{SCHWAB_BASE}/trader/v1/accounts/{self._account_hash(order.account)}/previewOrder"
        status, _, payload = self.send("POST", url, self.headers, self.body(order))
        if status not in (200, 201):
            raise TradingError(f"Schwab rejected the preview (HTTP {status})")
        result = payload.get("orderValidationResult") or {}
        rejects = [
            _validation_text(r, "rejected")
            for r in result.get("rejects") or []
            if isinstance(r, dict)
        ]
        if rejects:
            raise TradingError("Schwab would reject this order: " + "; ".join(rejects)[:300])
        warnings = [
            _validation_text(w, "")
            for w in (result.get("warns") or []) + (result.get("alerts") or [])
            if isinstance(w, dict)
        ]
        return {"warnings": [w for w in warnings if w]}

    def check_replaceable(self, order: Order) -> None:
        """The order being replaced must still be a simple, unfilled order for the same trade.

        A replacement sends the whole new quantity, so a partly filled order is refused rather than
        guessing whether the filled shares were meant to count."""
        base = f"{SCHWAB_BASE}/trader/v1/accounts/{self._account_hash(order.account)}/orders"
        status, _, old = self.send("GET", f"{base}/{order.replaces}", self.headers, None)
        if status != 200 or not isinstance(old, dict):
            raise TradingError(f"Schwab could not read that order (HTTP {status})")
        if str(old.get("status", "")) not in REPLACEABLE:
            raise TradingError(f"that order is no longer open ({old.get('status') or 'unknown'})")
        legs = old.get("orderLegCollection") or []
        if old.get("orderStrategyType", "SINGLE") != "SINGLE" or len(legs) != 1:
            raise TradingError("only a single-leg order without attached orders can be replaced")
        leg = legs[0]
        symbol = str((leg.get("instrument") or {}).get("symbol", ""))
        if symbol != order.ticker or leg.get("instruction") != order.side.upper():
            raise TradingError("a replacement keeps the same symbol and side")
        if float(old.get("filledQuantity") or 0) > 0:
            raise TradingError("that order is partly filled; cancel it and place a new one")

    def place(self, order: Order, client_id: str) -> Placed:
        url = f"{SCHWAB_BASE}/trader/v1/accounts/{self._account_hash(order.account)}/orders"
        method = "POST"
        if order.replaces:  # Schwab cancels the old order and enters this one in a single request
            url, method = f"{url}/{order.replaces}", "PUT"
        status, headers, payload = self.send(method, url, self.headers, self.body(order))
        if status not in (200, 201):
            raise TradingError(
                f"Schwab did not accept the order (HTTP {status}): {str(payload)[:200]}"
            )
        location = next((v for k, v in headers.items() if k.lower() == "location"), "")
        return Placed(location.rstrip("/").rsplit("/", 1)[-1] or "unknown")

    def cancel(self, order_id: str, account: str = "") -> None:
        if not re.fullmatch(r"\d{1,20}", order_id):
            raise TradingError("that is not a Schwab order id")
        url = f"{SCHWAB_BASE}/trader/v1/accounts/{self._account_hash(account)}/orders/{order_id}"
        status, _, payload = self.send("DELETE", url, self.headers, None)
        if status not in (200, 201, 204):
            raise TradingError(
                f"Schwab did not cancel the order (HTTP {status}): {str(payload)[:200]}"
            )


class BinanceTrader:
    name = "binance"

    def __init__(
        self, key: str, secret: str, send: Send, clock: Callable[[], float] = time.time
    ) -> None:
        self.key, self.secret, self.send, self.clock = key, secret, send, clock
        self._rules: dict[str, dict[str, Decimal]] = {}

    def rules(self, ticker: str) -> dict[str, Decimal]:
        """The pair's tick size, lot step, minimum quantity and minimum notional (public, cached)."""
        symbol = self.symbol(ticker)
        if symbol in self._rules:
            return self._rules[symbol]
        status, _, payload = self.send(
            "GET", f"{BINANCE_BASE}/api/v3/exchangeInfo?{urlencode({'symbol': symbol})}", {}, None
        )
        try:
            filters = {f["filterType"]: f for f in payload["symbols"][0]["filters"]}
            rules = {
                "tick": Decimal(str(filters["PRICE_FILTER"]["tickSize"])),
                "step": Decimal(str(filters["LOT_SIZE"]["stepSize"])),
                "min_qty": Decimal(str(filters["LOT_SIZE"]["minQty"])),
            }
            notional = filters.get("NOTIONAL") or filters.get("MIN_NOTIONAL") or {}
            rules["min_notional"] = Decimal(str(notional.get("minNotional", "0")))
        except (KeyError, IndexError, TypeError, ValueError, ArithmeticError) as exc:
            raise TradingError(f"Binance.US does not list {symbol} (HTTP {status})") from exc
        self._rules[symbol] = rules
        return rules

    def round_price(self, ticker: str, price: float) -> float:
        """*price* moved to the nearest multiple of the pair's tick size."""
        tick = self.rules(ticker)["tick"]
        return float((Decimal(str(price)) / tick).to_integral_value(ROUND_HALF_UP) * tick)

    def check_order(self, order: Order) -> None:
        """Refuse an order the exchange's filters would reject, naming what is allowed."""
        rules = self.rules(order.ticker)
        qty = Decimal(str(order.quantity))
        if qty < rules["min_qty"] or qty % rules["step"] != 0:
            step, least = rules["step"].normalize(), rules["min_qty"].normalize()
            raise TradingError(f"quantity must be a multiple of {step:f}, at least {least:f}")
        if order.price is not None:
            price = Decimal(str(order.price))
            if price % rules["tick"] != 0:
                raise TradingError(f"price must be a multiple of {rules['tick'].normalize():f}")
            if qty * price < rules["min_notional"]:
                least = rules["min_notional"].normalize()
                raise TradingError(f"the order is below Binance.US's ${least:f} minimum")

    def _signed(self, method: str, path: str, params: dict[str, Any]) -> tuple[int, Any]:
        query = urlencode({**params, "recvWindow": 10000, "timestamp": int(self.clock() * 1000)})
        signature = hmac.new(self.secret.encode(), query.encode(), hashlib.sha256).hexdigest()
        body = f"{query}&signature={signature}".encode()
        status, _, payload = self.send(
            method,
            f"{BINANCE_BASE}{path}",
            {"X-MBX-APIKEY": self.key, "Content-Type": "application/x-www-form-urlencoded"},
            body,
        )
        return status, payload

    @staticmethod
    def symbol(ticker: str) -> str:
        return ticker.removesuffix("-USD") + "USD"

    def last_quotes(self, tickers: list[str]) -> dict[str, dict[str, float]]:
        return {t: {"price": p} for t, p in self.last_prices(tickers).items()}

    def last_prices(self, tickers: list[str]) -> dict[str, float]:
        """Current price for many coins from one all-symbols request; unlisted coins are omitted."""
        status, _, payload = self.send("GET", f"{BINANCE_BASE}/api/v3/ticker/price", {}, None)
        if status != 200 or not isinstance(payload, list):
            return {}
        by_symbol: dict[str, float] = {}
        for row in payload:
            try:
                price = float(row["price"])
            except (KeyError, TypeError, ValueError):
                continue
            if math.isfinite(price) and price > 0:
                by_symbol[str(row.get("symbol"))] = price
        return {t: by_symbol[self.symbol(t)] for t in tickers if self.symbol(t) in by_symbol}

    def last_price(self, ticker: str) -> float:
        status, _, payload = self.send(
            "GET",
            f"{BINANCE_BASE}/api/v3/ticker/price?{urlencode({'symbol': self.symbol(ticker)})}",
            {},
            None,
        )
        try:
            price = float(payload["price"])
        except (KeyError, TypeError, ValueError):
            price = 0.0
        if status != 200 or not math.isfinite(price) or price <= 0:
            raise TradingError("no current price was available for that ticker")
        return price

    def params(self, order: Order, client_id: str) -> dict[str, Any]:
        params: dict[str, Any] = {
            "symbol": self.symbol(order.ticker),
            "side": order.side.upper(),
            "type": "MARKET" if order.kind == "market" else "LIMIT",
            "quantity": f"{order.quantity:.8f}".rstrip("0").rstrip("."),
            "newClientOrderId": client_id,
        }
        if order.price is not None:
            params["price"] = f"{order.price:.8f}".rstrip("0").rstrip(".")
            params["timeInForce"] = "GTC"
        return params

    def preview(self, order: Order) -> dict[str, Any]:
        status, payload = self._signed("POST", "/api/v3/order/test", self.params(order, "preview"))
        if status != 200:
            raise TradingError(
                f"Binance.US would reject this order: {str(payload.get('msg', status))[:200]}"
            )
        return {"warnings": []}

    def place(self, order: Order, client_id: str) -> Placed:
        status, payload = self._signed("POST", "/api/v3/order", self.params(order, client_id))
        if status != 200:
            raise TradingError(
                f"Binance.US did not accept the order: {str(payload.get('msg', status))[:200]}"
            )
        return Placed(str(payload.get("orderId", "unknown")))

    def cancel(self, order_id: str, symbol: str = "") -> None:
        if not re.fullmatch(r"\d{1,20}", order_id) or not re.fullmatch(r"[A-Z0-9]{5,20}", symbol):
            raise TradingError("cancelling needs the order id and its symbol")
        status, payload = self._signed(
            "DELETE", "/api/v3/order", {"symbol": symbol, "orderId": order_id}
        )
        if status != 200:
            raise TradingError(
                f"Binance.US did not cancel the order: {str(payload.get('msg', status))[:200]}"
            )


class BinanceWithdrawer(BinanceTrader):
    """Withdrawals use their own credentials (a key allowed to withdraw, ideally IP-restricted)."""

    def balance(self, coin: str) -> float:
        status, payload = self._signed("GET", "/api/v3/account", {})
        if status != 200:
            raise TradingError(f"Binance.US account lookup failed (HTTP {status})")
        for row in payload.get("balances", []):
            if str(row.get("asset", "")).upper() == coin:
                return float(row.get("free", 0) or 0)
        return 0.0

    def usd_price(self, coin: str) -> float:
        if coin in {"USD", "USDT", "USDC"}:
            return 1.0
        return self.last_price(f"{coin}-USD")

    def withdraw(self, coin: str, network: str, address: str, amount: float, client_id: str) -> str:
        params: dict[str, Any] = {
            "coin": coin,
            "address": address,
            "amount": f"{amount:.8f}".rstrip("0").rstrip("."),
            "withdrawOrderId": client_id,
        }
        if network:
            params["network"] = network
        status, payload = self._signed("POST", "/sapi/v1/capital/withdraw/apply", params)
        if status != 200:
            raise TradingError(
                f"Binance.US did not accept the withdrawal: {str(payload.get('msg', status))[:200]}"
            )
        return str(payload.get("id", "unknown"))


# -- the trader ---------------------------------------------------------------------------------


class Trader:
    """Previews and confirms orders. *brokers* maps a broker name to a factory, so credentials are
    only fetched when an order needs them."""

    def __init__(
        self,
        policy: Policy,
        brokers: dict[str, Callable[[], Any]],
        audit: Audit | None = None,
        now: Callable[[], float] = time.time,
    ) -> None:
        self.policy, self.brokers, self.audit, self.now = policy, brokers, audit or Audit(), now
        self._previews: dict[str, tuple[Any, float, float]] = {}
        self._lock = threading.Lock()

    def _broker(self, order: Order) -> Any:
        if not self.policy.enabled:
            raise TradingError("trading is turned off in the policy")
        if order.broker not in self.policy.brokers or order.broker not in self.brokers:
            raise TradingError(f"{order.broker} is not enabled for trading")
        self.policy.check_ticker(order.ticker)
        if order.broker == "schwab" and order.account not in self.policy.schwab_accounts:
            raise TradingError("choose one of the Schwab accounts the policy allows")
        return self.brokers[order.broker]()

    accounts_loader: Callable[[], dict[str, Any]] | None = None
    statements_loader: Callable[[], dict[str, Any]] | None = (
        None  # holdings kept at other institutions
    )

    def impact(self, order: Order, last: float) -> dict[str, Any] | None:
        """What the order does to the position: dollars and percentages, in its account and overall.

        A buy adds the order's cost to the position and a sell removes it; paying for a buy moves
        cash into stock, so an account's total is unchanged and only its mix shifts. None when the
        account details are unavailable (the preview still works without them)."""
        if self.accounts_loader is None:
            return None
        try:
            accounts = self.accounts_loader().get("accounts", [])
        # the impact is an extra; a broker hiccup must not block a preview
        except Exception:  # noqa: BLE001
            return None
        if order.venue == "fidelity":
            # Fidelity accounts are known from statements: count them as accounts for this ticket
            try:
                accounts = [*accounts, *((self.statements_loader() or {}).get("accounts") or [])]
            except Exception:  # noqa: BLE001
                return None
        price = order.price if order.price is not None else last
        cost = order.quantity * price
        sign = 1 if order.side == "buy" else -1
        mine = next(
            (
                a
                for a in accounts
                if a.get("broker") == order.broker
                and (
                    order.broker == "binance"
                    or a.get("id") == order.account
                    or a.get("key") == order.account
                )
            ),
            None,
        )
        if mine is None:
            return None
        symbol = order.ticker
        held_here = (mine.get("holdings") or {}).get(symbol, {})
        value_here, qty_here = (
            float(held_here.get("market_value", 0.0)),
            float(held_here.get("quantity", 0.0)),
        )
        total_here = float(mine.get("total_value") or 0.0)
        value_all = sum(
            float((a.get("holdings") or {}).get(symbol, {}).get("market_value", 0.0))
            for a in accounts
        )
        qty_all = sum(
            float((a.get("holdings") or {}).get(symbol, {}).get("quantity", 0.0)) for a in accounts
        )
        total_all = sum(float(a.get("total_value") or 0.0) for a in accounts)

        def pct(part: float, whole: float) -> float | None:
            return part / whole * 100 if whole > 0 else None

        after_here, after_all = value_here + sign * cost, value_all + sign * cost
        cash = mine.get("cash")
        power = mine.get("spendable")
        power = mine.get("buying_power") if power is None else power
        return {
            "symbol": symbol,
            "cost": cost,
            "account": {
                "label": mine.get("label"),
                "quantity": {"before": qty_here, "after": qty_here + sign * order.quantity},
                "value": {"before": value_here, "after": after_here},
                "percent": {
                    "before": pct(value_here, total_here),
                    "after": pct(after_here, total_here),
                },
                "total": total_here,
                "cash_after": None if cash is None else float(cash) - sign * cost,
                "buying_power_after": None if power is None else float(power) - sign * cost,
            },
            "holdings": self.holdings_rows(
                symbol, accounts, mine, sign * cost, sign * order.quantity
            ),
            "everything": self._with_statements(
                symbol, value_all, qty_all, total_all, cost, sign, order
            ),
            "overall": {
                "quantity": {"before": qty_all, "after": qty_all + sign * order.quantity},
                "value": {"before": value_all, "after": after_all},
                "percent": {
                    "before": pct(value_all, total_all),
                    "after": pct(after_all, total_all),
                },
                "total": total_all,
            },
        }

    @staticmethod
    def holdings_rows(
        symbol: str,
        accounts: list[dict[str, Any]],
        chosen: dict[str, Any] | None = None,
        value_change: float = 0.0,
        qty_change: float = 0.0,
    ) -> list[dict[str, Any]]:
        """Where *symbol* is held now, account by account (and after the order, in the chosen one)."""
        rows = []
        for a in accounts:
            held = (a.get("holdings") or {}).get(symbol, {})
            qty, value = float(held.get("quantity", 0.0)), float(held.get("market_value", 0.0))
            total = float(a.get("total_value") or 0.0)
            row = {
                "label": a.get("label"),
                "id": a.get("id"),
                "broker": a.get("broker"),
                "quantity": qty,
                "value": value,
                "percent": value / total * 100 if total > 0 else None,
                "total": total,
                # what these shares cost on average, where the broker says (Schwab does)
                "average_price": held.get("average_price"),
            }
            if chosen is not None and a is chosen:
                after = value + value_change
                row.update(
                    chosen=True,
                    quantity_after=qty + qty_change,
                    value_after=after,
                    percent_after=after / total * 100 if total > 0 else None,
                )
            rows.append(row)
        return rows

    def holdings_for(self, ticker: str) -> dict[str, Any]:
        """Where a ticker is held today: every live account and any statement institution."""
        ticker = str(ticker).strip().upper()
        if not TICKER.fullmatch(ticker):
            raise TradingError("a ticker is required")
        accounts = (self.accounts_loader().get("accounts", [])) if self.accounts_loader else []
        statements = []
        if self.statements_loader:
            try:
                other = self.statements_loader()
            except Exception:  # noqa: BLE001 - an extra
                other = {}
            held = (other.get("holdings") or {}).get(ticker)
            if held:
                institutions = list(other["institutions"].values())
                statements = [
                    {
                        "name": ", ".join(i["name"] for i in institutions),
                        "as_of": max(i["as_of"] for i in institutions),
                        **held,
                    }
                ]
        return {
            "symbol": ticker,
            "accounts": self.holdings_rows(ticker, accounts),
            "statements": statements,
        }

    def _with_statements(
        self,
        symbol: str,
        value_all: float,
        qty_all: float,
        total_all: float,
        cost: float,
        sign: int,
        order: Order,
    ) -> dict[str, Any] | None:
        """The same position counting institutions that are not read live (e.g. Fidelity, from statements)."""
        if self.statements_loader is None:
            return None
        try:
            other = self.statements_loader()
        except Exception:  # noqa: BLE001 - an extra; never blocks a preview
            return None
        if not other:
            return None
        held = other.get("holdings", {}).get(symbol, {})
        value = value_all + float(held.get("market_value", 0.0))
        qty = qty_all + float(held.get("quantity", 0.0))
        total = total_all + sum(float(i.get("total", 0.0)) for i in other["institutions"].values())
        after = value + sign * cost
        return {
            "institutions": [
                {"name": i["name"], "as_of": i["as_of"], "total": i["total"]}
                for i in other["institutions"].values()
            ],
            "quantity": {"before": qty, "after": qty + sign * order.quantity},
            "value": {"before": value, "after": after},
            "percent": {
                "before": value / total * 100 if total > 0 else None,
                "after": after / total * 100 if total > 0 else None,
            },
            "total": total,
        }

    def quotes(self, tickers: list[str]) -> dict[str, Any]:
        """Current prices for many tickers at once (read-only); unavailable ones are left out."""
        wanted = list(dict.fromkeys(str(t).strip().upper() for t in tickers))
        wanted = [t for t in wanted if TICKER.fullmatch(t) and self.policy.allows(t)]
        if not self.policy.enabled:
            raise TradingError("trading is turned off in the policy")
        groups = {
            "binance": [t for t in wanted if t.endswith("-USD")],
            "schwab": [t for t in wanted if not t.endswith("-USD")],
        }
        found: dict[str, dict[str, float]] = {}
        for name, group in groups.items():
            if not group:
                continue
            try:
                if name in self.policy.brokers and name in self.brokers:
                    found.update(self.brokers[name]().last_quotes(group))
                elif name == "binance":
                    # Coin prices are public: show them even when Binance trading is not enabled.
                    found.update(BinanceTrader("", "", http_send).last_quotes(group))
            except (TradingError, OSError, ValueError):
                continue  # one broker failing must not hide the other's prices
        return {
            "quotes": {t: q["price"] for t, q in found.items()},
            "sessions": {
                t: {k: v for k, v in q.items() if k != "price"}
                for t, q in found.items()
                if len(q) > 1
            },
            "as_of": datetime.now(UTC).isoformat(timespec="seconds"),
            "requested": len(wanted),
        }

    def _research_ticker(self, ticker: str) -> str:
        """A ticker that may be looked up: the same switch and allowlist as its quote."""
        ticker = str(ticker).strip().upper()
        if not TICKER.fullmatch(ticker):
            raise TradingError("a ticker is required")
        if not self.policy.enabled:
            raise TradingError("trading is turned off in the policy")
        self.policy.check_ticker(ticker)
        return ticker

    def session_vwap(self, ticker: str) -> dict[str, Any]:
        """Today's (or the newest session's) VWAP from intraday bars (read-only)."""
        ticker = self._research_ticker(ticker)
        try:
            if ticker.endswith("-USD"):
                found = intraday.binance_session(ticker)  # public data; no key needed
            else:
                if "schwab" not in self.policy.brokers or "schwab" not in self.brokers:
                    raise TradingError("a stock's session VWAP needs Schwab to be enabled")
                broker = self.brokers["schwab"]()
                found = intraday.schwab_session(ticker, broker.send, broker.headers)
        except (OSError, URLError, ValueError) as exc:
            raise TradingError(f"intraday bars are unavailable ({type(exc).__name__})") from exc
        if found is None:
            raise TradingError("no intraday bars were available for that ticker")
        return {"ticker": ticker, **found}

    def option_chain(self, ticker: str) -> dict[str, Any]:
        """A stock's near-term option chain with straddle costs (read-only; no option orders exist)."""
        ticker = self._research_ticker(ticker)
        if ticker.endswith("-USD"):
            raise TradingError("coins have no option chain here")
        if "schwab" not in self.policy.brokers or "schwab" not in self.brokers:
            raise TradingError("option chains need Schwab to be enabled")
        broker = self.brokers["schwab"]()
        try:
            chain = options.schwab_chain(ticker, broker.send, broker.headers)
        except (OSError, URLError, ValueError) as exc:
            raise TradingError(f"the option chain is unavailable ({type(exc).__name__})") from exc
        if chain is None:
            raise TradingError("no option chain was available for that ticker")
        return {"ticker": ticker, **chain}

    def quote(self, ticker: str) -> dict[str, Any]:
        """The current mark and the default limit prices for a buy and a sell (read-only)."""
        ticker = str(ticker).strip().upper()
        if not TICKER.fullmatch(ticker):
            raise TradingError("a ticker is required")
        if not self.policy.enabled:
            raise TradingError("trading is turned off in the policy")
        self.policy.check_ticker(ticker)
        name = "binance" if ticker.endswith("-USD") else "schwab"
        if name not in self.policy.brokers or name not in self.brokers:
            raise TradingError(f"{name} is not enabled for trading")
        broker = self.brokers[name]()
        mark = broker.last_price(ticker)
        places = 2 if mark >= 1 else 6

        def default(offset: float) -> float:
            price = round(mark * (1 + offset / 100), places)
            return broker.round_price(ticker, price) if hasattr(broker, "round_price") else price

        return {
            "ticker": ticker,
            "mark": mark,
            "buy_price": default(self.policy.buy_offset_pct),
            "sell_price": default(self.policy.sell_offset_pct),
            "templates": [
                {
                    "name": name,
                    "side": side,
                    "offset_pct": offset,
                    "price": default(offset),
                    **({"tif": tif} if tif else {}),
                    **({"session": session} if session else {}),
                }
                for name, side, offset, tif, session in (
                    DEFAULT_TEMPLATES if self.policy.templates is None else self.policy.templates
                )
            ],
        }

    def _limits(self, order: Order, last: float) -> float:
        """Check the dollar caps and price band; returns the notional."""
        notional = order.quantity * (order.price if order.price is not None else last)
        if self.policy.per_order_usd <= 0 or notional > self.policy.per_order_usd:
            raise TradingError(
                f"this order is about ${notional:,.2f}, over the ${self.policy.per_order_usd:,.2f} per-order limit"
            )
        spent = self.audit.spent_today()
        if self.policy.daily_usd <= 0 or spent + notional > self.policy.daily_usd:
            raise TradingError(
                f"with ${spent:,.2f} already sent today this would pass the ${self.policy.daily_usd:,.2f} daily limit"
            )
        if order.price is not None:
            band = self.policy.price_band_pct
            if band <= 0 or abs(order.price - last) / last * 100 > band:
                raise TradingError(
                    f"the limit price is more than {band:g}% away from the last price {last:,.4g}"
                )
        return notional

    def preview(self, raw: Any) -> dict[str, Any]:
        if isinstance(raw, dict):  # the policy's defaults apply to whatever the request leaves out
            defaults = {"session": self.policy.default_session, "tif": self.policy.default_tif}
            if (
                raw.get("kind") == "market"
            ):  # a market order is a regular-hours day order unless told
                defaults = {"session": "normal", "tif": "day"}
            raw = {**defaults, **raw}
        order = parse_order(raw)
        broker = self._broker(order)
        last = broker.last_price(order.ticker)
        if hasattr(broker, "check_order"):
            broker.check_order(order)
        notional = self._limits(order, last)
        if order.replaces:
            broker.check_replaceable(order)
        checked = broker.preview(order)
        token = secrets.token_urlsafe(18)
        with self._lock:
            now = self.now()
            self._previews = {k: v for k, v in self._previews.items() if v[1] > now}
            if len(self._previews) >= MAX_PREVIEWS:
                raise TradingError("too many pending previews; wait a moment")
            self._previews[token] = (order, now + PREVIEW_TTL_SECONDS, notional)
        self.audit.write("preview", order=_describe(order), notional=notional, broker=order.broker)
        return {
            "impact": self.impact(order, last),
            # like a cancel, a replacement always needs its typed phrase
            "confirmation": "phrase" if order.replaces else self.policy.confirmation,
            "preview_id": token,
            "expires_in": PREVIEW_TTL_SECONDS,
            "phrase": order.phrase,
            "order": _describe(order),
            "broker": order.broker,
            "last_price": last,
            "notional": notional,
            "warnings": checked["warnings"],
        }

    def confirm(self, token: str, phrase: str) -> dict[str, Any]:
        with self._lock:
            entry = self._previews.pop(str(token), None)  # single use, whatever happens next
        if entry is None or entry[1] <= self.now():
            raise TradingError(
                "that preview has expired or was already used; preview the order again"
            )
        order, _, _ = entry
        if not isinstance(order, Order):
            raise TradingError(
                "that preview is for a withdrawal or a Fidelity order, not this kind of order"
            )
        needs_phrase = self.policy.confirmation == "phrase" or order.replaces
        if needs_phrase and str(phrase).strip() != order.phrase:
            self.audit.write("rejected", reason="phrase", order=_describe(order))
            raise TradingError(f'type exactly "{order.phrase}" to confirm')
        broker = self._broker(order)
        last = broker.last_price(order.ticker)
        if order.replaces:
            broker.check_replaceable(order)  # it may have filled since the preview
        placed, _notional = self._send(order, broker, last)
        return {
            "placed": True,
            "broker": order.broker,
            "broker_order_id": placed.broker_order_id,
            "order": _describe(order),
        }

    def _send(self, order: Order, broker: Any, last: float) -> tuple[Any, float]:
        """Check one order against the limits once more, send it and write its audit trail."""
        notional = self._limits(order, last)
        client_id = "tradility-" + secrets.token_hex(8)
        self.audit.write(
            "sending",
            order=_describe(order),
            notional=notional,
            broker=order.broker,
            client_id=client_id,
        )
        try:
            placed = broker.place(order, client_id)
        except TradingError as exc:
            self.audit.write(
                "failed", order=_describe(order), error=str(exc)[:300], client_id=client_id
            )
            raise
        except (OSError, URLError, ValueError) as exc:
            self.audit.write(
                "unknown",
                order=_describe(order),
                notional=notional,
                client_id=client_id,
                error=type(exc).__name__,
            )
            raise TradingError(
                "the order's outcome is unknown; check your open orders before trying again"
            ) from exc
        self.audit.write(
            "placed",
            order=_describe(order),
            notional=notional,
            broker=order.broker,
            broker_order_id=placed.broker_order_id,
            client_id=client_id,
        )
        return placed, notional

    # -- ladders: one preview and one confirmation for several limit orders ---------------------------

    def _check_sells_are_held(self, orders: list[Order] | tuple[Order, ...]) -> None:
        """A ladder's sell rungs must fit in what the chosen account holds right now.

        An order to sell what you do not own can open a short position in a margin account, so a
        ladder does not rely on the broker to catch it: the sell rungs of each ticker and account are
        added up and compared with the live holding. If the holding cannot be read, sells are refused.
        """
        wanted: dict[tuple[str, str, str], float] = {}
        for order in orders:
            if order.side == "sell":
                key = (order.ticker, order.broker, order.account)
                wanted[key] = wanted.get(key, 0.0) + order.quantity
        for (ticker, broker, account), quantity in wanted.items():
            held = self._held_quantity(ticker, broker, account)
            if held is None:
                raise TradingError(
                    f"cannot confirm how much {ticker} the account holds, so its sell rungs are refused"
                )
            if quantity > held + 1e-9:
                raise TradingError(
                    f"the sell rungs add up to {quantity:g} {ticker} but the account holds {held:g}"
                )

    def _held_quantity(self, ticker: str, broker: str, account: str) -> float | None:
        if self.accounts_loader is None:
            return None
        try:
            accounts = self.accounts_loader().get("accounts", [])
        except Exception:  # noqa: BLE001 - an unreadable holding means "unknown", never "zero"
            return None
        symbol = ticker.removesuffix("-USD")
        for a in accounts:
            if a.get("broker") != broker:
                continue
            if broker == "schwab" and str(a.get("id")) != account:
                continue
            return float(((a.get("holdings") or {}).get(symbol) or {}).get("quantity", 0.0))
        return None

    def preview_batch(self, raw: Any) -> dict[str, Any]:
        """Expand a ladder from the live price, check every rung and the whole, place nothing.

        ``raw`` is ``{ticker, side, account, session, tif, rungs: [{quantity, offset_pct, side?}]}``.
        A rung's side is its own ``side`` or else the ladder's, so one ladder can hold buys below the
        price and sells above it. A rung's limit price is the live price moved by ``offset_pct`` (a buy
        rung at or below it, a sell rung at or above it) and rounded to the broker's tick. Each rung
        obeys the per-order cap and the price band, sell rungs must be covered by what the account
        holds, and together the rungs must fit in what is left of the daily total."""
        if not isinstance(raw, dict):
            raise TradingError("a ladder is an object")
        rungs = raw.get("rungs")
        if not isinstance(rungs, list) or not rungs:
            raise TradingError("a ladder needs at least one rung")
        if len(rungs) > self.policy.max_batch_orders:
            raise TradingError(
                f"a ladder can have at most {self.policy.max_batch_orders} rungs "
                "(the policy's max_batch_orders)"
            )
        base = {
            "session": self.policy.default_session,
            "tif": self.policy.default_tif,
            **{k: raw[k] for k in ("ticker", "side", "account", "session", "tif") if k in raw},
            "kind": "limit",
        }
        first = rungs[0] if isinstance(rungs[0], dict) else {}
        first_side = first.get("side") or base.get("side")
        if first_side not in SIDES:
            raise TradingError("rung 1: a rung needs a side, buy or sell")
        probe = parse_order({**base, "side": first_side, "quantity": 1, "price": 1})
        broker = self._broker(probe)
        last = broker.last_price(probe.ticker)
        places = 2 if last >= 1 else 6
        orders: list[Order] = []
        offsets: list[float] = []
        for i, rung in enumerate(rungs, 1):
            try:
                if not isinstance(rung, dict):
                    raise TradingError("a rung is an object")
                try:
                    offset = float(rung.get("offset_pct"))
                except (TypeError, ValueError) as exc:
                    raise TradingError("offset_pct must be a number") from exc
                if not math.isfinite(offset) or abs(offset) > 50:
                    raise TradingError("offset_pct must be within 50%")
                side = rung.get("side") or base.get("side")
                if side not in SIDES:
                    raise TradingError("a rung needs a side, buy or sell")
                if (side == "buy" and offset > 0) or (side == "sell" and offset < 0):
                    raise TradingError(
                        "a buy rung sits at or below the price and a sell rung at or above it"
                    )
                price = round(last * (1 + offset / 100), places)
                if hasattr(broker, "round_price"):
                    price = broker.round_price(probe.ticker, price)
                quantity = rung.get("quantity")
                if rung.get("dollars") is not None:
                    if quantity is not None:
                        raise TradingError("give a quantity or a dollar amount, not both")
                    quantity = _quantity_for(rung["dollars"], price, probe.ticker, broker)
                order = parse_order({**base, "side": side, "quantity": quantity, "price": price})
                if hasattr(broker, "check_order"):
                    broker.check_order(order)
                self._limits(order, last)
            except TradingError as exc:
                raise TradingError(f"rung {i}: {exc}") from exc
            orders.append(order)
            offsets.append(offset)
        try:
            self._check_sells_are_held(orders)
        except TradingError as exc:
            raise TradingError(str(exc)) from exc
        notionals = [o.quantity * o.price for o in orders]
        total, spent = sum(notionals), self.audit.spent_today()
        daily = self.policy.daily_usd
        if daily <= 0 or spent + total > daily:
            raise TradingError(
                f"the ladder costs about ${total:,.2f}; with ${spent:,.2f} already sent today that "
                f"passes the ${daily:,.2f} daily limit"
            )
        checked = []
        for i, order in enumerate(orders, 1):
            try:
                checked.append(broker.preview(order))
            except TradingError as exc:
                raise TradingError(f"rung {i}: {exc}") from exc
        warnings = []
        prices = [o.price for o in orders]
        if len(set(prices)) < len(prices):
            warnings.append("two rungs round to the same price")
        batch = Batch(probe.ticker, tuple(orders))
        token = secrets.token_urlsafe(18)
        with self._lock:
            now = self.now()
            self._previews = {k: v for k, v in self._previews.items() if v[1] > now}
            if len(self._previews) >= MAX_PREVIEWS:
                raise TradingError("too many pending previews; wait a moment")
            self._previews[token] = (batch, now + PREVIEW_TTL_SECONDS, total)
        self.audit.write(
            "preview_batch",
            orders=[_describe(o) for o in orders],
            notional=total,
            broker=probe.broker,
        )
        return {
            "batch": True,
            "preview_id": token,
            "expires_in": PREVIEW_TTL_SECONDS,
            "confirmation": "phrase",
            "phrase": batch.phrase,
            "broker": probe.broker,
            "ticker": batch.ticker,
            "side": batch.side,
            "counts": batch.counts,
            "last_price": last,
            "count": len(orders),
            "total_notional": total,
            "notional_by_side": {
                side: sum(n for o, n in zip(orders, notionals, strict=True) if o.side == side)
                for side in SIDES
            },
            "orders": [
                {
                    **_describe(order),
                    "offset_pct": offset,
                    "notional": notional,
                    "warnings": result["warnings"],
                }
                for order, offset, notional, result in zip(
                    orders, offsets, notionals, checked, strict=True
                )
            ],
            "limits": {
                "per_order_usd": self.policy.per_order_usd,
                "daily_usd": daily,
                "spent_today": spent,
                "remaining_today": daily - spent - total,
            },
            "warnings": warnings,
        }

    def confirm_batch(self, token: str, phrase: str) -> dict[str, Any]:
        """Place a previewed ladder, rung by rung, stopping at the first one that fails.

        Everything is re-checked against the current price before the first order is sent, so a
        market that has moved away aborts the whole ladder with nothing placed. After that a rung the
        broker refuses (or whose outcome is unknown) stops the ladder: earlier rungs stay open and the
        rest are reported as skipped."""
        with self._lock:
            entry = self._previews.pop(str(token), None)  # single use, whatever happens next
        if entry is None or entry[1] <= self.now():
            raise TradingError(
                "that preview has expired or was already used; preview the ladder again"
            )
        batch = entry[0]
        if not isinstance(batch, Batch):
            raise TradingError("that preview is not a ladder")
        # A ladder sends several real orders at once, so, like a cancel or a withdrawal, it always
        # needs its typed phrase, whatever the policy's confirmation setting is for single orders.
        if str(phrase).strip() != batch.phrase:
            self.audit.write("rejected", reason="phrase", batch=batch.phrase)
            raise TradingError(f'type exactly "{batch.phrase}" to confirm')
        broker = self._broker(batch.orders[0])
        last = broker.last_price(batch.ticker)
        notionals = []
        for i, order in enumerate(batch.orders, 1):
            try:
                notionals.append(self._limits(order, last))
            except TradingError as exc:
                raise TradingError(f"rung {i}: {exc}; nothing was sent") from exc
        spent, total = self.audit.spent_today(), sum(notionals)
        if self.policy.daily_usd <= 0 or spent + total > self.policy.daily_usd:
            raise TradingError(
                f"the ladder (${total:,.2f}) no longer fits in the daily limit; nothing was sent"
            )
        try:
            self._check_sells_are_held(batch.orders)
        except TradingError as exc:
            raise TradingError(f"{exc}; nothing was sent") from exc
        results: list[dict[str, Any]] = []
        failed = False
        for i, order in enumerate(batch.orders, 1):
            entry_out: dict[str, Any] = {"index": i, "order": _describe(order)}
            if failed:
                results.append({**entry_out, "status": "skipped"})
                continue
            try:
                placed, notional = self._send(order, broker, last)
            except TradingError as exc:
                failed = True
                results.append({**entry_out, "status": "failed", "error": str(exc)})
                continue
            results.append(
                {
                    **entry_out,
                    "status": "placed",
                    "broker_order_id": placed.broker_order_id,
                    "notional": notional,
                }
            )
        placed_count = sum(1 for r in results if r["status"] == "placed")
        # batch_done also remembers the placed rungs, so they can later be cancelled together
        ladder_id = secrets.token_hex(4) if placed_count else ""
        self.audit.write(
            "batch_done",
            batch=batch.phrase,
            placed=placed_count,
            count=len(results),
            stopped=failed,
            ladder_id=ladder_id,
            ticker=batch.ticker,
            broker=batch.orders[0].broker,
            account=batch.orders[0].account,
            orders=[
                {**r["order"], "broker_order_id": r["broker_order_id"]}
                for r in results
                if r["status"] == "placed"
            ],
        )
        return {
            "placed": not failed,
            "stopped": failed,
            "placed_count": placed_count,
            "count": len(results),
            "broker": batch.orders[0].broker,
            "ticker": batch.ticker,
            "results": results,
            "ladder_id": ladder_id,
        }

    # -- cancelling a whole ladder ------------------------------------------------------------------

    LADDER_DAYS = 180  # Schwab keeps a good-till-cancelled order no longer than this

    def ladders(self) -> list[dict[str, Any]]:
        """Placed ladders that have not been cancelled here, newest first.

        This is the audit log's memory, not the broker's: a listed rung may since have filled."""
        since = datetime.fromtimestamp(self.now() - self.LADDER_DAYS * 86400, UTC).isoformat()
        found: dict[str, dict[str, Any]] = {}
        for entry in self.audit.entries():
            if (
                entry.get("event") == "batch_done"
                and entry.get("ladder_id")
                and str(entry.get("ts", "")) >= since
            ):
                found[str(entry.get("ladder_id"))] = {
                    key: entry.get(key)
                    for key in ("ladder_id", "ts", "ticker", "broker", "account", "orders")
                }
            elif entry.get("event") == "ladder_cancelled" and not entry.get("failed"):
                found.pop(str(entry.get("ladder_id")), None)
        return list(reversed(found.values()))

    def cancel_ladder(self, ladder_id: str, phrase: str) -> dict[str, Any]:
        """Cancel every rung of a placed ladder with one typed phrase.

        Cancelling only reduces what is at risk, so unlike placing it does not stop at a failure:
        every rung is tried and reported. A rung that already filled or ended is refused by the
        broker and shown as failed; the ladder stays listed until every cancel is accepted."""
        ladder = next((x for x in self.ladders() if x["ladder_id"] == str(ladder_id)), None)
        if ladder is None:
            raise TradingError("that ladder is not known or was already cancelled")
        expected = f"CANCEL LADDER {ladder['ladder_id']}"
        if str(phrase).strip() != expected:
            raise TradingError(f'type exactly "{expected}" to confirm')
        name, account = str(ladder["broker"]), str(ladder.get("account") or "")
        results = []
        for order in ladder["orders"] or []:
            order_id = str(order.get("broker_order_id", ""))
            symbol = BinanceTrader.symbol(str(ladder["ticker"])) if name == "binance" else ""
            try:
                self.cancel(name, order_id, f"CANCEL {order_id}", symbol, account)
                results.append({"order": order, "status": "cancelled"})
            except TradingError as exc:
                results.append({"order": order, "status": "failed", "error": str(exc)})
            except (OSError, URLError, ValueError) as exc:
                self.audit.write(
                    "cancel_unknown",
                    broker=name,
                    broker_order_id=order_id,
                    error=type(exc).__name__,
                )
                results.append(
                    {"order": order, "status": "unknown", "error": "check your open orders"}
                )
        failed = sum(1 for r in results if r["status"] != "cancelled")
        self.audit.write("ladder_cancelled", ladder_id=ladder["ladder_id"], failed=failed)
        return {
            "ladder_id": ladder["ladder_id"],
            "ticker": ladder["ticker"],
            "cancelled": len(results) - failed,
            "failed": failed,
            "results": results,
        }

    # -- Fidelity: no order API exists, so we prepare a ticket you submit at Fidelity yourself --------

    FIDELITY_URL = "https://digital.fidelity.com/ftgw/digital/trade-equity/index/orderEntry"

    def fidelity_ticket(self, raw: Any) -> dict[str, Any]:
        """Check an order against the policy and lay it out in Fidelity's own terms. Nothing is sent
        anywhere: you review and submit it on Fidelity's trade page, then record that you did."""
        if not self.policy.enabled:
            raise TradingError("trading is turned off in the policy")
        if not isinstance(raw, dict):
            raise TradingError("an order is an object")
        raw = {"session": self.policy.default_session, "tif": self.policy.default_tif, **raw}
        if raw.get("kind") == "market":
            raw = {**raw, "session": "normal", "tif": "day"} if "tif" not in raw else raw
        order = parse_order(raw)
        order = dataclasses.replace(order, venue="fidelity")
        if order.account not in self.policy.fidelity_accounts:
            raise TradingError("choose one of the Fidelity accounts the policy lists")
        self.policy.check_ticker(order.ticker)
        if order.ticker.endswith("-USD"):
            raise TradingError("crypto is not traded through a Fidelity ticket here")
        if order.tif not in ("day", "gtc"):
            raise TradingError("Fidelity tickets here are day or good till canceled orders")
        if order.session not in ("normal", "extended"):
            raise TradingError("Fidelity offers regular hours or extended hours")
        if order.session == "extended" and (order.kind != "limit" or order.tif != "day"):
            raise TradingError("Fidelity extended-hours orders are day limit orders")
        if order.kind == "limit" and order.quantity != int(order.quantity):
            raise TradingError(
                "Fidelity limit orders need whole shares; fractional shares are market orders"
            )
        quote_broker = self.brokers.get("schwab")
        if quote_broker is None:
            raise TradingError("a live price needs Schwab to be enabled for quotes")
        last = quote_broker().last_price(order.ticker)
        notional = self._limits(order, last)
        mine = self._fidelity_account(order.account)
        warnings = []
        if order.tif == "gtc":
            warnings.append("Fidelity cancels good-till-canceled orders after 60 days.")
        if mine and mine.get("as_of"):
            warnings.append(
                f"Fidelity holdings here are from the {mine['as_of']} statement, so the position impact may be out of date."
            )
        price_text = f"${order.price:,.2f}" if order.price is not None else None
        fields = [
            ("Account", mine["label"] if mine else f"Fidelity …{order.account}"),
            ("Action", order.side.capitalize()),
            ("Symbol", order.ticker),
            ("Quantity", f"{order.quantity:g}"),
            ("Order type", "Limit" if order.kind == "limit" else "Market"),
            *([("Limit price", price_text)] if price_text else []),
            ("Time in force", "Good till canceled" if order.tif == "gtc" else "Day"),
            ("Extended hours", "Yes" if order.session == "extended" else "No"),
        ]
        self.audit.write("fidelity_ticket", order=_describe(order), notional=notional)
        return {
            "venue": "fidelity",
            "order": _describe(order),
            "fields": [list(f) for f in fields],
            "text": "\n".join(f"{k}: {v}" for k, v in fields),
            "url": self.FIDELITY_URL,
            "last_price": last,
            "notional": notional,
            "warnings": warnings,
            "impact": self.impact(order, last),
        }

    def _fidelity_account(self, account: str) -> dict[str, Any] | None:
        try:
            rows = (self.statements_loader() or {}).get("accounts") or []
        except Exception:  # noqa: BLE001
            return None
        matches = [
            a
            for a in rows
            if a.get("broker") == "fidelity" and account in (a.get("id"), a.get("key"))
        ]
        return max(matches, key=lambda a: a.get("total_value", 0.0), default=None)

    fidelity_driver: Any = (
        None  # a client with stage(order) and submit(); the trader service sets it
    )

    def _fidelity_driver(self, need: str) -> Any:
        mode = self.policy.fidelity_automation
        if mode == "off" or (need == "submit" and mode != "submit"):
            raise TradingError(
                "driving Fidelity's website is turned off in the policy"
                if mode == "off"
                else 'submitting to Fidelity is off ([fidelity] automation = "stage"): submit it on Fidelity yourself'
            )
        if self.fidelity_driver is None:
            raise TradingError("the Fidelity browser is not available")
        return self.fidelity_driver

    def fidelity_stage(self, raw: Any) -> dict[str, Any]:
        """Do everything ``fidelity_ticket`` does, then fill Fidelity's own ticket, press its Preview and
        check that what it shows is this order. Nothing is submitted; the page stays staged for
        ``fidelity_submit`` for a couple of minutes."""
        ticket = self.fidelity_ticket(raw)
        driver = self._fidelity_driver("stage")
        reply = driver.stage(ticket["order"])
        if not reply.get("ok"):
            self.audit.write("fidelity_stage_failed", order=ticket["order"], kind=reply.get("kind"))
            raise TradingError(str(reply.get("error", "Fidelity did not stage the order")))
        token = secrets.token_urlsafe(18)
        order = parse_order(
            {
                **{
                    k: ticket["order"][k]
                    for k in (
                        "ticker",
                        "side",
                        "kind",
                        "quantity",
                        "price",
                        "account",
                        "session",
                        "tif",
                    )
                }
            }
        )
        with self._lock:
            now = self.now()
            self._previews = {k: v for k, v in self._previews.items() if v[1] > now}
            self._previews[token] = (
                FidelityPending(dataclasses.replace(order, venue="fidelity")),
                now + PREVIEW_TTL_SECONDS,
                ticket["notional"],
            )
        self.audit.write(
            "fidelity_staged",
            order=ticket["order"],
            notional=ticket["notional"],
            checks=len(reply["staged"]["checks"]),
        )
        return {
            **ticket,
            "preview_id": token,
            "expires_in": PREVIEW_TTL_SECONDS,
            "phrase": f"{order.side.upper()} {order.ticker} AT FIDELITY",
            "confirmation": self.policy.confirmation,
            "automation": self.policy.fidelity_automation,
            "staged": reply["staged"],
        }

    def fidelity_submit(self, token: str, phrase: str) -> dict[str, Any]:
        """Press Fidelity's final button on the staged page, once, if the policy allows it."""
        with self._lock:
            entry = self._previews.pop(str(token), None)
        if entry is None or entry[1] <= self.now() or not isinstance(entry[0], FidelityPending):
            raise TradingError("that staged order has expired or was already used; stage it again")
        order = entry[0].order
        driver = self._fidelity_driver("submit")  # refuse first if submitting is not allowed at all
        expected = f"{order.side.upper()} {order.ticker} AT FIDELITY"
        if self.policy.confirmation == "phrase" and str(phrase).strip() != expected:
            self.audit.write("rejected", reason="phrase", order=_describe(order))
            raise TradingError(f'type exactly "{expected}" to confirm')
        if not self.policy.enabled or order.account not in self.policy.fidelity_accounts:
            raise TradingError("that Fidelity account is not allowed in the policy")
        self.policy.check_ticker(order.ticker)
        notional = entry[2]
        if self.policy.per_order_usd <= 0 or notional > self.policy.per_order_usd:
            raise TradingError("this order is over the per-order limit now; stage it again")
        spent = self.audit.spent_today()
        if self.policy.daily_usd <= 0 or spent + notional > self.policy.daily_usd:
            raise TradingError("this order would pass the daily limit; stage it again")
        self.audit.write("sending", order=_describe(order), notional=notional, broker="fidelity")
        try:
            reply = driver.submit()
        except (OSError, ValueError) as exc:
            self.audit.write(
                "unknown",
                order=_describe(order),
                notional=notional,
                broker="fidelity",
                error=type(exc).__name__,
            )
            raise TradingError(
                "the order's outcome is unknown; check Fidelity before trying again"
            ) from exc
        if not reply.get("ok"):
            outcome_unknown = "unknown" in str(reply.get("error", ""))
            self.audit.write(
                "unknown" if outcome_unknown else "failed",
                order=_describe(order),
                notional=notional,
                broker="fidelity",
                error=str(reply.get("error", ""))[:200],
            )
            raise TradingError(str(reply.get("error", "Fidelity did not accept the order")))
        result = reply.get("result") or {}
        self.audit.write(
            "placed",
            order=_describe(order),
            notional=notional,
            broker="fidelity",
            broker_order_id=result.get("order_id", ""),
        )
        return {
            "placed": True,
            "broker": "fidelity",
            "broker_order_id": result.get("order_id", ""),
            "order": _describe(order),
        }

    def fidelity_accounts(self) -> list[dict[str, Any]]:
        """The policy's Fidelity accounts that the statements know, for the order form."""
        out = []
        for account in self.policy.fidelity_accounts:
            found = self._fidelity_account(account)
            out.append(
                {
                    "id": account,
                    "label": found["label"] if found else f"Fidelity …{account}",
                    "type": found["type"] if found else "",
                    "as_of": found["as_of"] if found else "",
                    "total_value": found["total_value"] if found else None,
                }
            )
        return out

    # -- withdrawals: a separate switch, address allowlist, caps, preview and typed phrase ----------

    WITHDRAW_EVENTS = frozenset({"withdrawn", "withdraw_unknown"})

    def _withdrawer(self) -> Any:
        if not self.policy.enabled or not self.policy.withdrawals_enabled:
            raise TradingError("withdrawals are turned off in the policy")
        if "binance_withdraw" not in self.brokers:
            raise TradingError("no Binance.US withdrawal credentials are configured")
        return self.brokers["binance_withdraw"]()

    def withdraw_preview(self, raw: Any) -> dict[str, Any]:
        if not isinstance(raw, dict):
            raise TradingError("a withdrawal is an object")
        label = str(raw.get("label", "")).strip()
        entry = next((a for a in self.policy.withdraw_addresses if a[0] == label), None)
        if entry is None:
            raise TradingError("that destination is not on the policy's withdrawal allowlist")
        _, coin, network, address = entry
        try:
            amount = float(raw.get("amount"))
        except (TypeError, ValueError) as exc:
            raise TradingError("amount must be a number") from exc
        if not math.isfinite(amount) or amount <= 0:
            raise TradingError("amount must be positive")
        broker = self._withdrawer()
        notional = amount * broker.usd_price(coin)
        if self.policy.withdraw_per_usd <= 0 or notional > self.policy.withdraw_per_usd:
            raise TradingError(
                f"this withdrawal is about ${notional:,.2f}, over the ${self.policy.withdraw_per_usd:,.2f} per-withdrawal limit"
            )
        spent = self.audit.spent_today(events=self.WITHDRAW_EVENTS)
        if self.policy.withdraw_daily_usd <= 0 or spent + notional > self.policy.withdraw_daily_usd:
            raise TradingError(
                f"with ${spent:,.2f} already withdrawn today this would pass the ${self.policy.withdraw_daily_usd:,.2f} daily limit"
            )
        if broker.balance(coin) < amount:
            raise TradingError(f"not enough {coin} available to withdraw")
        phrase = f"WITHDRAW {amount:g} {coin} TO {label}"
        token = secrets.token_urlsafe(18)
        with self._lock:
            now = self.now()
            self._previews = {k: v for k, v in self._previews.items() if v[1] > now}
            self._previews[token] = (
                (label, coin, network, address, amount, phrase),
                now + PREVIEW_TTL_SECONDS,
                notional,
            )  # type: ignore[assignment]
        self.audit.write(
            "withdraw_preview", label=label, coin=coin, amount=amount, notional=notional
        )
        return {
            "preview_id": token,
            "expires_in": PREVIEW_TTL_SECONDS,
            "phrase": phrase,
            "label": label,
            "coin": coin,
            "network": network,
            "to": "…" + address[-6:],
            "amount": amount,
            "notional": notional,
        }

    def withdraw_confirm(self, token: str, phrase: str) -> dict[str, Any]:
        with self._lock:
            entry = self._previews.pop(str(token), None)
        if (
            entry is None
            or entry[1] <= self.now()
            or not isinstance(entry[0], tuple)
            or len(entry[0]) != 6
        ):
            raise TradingError(
                "that preview has expired or was already used; preview the withdrawal again"
            )
        (label, coin, network, address, amount, expected), _, notional = entry
        if str(phrase).strip() != expected:
            self.audit.write("withdraw_rejected", reason="phrase", label=label)
            raise TradingError(f'type exactly "{expected}" to confirm')
        broker = self._withdrawer()
        # the destination must still be on the allowlist, and the caps are checked again
        if (label, coin, network, address) not in self.policy.withdraw_addresses:
            raise TradingError("that destination is no longer on the withdrawal allowlist")
        notional = amount * broker.usd_price(coin)
        spent = self.audit.spent_today(events=self.WITHDRAW_EVENTS)
        if (
            self.policy.withdraw_per_usd <= 0
            or notional > self.policy.withdraw_per_usd
            or self.policy.withdraw_daily_usd <= 0
            or spent + notional > self.policy.withdraw_daily_usd
        ):
            raise TradingError("this withdrawal is over a policy limit now; preview it again")
        client_id = "tradility-w-" + secrets.token_hex(8)
        self.audit.write(
            "withdraw_sending",
            label=label,
            coin=coin,
            amount=amount,
            notional=notional,
            client_id=client_id,
        )
        try:
            withdrawal_id = broker.withdraw(coin, network, address, amount, client_id)
        except TradingError as exc:
            self.audit.write(
                "withdraw_failed", label=label, error=str(exc)[:300], client_id=client_id
            )
            raise
        except (OSError, URLError, ValueError) as exc:
            self.audit.write(
                "withdraw_unknown",
                label=label,
                coin=coin,
                amount=amount,
                notional=notional,
                client_id=client_id,
                error=type(exc).__name__,
            )
            raise TradingError(
                "the withdrawal's outcome is unknown; check Binance.US before trying again"
            ) from exc
        self.audit.write(
            "withdrawn",
            label=label,
            coin=coin,
            amount=amount,
            notional=notional,
            withdrawal_id=withdrawal_id,
            client_id=client_id,
        )
        return {
            "withdrawn": True,
            "label": label,
            "coin": coin,
            "amount": amount,
            "withdrawal_id": withdrawal_id,
        }

    def cancel(
        self, broker_name: str, order_id: str, phrase: str, symbol: str = "", account: str = ""
    ) -> dict[str, Any]:
        if str(phrase).strip() != f"CANCEL {order_id}":
            raise TradingError(f'type exactly "CANCEL {order_id}" to confirm')
        if (
            not self.policy.enabled
            or broker_name not in self.policy.brokers
            or broker_name not in self.brokers
        ):
            raise TradingError(f"{broker_name} is not enabled for trading")
        if broker_name == "schwab" and account not in self.policy.schwab_accounts:
            raise TradingError("choose one of the Schwab accounts the policy allows")
        broker = self.brokers[broker_name]()
        self.audit.write("cancelling", broker=broker_name, broker_order_id=order_id)
        try:
            if broker_name == "binance":
                broker.cancel(order_id, symbol)
            else:
                broker.cancel(order_id, account)
        except TradingError as exc:
            self.audit.write(
                "cancel_failed", broker=broker_name, broker_order_id=order_id, error=str(exc)[:300]
            )
            raise
        self.audit.write("cancelled", broker=broker_name, broker_order_id=order_id)
        return {"cancelled": True, "broker": broker_name, "broker_order_id": order_id}


def _quantity_for(dollars: Any, price: float, ticker: str, broker: Any) -> float:
    """What a dollar-sized rung buys at its limit price: whole shares, or a coin's lot steps.

    Always rounded down, so a rung never costs more than was asked."""
    amount = _positive(dollars)
    if amount is None:
        raise TradingError("dollars must be a positive number")
    step = broker.rules(ticker)["step"] if hasattr(broker, "rules") else Decimal(1)
    quantity = (Decimal(str(amount)) / Decimal(str(price))) // step * step
    if quantity <= 0:
        raise TradingError(f"${amount:,.2f} does not buy {step:f} of {ticker} at ${price:,.2f}")
    return float(quantity)


def _describe(order: Order) -> dict[str, Any]:
    described: dict[str, Any] = {
        "ticker": order.ticker,
        "side": order.side,
        "kind": order.kind,
        "quantity": order.quantity,
        "price": order.price,
    }
    if order.account:
        described["account"] = order.account
    if order.replaces:
        described["replaces"] = order.replaces
    if order.broker in ("schwab", "fidelity"):
        described["session"], described["tif"] = order.session, order.tif
    return described


def build_brokers(
    policy: Policy, env: dict[str, str] | None = None, send: Send = http_send
) -> dict[str, Callable[[], Any]]:
    """Broker factories that fetch credentials only when an order needs them."""
    env = os.environ if env is None else env

    def schwab() -> SchwabTrader:
        token = resolve_access_token(
            env.get("TRADILITY_SCHWAB_ACCESS_TOKEN", ""),
            env.get("TRADILITY_SCHWAB_TOKEN_COMMAND", ""),
        )
        if token.error:
            raise TradingError(token.error)
        return SchwabTrader(token.token, send)

    def binance() -> BinanceTrader:
        command = env.get("TRADILITY_BINANCE_TRADE_CREDENTIAL_COMMAND", "").strip()
        if not command:
            raise TradingError("no Binance.US trade credentials are configured")
        creds = run_credential_command(command)
        key, secret = (
            str(creds.get("api_key", "")).strip(),
            str(creds.get("api_secret", "")).strip(),
        )
        if not key or not secret:
            raise TradingError("the Binance.US trade credential command returned no key")
        return BinanceTrader(key, secret, send)

    def binance_withdraw() -> BinanceWithdrawer:
        command = env.get("TRADILITY_BINANCE_WITHDRAW_CREDENTIAL_COMMAND", "").strip()
        if not command:
            raise TradingError("no Binance.US withdrawal credentials are configured")
        creds = run_credential_command(command)
        key, secret = (
            str(creds.get("api_key", "")).strip(),
            str(creds.get("api_secret", "")).strip(),
        )
        if not key or not secret:
            raise TradingError("the Binance.US withdrawal credential command returned no key")
        return BinanceWithdrawer(key, secret, send)

    return {"schwab": schwab, "binance": binance, "binance_withdraw": binance_withdraw}


__all__ = [
    "TradingError",
    "Policy",
    "load_policy",
    "Order",
    "parse_order",
    "Audit",
    "Trader",
    "build_brokers",
    "SchwabTrader",
    "BinanceTrader",
]

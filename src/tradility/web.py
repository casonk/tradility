"""Standalone loopback web application for Tradility.

Tradility owns its domain UI and APIs. Portfolio shells such as Clockwork may link or reverse
proxy this application, but they are not required to browse analysis or use the trader service.
"""

from __future__ import annotations

import argparse
import datetime
import hmac
import ipaddress
import json
import os
import re
import secrets
import shlex
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

from flask import Flask, abort, jsonify, render_template, request, session

from tradility import order_templates, web_state
from tradility.actuals import analysis_ticker
from tradility.live import live_indicators
from tradility.live import today_dates as live_today

TICKER = re.compile(r"[A-Z0-9][A-Z0-9.^=-]{0,19}")
TRADER_ACTIONS = ("preview", "confirm", "cancel")
BENCHMARK_HEADER = "X-Tachometer-Safe-Mutation"
BENCHMARK_HEADER_VALUE = "synthetic-v1"
BENCHMARK_NONCE = re.compile(r"[A-Za-z0-9_-]{8,128}")
BENCHMARK_TICKER = "TACHOMETER"


def _state_dir() -> Path:
    root = os.environ.get("XDG_STATE_HOME")
    return (Path(root) if root else Path.home() / ".local" / "state") / "tradility"


def _path(env_name: str, default: str) -> Path:
    return Path(os.environ.get(env_name, default)).expanduser()


def _ticker(value: str) -> str:
    ticker = value.strip().upper()
    if not TICKER.fullmatch(ticker):
        abort(404)
    return ticker


def _artifact_version(path: Path) -> str | None:
    try:
        stat = path.stat()
    except OSError:
        return None
    return f"{stat.st_mtime_ns}:{stat.st_size}"


def _csrf_token() -> str:
    token = session.get("_csrf_token")
    if not isinstance(token, str):
        token = secrets.token_urlsafe(32)
        session["_csrf_token"] = token
    return token


def _benchmark_access() -> bool:
    try:
        loopback = (
            bool(request.remote_addr) and ipaddress.ip_address(request.remote_addr).is_loopback
        )
    except ValueError:
        loopback = False
    return loopback and hmac.compare_digest(
        request.headers.get(BENCHMARK_HEADER, ""), BENCHMARK_HEADER_VALUE
    )


QUOTE_CACHE_SECONDS = 4.0


def _trader_call(
    app: Flask, method: str, path: str, body: dict[str, Any] | None = None
) -> tuple[int, dict[str, Any]]:
    data = json.dumps(body).encode() if body is not None else None
    outbound = urllib.request.Request(
        f"{app.config['TRADER_URL']}{path}",
        data=data,
        method=method,
        headers={"X-Tradility-Trader": "1", "Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(outbound, timeout=45) as response:  # noqa: S310
            return response.status, json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        try:
            return exc.code, json.loads(exc.read().decode("utf-8"))
        except ValueError:
            return exc.code, {"ok": False, "error": f"trader service error ({exc.code})"}
    except (urllib.error.URLError, OSError, ValueError):
        return 503, {"ok": False, "error": "the trader service is not running"}


def _provider_url(value: str) -> str:
    """A configured provider's URL; only a plain-HTTP service on this machine is accepted."""
    url = str(value or "").strip().rstrip("/")
    if not url:
        return ""
    parts = urllib.parse.urlsplit(url)
    if parts.scheme != "http" or parts.hostname not in {"127.0.0.1", "localhost", "::1"}:
        return ""
    return url


def _provider_call(
    url: str, name: str, body: dict[str, Any] | None = None
) -> tuple[int, dict[str, Any]]:
    """Pass one request to an optional loopback provider and return its JSON answer."""
    if not url:
        return 503, {"ok": False, "error": f"No {name} provider is configured"}
    outbound = urllib.request.Request(
        url,
        data=None if body is None else json.dumps(body).encode(),
        method="GET" if body is None else "POST",
        headers={"X-Tradility-Provider": "1", "Content-Type": "application/json"},
    )
    try:
        try:
            with urllib.request.urlopen(outbound, timeout=15) as response:  # noqa: S310
                status, raw = response.status, response.read()
        except urllib.error.HTTPError as exc:
            status, raw = exc.code, exc.read()
        payload = json.loads(raw.decode("utf-8"))
        if not isinstance(payload, dict):
            raise ValueError("not an object")
    except (urllib.error.URLError, OSError, ValueError):
        return 502, {"ok": False, "error": f"The {name} provider did not answer"}
    return status, payload


def _analysis(app: Flask) -> dict[str, Any]:
    path = app.config["ANALYSIS_FILE"]
    try:
        # Older exports may hold bare NaN, which is not JSON and breaks Safari; read it as null.
        data = json.loads(path.read_text(encoding="utf-8"), parse_constant=lambda _name: None)
    except FileNotFoundError as exc:
        raise LookupError("Tradility analysis file not found") from exc
    except (OSError, ValueError) as exc:
        raise RuntimeError(f"Could not read analysis: {type(exc).__name__}") from exc
    if not isinstance(data, dict):
        raise RuntimeError("Could not read analysis: the root must be an object")
    return data


def _freshness(data: dict[str, Any], stale_hours: int) -> dict[str, Any]:
    generated_at = str(data.get("generated_at", "")).strip()
    age_seconds = None
    if generated_at:
        try:
            generated = datetime.datetime.fromisoformat(generated_at.replace("Z", "+00:00"))
            if generated.tzinfo is None:
                generated = generated.replace(tzinfo=datetime.UTC)
            age_seconds = max(
                0,
                int((datetime.datetime.now(datetime.UTC) - generated).total_seconds()),
            )
        except ValueError:
            pass
    return {
        "age_seconds": age_seconds,
        "stale": age_seconds is None or age_seconds > stale_hours * 3600,
        "stale_after_hours": stale_hours,
    }


def _refresh_active(app: Flask) -> bool:
    process = app.config.get("REFRESH_PROCESS")
    return process is not None and process.poll() is None


def _holdings(app: Flask) -> list[Any]:
    rows = web_state.load_json(app.config["HOLDINGS_FILE"]).get("holdings")
    return rows if isinstance(rows, list) else []


def _held_quantities(app: Flask) -> dict[str, float]:
    """Total shares held per ticker, from the holdings export (empty when none is configured)."""
    held: dict[str, float] = {}
    rows = [r for r in _holdings(app) if isinstance(r, dict)]
    plain = {
        str(r.get("ticker", "")).strip().upper() for r in rows if r.get("asset_class") != "Crypto"
    }
    for row in rows:
        try:
            quantity = float(row.get("total_quantity") or 0)
        except (TypeError, ValueError):
            continue
        ticker = analysis_ticker(
            row, plain
        )  # a coin sharing a stock's symbol is T-USD in the analysis
        if ticker and quantity > 0:
            held[ticker] = held.get(ticker, 0.0) + quantity
    return held


def _order_summary(app: Flask, ticker: str) -> dict[str, Any]:
    return web_state.summary(
        ticker,
        web_state.load_orders(app.config["MANUAL_ORDERS_FILE"]),
        _holdings(app),
        web_state.load_json(app.config["ORDERS_EXPORT"]),
    )


def create_app(config: dict[str, Any] | None = None) -> Flask:
    app = Flask(__name__)
    app.config.update(
        SECRET_KEY=os.environ.get("TRADILITY_WEB_SECRET") or secrets.token_hex(32),
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Strict",
        ANALYSIS_FILE=_path("TRADILITY_ANALYSIS_FILE", "exports/tradility-analysis.json"),
        ORDERS_EXPORT=_path("TRADILITY_ORDERS_FILE", "exports/tradility-orders.json"),
        HOLDINGS_FILE=_path("TRADILITY_HOLDINGS_FILE", "holdings-aggregate.json"),
        MANUAL_ORDERS_FILE=_path(
            "TRADILITY_MANUAL_ORDERS_FILE", str(_state_dir() / "manual-orders.json")
        ),
        ORDER_TEMPLATES_FILE=_path(
            "TRADILITY_ORDER_TEMPLATES_FILE", str(_state_dir() / "order-templates.json")
        ),
        TRADER_URL=os.environ.get("TRADILITY_TRADER_URL", "http://127.0.0.1:8768").rstrip("/"),
        REFRESH_COMMAND=os.environ.get("TRADILITY_REFRESH_COMMAND", "").strip(),
        REFRESH_PROCESS=None,
        TARGETS_URL=os.environ.get("TRADILITY_TARGETS_URL", ""),
        FINANCES_URL=os.environ.get("TRADILITY_FINANCES_URL", ""),
        STALE_HOURS=max(1, int(os.environ.get("TRADILITY_STALE_HOURS", "72"))),
    )
    if config:
        app.config.update(config)

    @app.before_request
    def protect_mutations():
        if request.method not in {"POST", "PUT", "PATCH", "DELETE"}:
            return None
        if request.path == "/api/benchmark/manual-order" and _benchmark_access():
            # This loopback-only endpoint writes one bounded synthetic row through the
            # canonical manual-order store. It cannot place or alter a broker order.
            return None
        expected, supplied = session.get("_csrf_token"), request.headers.get("X-CSRF-Token")
        if not isinstance(expected, str) or not isinstance(supplied, str):
            abort(403)
        if not secrets.compare_digest(expected, supplied):
            abort(403)
        return None

    @app.get("/")
    @app.get("/to-tradility")
    def index():
        return render_template("index.html")

    @app.get("/healthz")
    def health():
        return jsonify(
            {
                "ok": True,
                "application": "tradility",
                "analysis_available": app.config["ANALYSIS_FILE"].is_file(),
            }
        )

    @app.get("/api/tradility-analysis")
    def analysis():
        try:
            data = _analysis(app)
        except LookupError as exc:
            return jsonify({"ok": False, "error": str(exc)}), 404
        except RuntimeError as exc:
            return jsonify({"ok": False, "error": str(exc)}), 500
        held = _held_quantities(app)
        for record in data.get("tickers", []):
            if not isinstance(record, dict):
                continue
            quantity = held.get(str(record.get("ticker", "")).strip().upper())
            if quantity:
                record["held_quantity"] = quantity  # sizes the portfolio-weighted performance
            history = record.pop("price_history", [])
            record.pop("live_bars", None)  # server-side input for live indicators only
            profile = record.pop("company_profile", {})
            record["detail_available"] = bool(history)
            if isinstance(profile, dict):
                # the small classification fields the Sectors / Industries tabs group by
                for key in ("sector", "industry", "category"):
                    record[key] = str(profile.get(key) or "")
            record["profile_available"] = bool(
                isinstance(profile, dict) and profile.get("available")
            )
        data.update(
            {
                "ok": True,
                "csrf_token": _csrf_token(),
                "freshness": _freshness(data, app.config["STALE_HOURS"]),
                "refresh": {"active": _refresh_active(app), "unit": None},
                "artifact_version": _artifact_version(app.config["ANALYSIS_FILE"]),
            }
        )
        return jsonify(data)

    quote_cache: dict[str, Any] = {"at": 0.0, "payload": None}
    quote_lock = threading.Lock()

    @app.get("/api/tradility-quotes")
    def live_quotes():
        """Live prices for every analysed ticker, keyed as the page names them.

        One batch per call; results are shared for a few seconds so several open
        tabs (or a fast refresh rate) cannot flood the broker's quote limit.
        """
        with quote_lock:
            fresh = time.monotonic() - quote_cache["at"] < QUOTE_CACHE_SECONDS
            if fresh and quote_cache["payload"] is not None:
                return jsonify(quote_cache["payload"])
            try:
                data = _analysis(app)
            except (LookupError, RuntimeError) as exc:
                return jsonify({"ok": False, "error": str(exc)}), 503
            symbols: dict[str, str] = {}
            records: dict[str, dict[str, Any]] = {}
            for record in data.get("tickers", []):
                if not isinstance(record, dict) or not record.get("ticker"):
                    continue
                name = str(record["ticker"]).upper()
                asset = record.get("asset_class")
                if asset == "Options":
                    continue
                symbols[f"{name}-USD" if asset == "Crypto" else name] = name
                records[name] = record
            code, payload = _trader_call(
                app, "GET", f"/quotes?{urllib.parse.urlencode({'symbols': ','.join(symbols)})}"
            )
            if code != 200 or not payload.get("ok"):
                return jsonify(payload), code
            quotes = {
                symbols[sym]: price
                for sym, price in (payload.get("quotes") or {}).items()
                if sym in symbols
            }
            sessions = payload.get("sessions") or {}
            indicators: dict[str, Any] = {}
            today = live_today()
            for sym, name in symbols.items():
                price = quotes.get(name)
                if price is None:
                    continue
                fields = live_indicators(records[name], price, sessions.get(sym), today)
                if fields:
                    indicators[name] = fields
            result = {
                "ok": True,
                "as_of": payload.get("as_of"),
                "quotes": quotes,
                "indicators": indicators,
            }
            quote_cache.update(at=time.monotonic(), payload=result)
            return jsonify(result)

    @app.get("/api/tradility-analysis/<path:ticker>")
    def ticker_detail(ticker: str):
        normalized = _ticker(ticker)
        try:
            data = _analysis(app)
        except LookupError as exc:
            return jsonify({"ok": False, "error": str(exc)}), 404
        except RuntimeError as exc:
            return jsonify({"ok": False, "error": str(exc)}), 500
        record = next(
            (
                row
                for row in data.get("tickers", [])
                if isinstance(row, dict)
                and str(row.get("ticker", "")).strip().upper() == normalized
            ),
            None,
        )
        if record is None:
            return jsonify({"ok": False, "error": "Ticker not found"}), 404
        record = {k: v for k, v in record.items() if k != "live_bars"}
        return jsonify(
            {
                "ok": True,
                "generated_at": data.get("generated_at"),
                "history_period": data.get("history_period"),
                "ticker": record,
            }
        )

    @app.get("/api/tradility-refresh/status")
    def refresh_status():
        return jsonify(
            {
                "ok": True,
                "artifact_version": _artifact_version(app.config["ANALYSIS_FILE"]),
                "refresh": {"active": _refresh_active(app), "unit": None},
            }
        )

    @app.post("/api/tradility-refresh")
    def refresh():
        if _refresh_active(app):
            return jsonify({"ok": True, "already_active": True}), 202
        command = app.config["REFRESH_COMMAND"]
        if not command:
            return (
                jsonify(
                    {
                        "ok": False,
                        "error": "Set TRADILITY_REFRESH_COMMAND to enable browser refreshes",
                    }
                ),
                503,
            )
        try:
            app.config["REFRESH_PROCESS"] = subprocess.Popen(  # noqa: S603
                shlex.split(command),
                cwd=Path.cwd(),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except (OSError, ValueError) as exc:
            return jsonify({"ok": False, "error": f"Could not start refresh: {exc}"}), 503
        return jsonify({"ok": True}), 202

    @app.get("/api/tradility-targets")
    def targets():
        url = _provider_url(app.config["TARGETS_URL"])
        code, payload = _provider_call(url, "portfolio-target")
        return jsonify(payload), code

    @app.post("/api/tradility-targets/<path:ticker>")
    def targets_write(ticker: str):
        body = request.get_json(silent=True)
        if not isinstance(body, dict):
            return jsonify({"ok": False, "error": "send a JSON object"}), 400
        url = _provider_url(app.config["TARGETS_URL"])
        if url:
            url = f"{url}/{urllib.parse.quote(_ticker(ticker), safe='')}"
        code, payload = _provider_call(url, "portfolio-target", body)
        return jsonify(payload), code

    @app.get("/api/finances/summary")
    def finances():
        url = _provider_url(app.config["FINANCES_URL"])
        code, payload = _provider_call(url, "finances")
        return jsonify(payload), code

    @app.get("/api/tradility-orders/<path:ticker>")
    def orders_get(ticker: str):
        return jsonify(_order_summary(app, _ticker(ticker)))

    @app.post("/api/benchmark/manual-order")
    def benchmark_manual_order():
        """Exercise the real manual-order write path with one isolated synthetic row."""
        if not _benchmark_access():
            return jsonify({"ok": False, "error": "benchmark access is required"}), 403
        payload = request.get_json(silent=True)
        nonce = str(payload.get("nonce") if isinstance(payload, dict) else "")
        if not BENCHMARK_NONCE.fullmatch(nonce):
            return jsonify({"ok": False, "error": "valid nonce required"}), 400
        with web_state.LOCK:
            orders = web_state.load_orders(app.config["MANUAL_ORDERS_FILE"])
            orders.pop(BENCHMARK_TICKER, None)
            web_state.add_order(
                BENCHMARK_TICKER,
                {
                    "side": "buy",
                    "kind": "market",
                    "status": "cancelled",
                    "quantity": 1,
                    "note": f"tachometer:{nonce}",
                },
                orders,
            )
            web_state.save_orders(app.config["MANUAL_ORDERS_FILE"], orders)
        return jsonify({"ok": True, "nonce": nonce}), 202

    @app.get("/api/benchmark/manual-order/<nonce>")
    def benchmark_manual_order_state(nonce: str):
        if not BENCHMARK_NONCE.fullmatch(nonce):
            return jsonify({"ok": False, "error": "valid nonce required"}), 400
        orders = web_state.load_orders(app.config["MANUAL_ORDERS_FILE"])
        expected = f"tachometer:{nonce}"
        if not any(row.get("note") == expected for row in orders.get(BENCHMARK_TICKER, [])):
            return jsonify({"ok": False, "error": "nonce not found"}), 404
        return jsonify({"ok": True, "nonce": nonce})

    @app.post("/api/tradility-orders/<path:ticker>")
    def orders_add(ticker: str):
        normalized = _ticker(ticker)
        try:
            with web_state.LOCK:
                orders = web_state.load_orders(app.config["MANUAL_ORDERS_FILE"])
                web_state.add_order(normalized, request.get_json(silent=True), orders)
                web_state.save_orders(app.config["MANUAL_ORDERS_FILE"], orders)
                payload = _order_summary(app, normalized)
        except ValueError as exc:
            return jsonify({"ok": False, "error": str(exc)}), 400
        return jsonify(payload), 201

    @app.put("/api/tradility-orders/<ticker>/<order_id>")
    def orders_update(ticker: str, order_id: str):
        normalized = _ticker(ticker)
        try:
            with web_state.LOCK:
                orders = web_state.load_orders(app.config["MANUAL_ORDERS_FILE"])
                if not web_state.update_order(
                    normalized, order_id, request.get_json(silent=True), orders
                ):
                    return jsonify({"ok": False, "error": "order not found"}), 404
                web_state.save_orders(app.config["MANUAL_ORDERS_FILE"], orders)
                payload = _order_summary(app, normalized)
        except ValueError as exc:
            return jsonify({"ok": False, "error": str(exc)}), 400
        return jsonify(payload)

    @app.delete("/api/tradility-orders/<ticker>/<order_id>")
    def orders_delete(ticker: str, order_id: str):
        normalized = _ticker(ticker)
        with web_state.LOCK:
            orders = web_state.load_orders(app.config["MANUAL_ORDERS_FILE"])
            if not web_state.delete_order(normalized, order_id, orders):
                return jsonify({"ok": False, "error": "order not found"}), 404
            web_state.save_orders(app.config["MANUAL_ORDERS_FILE"], orders)
            return jsonify(_order_summary(app, normalized))

    @app.get("/api/tradility-trade/status")
    def trader_status():
        code, payload = _trader_call(app, "GET", "/status")
        if code != 200 or not payload.get("ok"):
            return jsonify({"ok": True, "available": False, "enabled": False})
        return jsonify({**payload, "available": True})

    @app.get("/api/tradility-accounts")
    def accounts():
        code, payload = _trader_call(app, "GET", "/accounts")
        return jsonify(payload), code

    @app.get("/api/tradility-transfers")
    def transfers():
        code, payload = _trader_call(app, "GET", "/transfers")
        return jsonify(payload), code

    @app.get("/api/tradility-trade/holdings/<path:ticker>")
    def trader_holdings(ticker: str):
        code, payload = _trader_call(app, "GET", f"/holdings/{_ticker(ticker)}")
        return jsonify(payload), code

    @app.get("/api/tradility-trade/quote/<path:ticker>")
    def trader_quote(ticker: str):
        code, payload = _trader_call(app, "GET", f"/quote/{_ticker(ticker)}")
        return jsonify(payload), code

    @app.get("/api/tradility-trade/session-vwap/<path:ticker>")
    def trader_session_vwap(ticker: str):
        code, payload = _trader_call(app, "GET", f"/session-vwap/{_ticker(ticker)}")
        return jsonify(payload), code

    @app.get("/api/tradility-trade/options/<path:ticker>")
    def trader_options(ticker: str):
        code, payload = _trader_call(app, "GET", f"/options/{_ticker(ticker)}")
        return jsonify(payload), code

    @app.get("/api/tradility-trade/ladders")
    def trader_ladders():
        code, payload = _trader_call(app, "GET", "/ladders")
        return jsonify(payload), code

    @app.post("/api/tradility-trade/withdraw/<step>")
    def trader_withdraw(step: str):
        if step not in {"preview", "confirm"}:
            abort(404)
        body = request.get_json(silent=True)
        if not isinstance(body, dict):
            return jsonify({"ok": False, "error": "send a JSON object"}), 400
        code, payload = _trader_call(app, "POST", f"/withdraw/{step}", body)
        return jsonify(payload), code

    @app.get("/api/tradility-templates")
    def templates_list():
        return jsonify(
            {"ok": True, "templates": order_templates.load(app.config["ORDER_TEMPLATES_FILE"])}
        )

    @app.post("/api/tradility-templates")
    def templates_add():
        path = app.config["ORDER_TEMPLATES_FILE"]
        try:
            with order_templates.LOCK:
                templates = order_templates.load(path)
                template = order_templates.add(templates, request.get_json(silent=True))
                order_templates.save(path, templates)
        except ValueError as exc:
            return jsonify({"ok": False, "error": str(exc)}), 400
        return jsonify({"ok": True, "template": template}), 201

    @app.put("/api/tradility-templates/<template_id>")
    def templates_update(template_id: str):
        path = app.config["ORDER_TEMPLATES_FILE"]
        try:
            with order_templates.LOCK:
                templates = order_templates.load(path)
                template = order_templates.update(
                    templates, template_id, request.get_json(silent=True)
                )
                if template is not None:
                    order_templates.save(path, templates)
        except ValueError as exc:
            return jsonify({"ok": False, "error": str(exc)}), 400
        if template is None:
            return jsonify({"ok": False, "error": "template not found"}), 404
        return jsonify({"ok": True, "template": template})

    @app.delete("/api/tradility-templates/<template_id>")
    def templates_delete(template_id: str):
        path = app.config["ORDER_TEMPLATES_FILE"]
        with order_templates.LOCK:
            templates = order_templates.load(path)
            removed = order_templates.delete(templates, template_id)
            if removed:
                order_templates.save(path, templates)
        if not removed:
            return jsonify({"ok": False, "error": "template not found"}), 404
        return jsonify({"ok": True})

    @app.post("/api/tradility-trade/batch/<step>")
    def trader_batch(step: str):
        """A ladder: one preview of several limit orders, then one confirmation that places them."""
        if step not in {"preview", "confirm", "cancel"}:
            abort(404)
        body = request.get_json(silent=True)
        if not isinstance(body, dict):
            return jsonify({"ok": False, "error": "send a JSON object"}), 400
        code, payload = _trader_call(app, "POST", f"/batch/{step}", body)
        return jsonify(payload), code

    @app.post("/api/tradility-trade/fidelity-<step>")
    def trader_fidelity(step: str):
        path = {
            "ticket": "/fidelity/ticket",
            "stage": "/fidelity/stage",
            "submit": "/fidelity/submit",
        }.get(step)
        if path is None:
            abort(404)
        body = request.get_json(silent=True)
        if not isinstance(body, dict):
            return jsonify({"ok": False, "error": "send a JSON object"}), 400
        code, payload = _trader_call(app, "POST", path, body)
        return jsonify(payload), code

    @app.post("/api/tradility-trade/<action>")
    def trader_action(action: str):
        if action not in TRADER_ACTIONS:
            abort(404)
        body = request.get_json(silent=True)
        if not isinstance(body, dict):
            return jsonify({"ok": False, "error": "send a JSON object"}), 400
        code, payload = _trader_call(app, "POST", f"/{action}", body)
        return jsonify(payload), code

    return app


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run the standalone Tradility web application.")
    parser.add_argument("--host", default="127.0.0.1", help="bind address (default: loopback)")
    parser.add_argument("--port", type=int, default=8769, help="bind port (default: 8769)")
    parser.add_argument("--analysis-file", metavar="PATH")
    args = parser.parse_args(argv)
    config = {"ANALYSIS_FILE": Path(args.analysis_file)} if args.analysis_file else None
    create_app(config).run(host=args.host, port=args.port)
    return 0


if __name__ == "__main__":
    sys.exit(main())

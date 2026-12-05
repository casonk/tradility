"""The standalone Tradility web application owns its UI and domain-facing APIs."""

from __future__ import annotations

import json

import pytest

pytest.importorskip("flask")

from tradility import web  # noqa: E402


@pytest.fixture
def web_client(tmp_path):
    analysis = tmp_path / "analysis.json"
    analysis.write_text(
        json.dumps(
            {
                "generated_at": "2026-11-04T12:00:00+00:00",
                "history_period": "5y",
                "tickers": [
                    {
                        "ticker": "AAPL",
                        "name": "Apple Inc.",
                        "asset_class": "Equity",
                        "fetch_status": "ok",
                        "last_price": 200,
                        "rsi_14": 40,
                        "vwap_20": 195,
                        "long_term_trend": "bullish",
                        "price_history": [{"date": "2026-11-03", "close": 200}],
                        "live_bars": {
                            "date": "2026-11-03",
                            "close": [150 + i * 0.2 for i in range(320)],
                            "high": [151 + i * 0.2 for i in range(60)],
                            "low": [149 + i * 0.2 for i in range(60)],
                            "volume": [1000.0] * 60,
                        },
                        "company_profile": {
                            "available": True,
                            "description": "Technology.",
                            "sector": "Technology",
                            "industry": "Consumer Electronics",
                        },
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    holdings = tmp_path / "holdings.json"
    holdings.write_text(
        json.dumps(
            {
                "holdings": [
                    {
                        "ticker": "AAPL",
                        "total_quantity": 2,
                        "total_cost_basis": 300,
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    orders = tmp_path / "broker-orders.json"
    orders.write_text(
        json.dumps(
            {
                "generated_at": "2026-11-04T12:00:00+00:00",
                "sources": {"schwab": {"ok": True}},
                "orders": {
                    "AAPL": [
                        {
                            "id": "schwab-1",
                            "source": "schwab",
                            "side": "buy",
                            "kind": "limit",
                            "quantity": 1,
                            "price": 190,
                            "status": "open",
                            "date": "2026-11-04",
                        }
                    ]
                },
            }
        ),
        encoding="utf-8",
    )
    app = web.create_app(
        {
            "TESTING": True,
            "SECRET_KEY": "test-only",
            "ANALYSIS_FILE": analysis,
            "HOLDINGS_FILE": holdings,
            "ORDERS_EXPORT": orders,
            "MANUAL_ORDERS_FILE": tmp_path / "manual-orders.json",
            "ORDER_TEMPLATES_FILE": tmp_path / "order-templates.json",
            "TRADER_URL": "http://127.0.0.1:9",
            "REFRESH_COMMAND": "",
            "STALE_HOURS": 72,
        }
    )
    return app.test_client(), tmp_path


def csrf(client) -> str:
    return client.get("/api/tradility-analysis").get_json()["csrf_token"]


def test_standalone_page_assets_health_and_analysis_contract(web_client):
    client, _ = web_client
    page = client.get("/")
    assert page.status_code == 200
    assert b"Standalone web application" in page.data and b"clockwork" not in page.data.lower()
    assert client.get("/static/theme.css").status_code == 200
    assert client.get("/healthz").get_json()["analysis_available"] is True

    listing = client.get("/api/tradility-analysis").get_json()
    assert listing["ok"] and listing["tickers"][0]["detail_available"] is True
    assert "price_history" not in listing["tickers"][0]
    assert listing["tickers"][0]["sector"] == "Technology"
    assert listing["tickers"][0]["industry"] == "Consumer Electronics"
    assert listing["tickers"][0]["held_quantity"] == 2
    assert b'id="tab-sectors"' in page.data and b'id="tab-industries"' in page.data
    detail = client.get("/api/tradility-analysis/aapl").get_json()["ticker"]
    assert detail["price_history"][0]["close"] == 200
    assert detail["company_profile"]["description"] == "Technology."


def test_orders_merge_broker_export_and_owner_local_manual_state(web_client):
    client, tmp_path = web_client
    token = csrf(client)
    got = client.get("/api/tradility-orders/AAPL").get_json()
    assert got["position"]["avg_entry"] == 150
    assert got["orders"][0]["id"] == "schwab-1"

    made = client.post(
        "/api/tradility-orders/AAPL",
        headers={"X-CSRF-Token": token},
        json={"side": "buy", "kind": "limit", "quantity": 2, "price": 180},
    )
    assert made.status_code == 201
    manual = next(order for order in made.get_json()["orders"] if order["source"] == "manual")
    state = tmp_path / "manual-orders.json"
    assert state.stat().st_mode & 0o777 == 0o600

    updated = {key: manual[key] for key in ("side", "kind", "quantity", "price", "date", "note")}
    updated["status"] = "filled"
    assert (
        client.put(
            f"/api/tradility-orders/AAPL/{manual['id']}",
            headers={"X-CSRF-Token": token},
            json=updated,
        ).status_code
        == 200
    )
    assert (
        client.delete(
            f"/api/tradility-orders/AAPL/{manual['id']}",
            headers={"X-CSRF-Token": token},
        ).status_code
        == 200
    )


def test_tachometer_manual_order_mutation_uses_bounded_canonical_state(web_client):
    client, tmp_path = web_client
    headers = {"X-Tachometer-Safe-Mutation": "synthetic-v1"}

    assert (
        client.post("/api/benchmark/manual-order", json={"nonce": "mutation-0001"}).status_code
        == 403
    )
    assert (
        client.post(
            "/api/benchmark/manual-order",
            headers=headers,
            json={"nonce": "mutation-0001"},
            environ_overrides={"REMOTE_ADDR": "10.0.0.2"},
        ).status_code
        == 403
    )
    assert (
        client.post(
            "/api/benchmark/manual-order",
            headers=headers,
            json={"nonce": "short"},
            environ_overrides={"REMOTE_ADDR": "127.0.0.1"},
        ).status_code
        == 400
    )

    for nonce in ("mutation-0001", "mutation-0002"):
        response = client.post(
            "/api/benchmark/manual-order",
            headers=headers,
            json={"nonce": nonce},
            environ_overrides={"REMOTE_ADDR": "127.0.0.1"},
        )
        assert response.status_code == 202
        assert client.get(f"/api/benchmark/manual-order/{nonce}").status_code == 200

    state_path = tmp_path / "manual-orders.json"
    state = json.loads(state_path.read_text())
    assert state_path.stat().st_mode & 0o777 == 0o600
    assert len(state["orders"]["TACHOMETER"]) == 1
    assert state["orders"]["TACHOMETER"][0]["note"] == "tachometer:mutation-0002"
    assert client.get("/api/benchmark/manual-order/mutation-0001").status_code == 404
    assert all(
        order.get("note") != "tachometer:mutation-0002"
        for order in client.get("/api/tradility-orders/AAPL").get_json()["orders"]
    )


def test_mutations_need_csrf_and_optional_integrations_fail_closed(web_client):
    client, _ = web_client
    assert client.post("/api/tradility-refresh").status_code == 403
    token = csrf(client)
    refresh = client.post("/api/tradility-refresh", headers={"X-CSRF-Token": token})
    assert refresh.status_code == 503 and "TRADILITY_REFRESH_COMMAND" in refresh.get_json()["error"]
    assert client.get("/api/tradility-targets").status_code == 503
    assert client.get("/api/finances/summary").status_code == 503
    assert client.get("/api/tradility-trade/status").get_json() == {
        "available": False,
        "enabled": False,
        "ok": True,
    }


def test_bad_analysis_and_tickers_are_reported_without_leaking_paths(tmp_path):
    missing = tmp_path / "missing.json"
    app = web.create_app({"TESTING": True, "SECRET_KEY": "x", "ANALYSIS_FILE": missing})
    client = app.test_client()
    response = client.get("/api/tradility-analysis")
    assert (
        response.status_code == 404
        and response.get_json()["error"] == "Tradility analysis file not found"
    )
    assert client.get("/api/tradility-analysis/not a ticker!").status_code == 404


def test_detail_chart_overlays_the_live_quote_on_stale_closes(web_client):
    client, _ = web_client
    page = client.get("/").get_data(as_text=True)
    # Daily closes lag the market, so the detail view fetches the live mark and draws it as a last,
    # labelled point beside the stored close.
    assert "loadLiveMark" in page and "/api/tradility-trade/quote/" in page
    assert "detail-price-close" in page and "live: true" in page


def test_live_quotes_cover_every_ticker_and_are_shared_between_callers(web_client, monkeypatch):
    client, _ = web_client
    calls = []

    def fake_trader(app, method, path, body=None):
        calls.append(path)
        return 200, {"ok": True, "as_of": "2026-11-05T14:00:00+00:00", "quotes": {"AAPL": 211.5}}

    monkeypatch.setattr("tradility.web._trader_call", fake_trader)
    first = client.get("/api/tradility-quotes").get_json()
    assert first["ok"] and first["quotes"] == {"AAPL": 211.5}
    assert calls and calls[0].startswith("/quotes?symbols=") and "AAPL" in calls[0]
    client.get("/api/tradility-quotes")
    assert len(calls) == 1  # a second poll inside the cache window never reaches the broker

    page = client.get("/").get_data(as_text=True)
    assert 'id="live-select"' in page and "/api/tradility-quotes" in page


def test_live_quotes_carry_indicators_moved_by_the_live_price_and_bars_stay_private(
    web_client, monkeypatch
):
    client, _ = web_client
    monkeypatch.setattr(
        "tradility.web._trader_call",
        lambda *a, **k: (
            200,
            {
                "ok": True,
                "as_of": "2026-11-05T14:00:00+00:00",
                "quotes": {"AAPL": 120.0},
                "sessions": {"AAPL": {"high": 125.0, "low": 118.0, "volume": 50000.0}},
            },
        ),
    )
    live = client.get("/api/tradility-quotes").get_json()["indicators"]["AAPL"]
    assert live["last_price"] == 120.0
    assert live["rsi_14"] < 40  # a drop from the stored trend pulls RSI down
    assert live["long_term_trend"] in {"bearish", "mixed", "bullish"} and "vwap_20" in live

    listing = client.get("/api/tradility-analysis").get_json()["tickers"][0]
    detail = client.get("/api/tradility-analysis/aapl").get_json()["ticker"]
    assert "live_bars" not in listing and "live_bars" not in detail


def test_an_analysis_file_with_bare_nan_is_served_as_strict_json(web_client):
    client, tmp = web_client
    path = tmp / "analysis.json"
    text = path.read_text(encoding="utf-8").replace(
        '"volume": [1000.0', '"volume": [NaN, 1000.0', 1
    )
    path.write_text(text, encoding="utf-8")
    for url in ("/api/tradility-analysis", "/api/tradility-analysis/aapl"):
        body = client.get(url).get_data(as_text=True)
        json.loads(body, parse_constant=lambda name: (_ for _ in ()).throw(ValueError(name)))


def test_detail_cards_the_live_price_moves_have_ids_and_a_partial_repaint(web_client):
    client, _ = web_client
    page = client.get("/").get_data(as_text=True)
    for hook in (
        'id="detail-rating-card"',
        'id="detail-range-card"',
        'id="detail-indicator-rows"',
        "function paintDetailLiveCards",
        "Object.assign(detailRecord, liveIndicators",
    ):
        assert hook in page, hook


def test_the_standalone_page_shows_its_name_once(web_client):
    client, _ = web_client
    page = client.get("/").get_data(as_text=True)
    assert page.count("📈 Tradility") == 1  # one header, not an app bar plus a header
    assert "standalone-nav" not in page
    assert 'class="header-title" href="/"' in page and "Standalone web application" in page
    assert 'id="meta-generated"' in page  # the updated time still has its place


def test_ladder_routes_forward_to_the_trader_and_only_those_steps(web_client, monkeypatch):
    client, _ = web_client
    seen = []

    def fake_trader(app, method, path, body=None):
        seen.append((method, path, body))
        return 200, {"ok": True, "phrase": "BUY 1 AAPL"}

    monkeypatch.setattr("tradility.web._trader_call", fake_trader)
    token = csrf(client)
    headers = {"X-CSRF-Token": token}
    body = {"ticker": "AAPL", "side": "buy", "rungs": [{"quantity": 1, "offset_pct": -1}]}
    ok = client.post("/api/tradility-trade/batch/preview", json=body, headers=headers)
    assert ok.status_code == 200 and seen == [("POST", "/batch/preview", body)]
    confirm = {"preview_id": "x", "phrase": "BUY 1 AAPL"}
    assert (
        client.post("/api/tradility-trade/batch/confirm", json=confirm, headers=headers).status_code
        == 200
    )
    assert seen[-1][1] == "/batch/confirm"
    assert (
        client.post("/api/tradility-trade/batch/place", json=body, headers=headers).status_code
        == 404
    )
    assert (
        client.post("/api/tradility-trade/batch/preview", data="x", headers=headers).status_code
        == 400
    )
    no_token = client.post("/api/tradility-trade/batch/preview", json=body)
    assert (
        no_token.status_code in {400, 403} and len(seen) == 2
    )  # nothing forwarded without the token

"""Web routes that pass research and target requests on to local services."""

# the imported web_client fixture is reused as a parameter name
# ruff: noqa: F811, F401

from __future__ import annotations

import io

import pytest

pytest.importorskip("flask")

from tests.test_web import csrf, web_client  # noqa: E402
from tradility import web  # noqa: E402


def test_research_routes_upper_case_the_ticker(web_client, monkeypatch):
    client, _ = web_client
    asked = []

    def trader(_app, method, path, body=None):
        asked.append((method, path))
        return 200, {"ok": True}

    monkeypatch.setattr(web, "_trader_call", trader)
    for route in ("session-vwap/aapl", "options/aapl", "ladders"):
        assert client.get(f"/api/tradility-trade/{route}").get_json() == {"ok": True}
    assert asked == [("GET", "/session-vwap/AAPL"), ("GET", "/options/AAPL"), ("GET", "/ladders")]


def test_a_target_write_needs_an_object_and_a_configured_provider(web_client):
    client, _ = web_client
    headers = {"X-CSRF-Token": csrf(client)}
    refused = client.post("/api/tradility-targets/AAPL", headers=headers, json=[1])
    assert refused.status_code == 400
    missing = client.post("/api/tradility-targets/AAPL", headers=headers, json={"pct": 1})
    assert missing.status_code == 503


def test_a_provider_reply_that_is_not_an_object_is_an_error(monkeypatch):
    class Reply(io.BytesIO):
        status = 200

    monkeypatch.setattr(web.urllib.request, "urlopen", lambda *_a, **_kw: Reply(b"[1]"))
    code, body = web._provider_call("http://127.0.0.1:9", "finances")
    assert code == 502 and body["ok"] is False

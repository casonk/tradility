"""The Schwab credential's health is visible without exposing or exchanging a token."""

from __future__ import annotations

from tests.test_trader_service import GOOD, svc  # noqa: F401
from tradility.sources import schwab


def test_health_follows_the_last_exchange_without_running_one(monkeypatch):
    runs = []

    def run(command, _timeout):
        runs.append(command)
        if command == "bad":
            return schwab.AccessTokenResolution(error="Schwab token command returned no token")
        return schwab.AccessTokenResolution(token="SECRET", source="command")

    monkeypatch.setattr(schwab, "_run_token_command", run)
    assert schwab.token_health() == {"state": "missing"}
    assert schwab.token_health("SECRET") == {"state": "static"}
    assert schwab.token_health(token_command="good") == {"state": "untried"} and not runs
    schwab.resolve_access_token(token_command="good")
    schwab.resolve_access_token(token_command="bad")
    ok = schwab.token_health(token_command="good")
    failed = schwab.token_health(token_command="bad")
    assert ok["state"] == "ok" and failed["state"] == "failed" and "no token" in failed["error"]
    assert "SECRET" not in f"{ok}{failed}" and runs == ["good", "bad"]
    at, resolution = schwab._token_cache["good"]
    schwab._token_cache["good"] = (at - schwab.TOKEN_TTL_SECONDS - 1, resolution)
    assert schwab.token_health(token_command="good")["state"] == "expired"


def test_the_trader_status_reports_it(svc, monkeypatch):  # noqa: F811
    monkeypatch.delenv("TRADILITY_SCHWAB_ACCESS_TOKEN", raising=False)
    monkeypatch.setenv("TRADILITY_SCHWAB_TOKEN_COMMAND", "helper --secret-path")
    code, status = svc.handle("GET", "/status", GOOD, b"")
    assert code == 200 and status["schwab_auth"] == {"state": "untried"}
    assert "secret-path" not in str(status)

"""Lines earlier changes left untested: timestamp handling, dividend history and the CLI."""

from __future__ import annotations

import json
import sys
from datetime import UTC, datetime, timedelta

import pandas as pd
import pytest

from tradility import cli, dividends
from tradility.profiles import load_company_profiles


def test_a_profile_timestamp_without_a_zone_is_read_as_utc(tmp_path):
    cache = tmp_path / "profiles.json"
    cache.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "profiles": {"AAPL": {"retrieved_at": "2026-11-19T00:00:00", "available": True}},
            }
        )
    )
    result = load_company_profiles(
        ["AAPL"],
        cache_path=cache,
        now=datetime(2026, 11, 20, tzinfo=UTC),
        fetcher=lambda _ticker: pytest.fail("a fresh cached profile must not be fetched"),
    )
    assert result.cache_hits == 1 and result.refreshed == 0


def test_an_analysis_timestamp_without_a_zone_is_aged_as_utc():
    web = pytest.importorskip("tradility.web")
    generated = (datetime.now(UTC) - timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M:%S")
    fresh = web._freshness({"generated_at": generated}, stale_hours=72)
    assert 7100 <= fresh["age_seconds"] <= 7300 and fresh["stale"] is False


class _Yahoo:
    def __init__(self, series):
        self.dividends = series


def test_yahoo_dividends_become_iso_dates_and_skip_empty_amounts(monkeypatch):
    import yfinance

    series = pd.Series(
        [0.25, 0.0, float("nan")],
        index=pd.DatetimeIndex(["2026-02-07", "2026-05-09", "2026-08-08"], tz="America/New_York"),
    )
    monkeypatch.setattr(yfinance, "Ticker", lambda _t: _Yahoo(series))
    assert dividends.fetch_yfinance_dividends("AAPL") == [("2026-02-07", 0.25)]
    monkeypatch.setattr(yfinance, "Ticker", lambda _t: _Yahoo(pd.Series(dtype="float64")))
    assert dividends.fetch_yfinance_dividends("AAPL") == []


def test_a_stale_or_damaged_dividend_entry(tmp_path):
    path = tmp_path / "dividends.json"
    now = datetime(2026, 11, 20, tzinfo=UTC)
    path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "entries": {
                    "OLD": {"fetched_at": "2026-11-01T00:00:00+00:00", "dividends": [["a", 1]]},
                    "BAD": {"dividends": []},
                },
            }
        )
    )

    def fail(_ticker):
        raise OSError("offline")

    found, errors = dividends.load_dividends(
        ["OLD", "BAD"], cache_path=path, fetch_fn=fail, now=now
    )
    assert found == {"OLD": [("a", 1.0)]}  # the stale entry is better than none
    assert list(errors) == ["BAD"]  # an entry without its time is not trusted


def test_an_unwritable_dividend_cache_is_only_a_warning(tmp_path, caplog):
    blocker = tmp_path / "file"
    blocker.write_text("")
    found, errors = dividends.load_dividends(
        ["AAPL"], cache_path=blocker / "cache.json", fetch_fn=lambda _t: [("2026-01-02", 1.0)]
    )
    assert found["AAPL"] and not errors
    assert "could not write the dividend cache" in caplog.text


def _run_cli(monkeypatch, argv, tickers_payload):
    seen = {}

    def analyze(**kwargs):
        seen.update(kwargs)
        return tickers_payload

    monkeypatch.setattr(cli, "analyze_tickers", analyze)
    monkeypatch.setattr(sys, "argv", ["tradility", *argv])
    assert cli.main() == 0
    return seen


PAYLOAD = {
    "ticker_count": 2,
    "fetch_ok": 1,
    "fetch_errors": 1,
    "tickers": [{"ticker": "AAPL"}, {"ticker": "ZZZ", "fetch_status": "error"}],
}


def test_the_cli_puts_its_caches_beside_the_output(monkeypatch, tmp_path, capsys):
    output = tmp_path / "out" / "analysis.json"
    seen = _run_cli(monkeypatch, ["--tickers", "AAPL", "ZZZ", "--output", str(output)], PAYLOAD)
    assert seen["dividend_cache_path"] == output.with_name("tradility-dividend-cache.json")
    assert seen["benchmark_cache_path"] == output.with_name("tradility-benchmark-cache.json")
    assert seen["profile_cache_path"] == output.with_name("tradility-profile-cache.json")
    assert json.loads(output.read_text())["ticker_count"] == 2
    assert "Errors: ZZZ" in capsys.readouterr().out


def test_cli_flags_choose_or_turn_off_the_caches(monkeypatch, tmp_path):
    base = ["--holdings", str(tmp_path / "h.json"), "--output", str(tmp_path / "a.json")]
    seen = _run_cli(monkeypatch, [*base, "--raw-prices", "--skip-profiles"], PAYLOAD)
    assert seen["dividend_cache_path"] is None and seen["benchmark_cache_path"] is None
    assert seen["include_profiles"] is False
    named = [*base, "--dividend-cache", str(tmp_path / "d.json")]
    named += ["--benchmark-cache", str(tmp_path / "b.json")]
    seen = _run_cli(monkeypatch, named, PAYLOAD)
    assert seen["dividend_cache_path"] == (tmp_path / "d.json").resolve()
    assert seen["benchmark_cache_path"] == (tmp_path / "b.json").resolve()

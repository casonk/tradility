"""Alpha Vantage fundamentals: mapping, the call budget, the cache and the analysis."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from urllib.error import URLError

import pytest

from tradility import analyze
from tradility.fetch import OHLCVResult
from tradility.sources import alpha_vantage as av

REPLY = {
    "Symbol": "IBM",
    "PERatio": "20.5",
    "PEGRatio": "None",
    "PriceToBookRatio": "-",
    "ReturnOnEquityTTM": "0.35",
    "ProfitMargin": "0.1",
    "DividendYield": "0",
    "Beta": "0",
    "EPS": "9.1",
    "MarketCapitalization": "200000",
    "GrossProfitTTM": "50",
    "RevenueTTM": "100",
}
NOW = datetime(2026, 11, 20, tzinfo=UTC)


def test_fractions_become_percent_and_placeholders_are_dropped():
    assert av.normalize(REPLY) == {
        "pe": 20.5,
        "roe": 35.0,
        "net_margin": 10.0,
        "dividend_yield": 0.0,
        "market_cap": 200000.0,
        "eps_ttm": 9.1,
        "gross_margin": 50.0,
    }


@pytest.mark.parametrize("reply", [{"Note": "limit"}, {"Information": "limit"}, []])
def test_a_refusal_is_not_an_empty_company(reply):
    with pytest.raises(av.Unavailable):
        av.fetch_overview("IBM", "K", lambda _url: reply)


def test_a_failed_request_never_carries_the_key(caplog):
    def fail(url):
        raise URLError("offline")

    with pytest.raises(av.Unavailable) as raised:
        av.fetch_overview("IBM", "SECRETKEY", fail)
    assert "SECRETKEY" not in str(raised.value)


def test_calls_are_budgeted_spaced_and_cached(tmp_path):
    path, urls, waits = tmp_path / "av.json", [], []

    def get(url):
        urls.append(url)
        return {} if "symbol=ETF" in url else dict(REPLY)

    def load(symbols, when, **kw):
        return av.load_overviews(
            symbols, key="K", cache_path=path, get=get, sleep=waits.append, now=when, **kw
        )

    first = load(["AAA", "ETF", "ZZZ"], NOW, max_calls=2)
    assert list(first) == ["AAA"] and first["AAA"]["source"] == "alpha_vantage"
    assert len(urls) == 2 and waits == [av.SECONDS_BETWEEN_CALLS]
    second = load(["AAA", "ETF", "ZZZ"], NOW + timedelta(days=1))
    assert set(second) == {"AAA", "ZZZ"} and len(urls) == 3  # the empty answer is cached too
    assert "K" not in json.loads(path.read_text())["entries"]
    load(["AAA"], NOW + timedelta(days=30))
    assert len(urls) == 4


def test_the_first_refusal_stops_the_run(tmp_path):
    urls = []

    def get(url):
        urls.append(url)
        return {"Note": "slow down"}

    assert not av.load_overviews(
        ["A", "B"], key="K", cache_path=tmp_path / "c.json", get=get, sleep=lambda _s: None
    )
    assert len(urls) == 1


def test_the_key_comes_from_the_environment_or_a_command():
    assert av.api_key({"TRADILITY_ALPHA_VANTAGE_API_KEY": " k "}) == "k"
    assert (
        av.api_key({"TRADILITY_ALPHA_VANTAGE_KEY_COMMAND": "echo from-command"}) == "from-command"
    )
    assert av.api_key({"TRADILITY_ALPHA_VANTAGE_KEY_COMMAND": "false"}) == ""
    assert av.api_key({}) == ""


def test_the_analysis_fills_only_what_schwab_left_out(monkeypatch, tmp_path):
    monkeypatch.setenv("TRADILITY_ALPHA_VANTAGE_API_KEY", "K")
    monkeypatch.delenv("TRADILITY_SCHWAB_ACCESS_TOKEN", raising=False)
    monkeypatch.delenv("TRADILITY_SCHWAB_TOKEN_COMMAND", raising=False)
    monkeypatch.setattr(
        analyze,
        "fetch_ohlcv",
        lambda tickers, **_kw: {t: OHLCVResult(t, error="offline") for t in tickers},
    )
    asked = []

    def load(symbols, **_kw):
        asked.extend(symbols)
        return {"IBM": {"asset_type": "EQUITY", "figures": {"pe": 20.0}, "source": av.SOURCE}}

    monkeypatch.setattr(av, "load_overviews", load)
    payload = analyze.analyze_tickers(["IBM"], alpha_vantage_cache_path=tmp_path / "c.json")
    record = payload["tickers"][0]
    assert asked == ["IBM"] and record["fundamentals_source"] == "alpha_vantage"
    assert payload["fundamentals"]["alpha_vantage"] == {"requested": 1, "found": 1}

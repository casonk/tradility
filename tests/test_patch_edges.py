"""Edge cases of the indicator, data-source and research routes: bad replies and refusals."""

from __future__ import annotations

import io

import pandas as pd
import pytest

from tests.test_trading import POLICY, Fake
from tradility import analyze, fetch, fundamentals, options
from tradility import trader_service as ts
from tradility import trading as t
from tradility.sources import alpha_vantage as av
from tradility.sources import binance

GOOD = {"Host": "127.0.0.1:8768", "X-Tradility-Trader": "1"}


def bars(count):
    index = pd.date_range("2026-10-01", periods=count, freq="B")
    values = [100.0 + i for i in range(count)]
    return pd.DataFrame(
        {"Open": values, "High": values, "Low": values, "Close": values, "Volume": 10.0},
        index=index,
    )


def test_volume_flow_is_blank_until_the_window_is_filled():
    short = bars(analyze.OBV_WINDOW)
    fields = analyze.indicator_fields(short["Close"], short["High"], short["Low"], short["Volume"])
    assert fields["obv_change_20"] is None and fields["atr_14"] is not None
    longer = bars(analyze.OBV_WINDOW + 1)
    fields = analyze.indicator_fields(
        longer["Close"], longer["High"], longer["Low"], longer["Volume"]
    )
    assert fields["obv_change_20"] == 200.0


def test_a_record_names_where_its_newest_bar_came_from():
    result = fetch.OHLCVResult("AAPL", df=bars(3), source="schwab", last_bar_source="yfinance")
    assert analyze._ticker_record("AAPL", result, {})["last_bar_source"] == "yfinance"
    result.last_bar_source = ""
    assert "last_bar_source" not in analyze._ticker_record("AAPL", result, {})


def test_an_unknown_price_source_is_refused():
    with pytest.raises(ValueError, match="source must be"):
        fetch.fetch_ohlcv(["AAPL"], source="guess")


def test_only_daily_schwab_bars_are_topped_up_from_yahoo(monkeypatch):
    monkeypatch.setattr(
        fetch,
        "fetch_schwab_ohlcv",
        lambda tickers, **_kw: {
            name: fetch.OHLCVResult(name, df=bars(2), source="schwab") for name in tickers
        },
    )
    monkeypatch.setattr(
        fetch, "_fill_latest_bars", lambda _r: pytest.fail("weekly bars must stay as they are")
    )
    found = fetch.fetch_ohlcv(["AAPL"], source="schwab", interval="1wk", schwab_access_token="tok")
    assert found["AAPL"].ok and not found["AAPL"].last_bar_source


@pytest.mark.parametrize("reply", [None, pd.DataFrame(), bars(2)])
def test_an_unusable_recent_bars_reply_adds_nothing(monkeypatch, reply):
    monkeypatch.setattr(fetch.yf, "download", lambda *_a, **_kw: reply)
    assert fetch.fetch_yfinance_recent(["AAPL"]) == {}


def test_repricing_leaves_missing_ratios_and_yield_missing():
    record = {
        "last_price": 100.0,
        **fundamentals.record_fields({"asset_type": "EQUITY", "figures": {"roe": 20.0}}),
    }
    moved = fundamentals.repriced_fields(record, 200.0)
    assert moved["fundamentals"] == {"roe": 20.0}


def test_unreadable_strikes_and_empty_contract_lists_are_left_out():
    contract = [{"symbol": "X", "bid": 1, "ask": 2}]
    found = options.parse_chain(
        {"callExpDateMap": {"2026-12-18:1": {"n/a": contract, "95.0": [], "100.0": contract}}}
    )
    assert [row["strike"] for row in found[0]["strikes"]] == [100.0]


@pytest.mark.parametrize("module", [av, binance])
def test_the_public_get_sends_a_named_client_and_reads_json(monkeypatch, module):
    seen = {}

    def opened(request, timeout):
        seen.update(agent=request.get_header("User-agent"), timeout=timeout)
        return io.BytesIO(b'{"ok": 1}')

    monkeypatch.setattr(module, "urlopen", opened)
    assert module.get_json("https://example.invalid/x", timeout=5) == {"ok": 1}
    assert seen == {"agent": "tradility/0.2", "timeout": 5}


def test_non_finite_overview_figures_are_dropped():
    assert av.normalize({"PERatio": "nan", "PEGRatio": "inf"}) == {}


def test_fresh_entries_are_not_rewritten_and_an_unwritable_cache_only_warns(tmp_path, caplog):
    def get(_url):
        return {"PERatio": "20"}

    blocker = tmp_path / "file"
    blocker.write_text("")
    found = av.load_overviews(["IBM"], key="K", cache_path=blocker / "c.json", get=get)
    assert found["IBM"]["figures"] == {"pe": 20.0}
    assert "could not write the Alpha Vantage cache" in caplog.text

    cache = tmp_path / "c.json"
    av.load_overviews(["IBM"], key="K", cache_path=cache, get=get)
    written = cache.stat().st_mtime_ns
    av.load_overviews(["IBM"], key="K", cache_path=cache, get=lambda _u: pytest.fail("fresh"))
    assert cache.stat().st_mtime_ns == written


def test_candles_with_a_bad_price_are_skipped():
    good = [1_700_000_000_000, "1", "2", "0.5", "1.5", "10"]
    zero = [1_700_086_400_000, "1", "2", "0.5", "0", "10"]
    nan = [1_700_172_800_000, "1", "nan", "0.5", "1.5", "10"]
    assert list(binance.candles_to_frame([good, zero, nan])["Close"]) == [1.5]


def test_a_page_that_does_not_move_forward_ends_the_download(monkeypatch):
    monkeypatch.setattr(binance, "PAGE_LIMIT", 1)
    calls = []

    def get(url):
        calls.append(url)
        return [[0]]

    start = binance.datetime(2026, 1, 1, tzinfo=binance.UTC)
    assert binance.klines("BTCUSD", "1d", start, get) == [[0]]
    assert len(calls) == 1


def test_the_longest_history_is_twenty_years():
    assert binance._lookback("max").days == 365 * 20


def test_a_damaged_or_missing_audit_log_has_no_entries(tmp_path):
    assert t.Audit(tmp_path / "absent.jsonl").entries() == []


def research_trader(tmp_path, policy=POLICY, brokers=None):
    return t.Trader(policy, brokers or {}, t.Audit(tmp_path / "a.jsonl"))


def test_research_refuses_a_bad_ticker_and_a_stock_without_schwab(tmp_path):
    with pytest.raises(t.TradingError, match="ticker is required"):
        research_trader(tmp_path).session_vwap("../x")
    with pytest.raises(t.TradingError, match="session VWAP needs Schwab"):
        research_trader(tmp_path).session_vwap("AAPL")
    with pytest.raises(t.TradingError, match="option chains need Schwab"):
        research_trader(tmp_path).option_chain("AAPL")


def test_a_failing_option_chain_request_is_reported_without_its_detail(tmp_path, monkeypatch):
    def offline(*_args):
        raise OSError("secret detail")

    monkeypatch.setattr(options, "schwab_chain", offline)
    brokers = {"schwab": lambda: t.SchwabTrader("tok", Fake())}
    with pytest.raises(t.TradingError, match=r"option chain is unavailable \(OSError\)"):
        research_trader(tmp_path, brokers=brokers).option_chain("AAPL")


def test_an_order_that_cannot_be_read_is_not_replaced():
    def send(method, url, headers, body):
        if url.endswith("accountNumbers"):
            return Fake()(method, url, headers, body)
        return 404, {}, None

    broker = t.SchwabTrader("tok", send)
    order = t.Order("AAPL", "buy", "limit", 1.0, 100.0, "1234", replaces="555")
    with pytest.raises(t.TradingError, match=r"could not read that order \(HTTP 404\)"):
        broker.check_replaceable(order)


@pytest.mark.parametrize(
    ("path", "method"), [("session-vwap", "session_vwap"), ("options", "option_chain")]
)
def test_the_service_passes_the_research_ticker_on(tmp_path, monkeypatch, path, method):
    monkeypatch.setattr(t.Trader, method, lambda _self, ticker: {"asked": ticker})
    service = ts.Service(lambda: POLICY, t.Audit(tmp_path / "a.jsonl"), send=Fake())
    code, body = service.handle("GET", f"/{path}/AAPL", GOOD, b"")
    assert code == 200 and body == {"ok": True, "asked": "AAPL"}

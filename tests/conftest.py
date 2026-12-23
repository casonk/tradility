import pytest

from tradility.sources import schwab


@pytest.fixture(autouse=True)
def isolated_token_state(tmp_path, monkeypatch):
    """Each test starts with an empty token cache and its own lock file."""
    monkeypatch.setenv("TRADILITY_TOKEN_LOCK", str(tmp_path / "token.lock"))
    schwab._token_cache.clear()
    yield
    schwab._token_cache.clear()


@pytest.fixture(autouse=True)
def _no_binance_network(monkeypatch):
    """Coins try Binance.US first; no test may reach it, so it reports every pair as unavailable."""
    from tradility import fetch
    from tradility.sources.binance import BinanceOHLCVResult

    monkeypatch.setattr(
        fetch,
        "fetch_binance_ohlcv",
        lambda tickers, **_kw: {
            t: BinanceOHLCVResult(t, error="offline in tests") for t in tickers
        },
    )

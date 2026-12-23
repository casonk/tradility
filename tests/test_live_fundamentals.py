"""Valuation ratios follow the live price, with the signals and rating they drive."""

from __future__ import annotations

from tradility.fundamentals import record_fields, repriced_fields
from tradility.live import live_indicators

FIGURES = {
    "pe": 14.0,
    "peg": 0.9,
    "pb": 3.0,
    "market_cap": 1000.0,
    "dividend_yield": 2.0,
    "roe": 20.0,
}


def record(asset_type="EQUITY"):
    return {
        "last_price": 100.0,
        "live_bars": {"date": "2026-11-19", "close": [100.0] * 30},
        **record_fields({"asset_type": asset_type, "figures": dict(FIGURES)}),
    }


def signal(fields, key):
    return next(s["signal"] for s in fields["fundamental_signals"] if s["key"] == key)


def test_price_ratios_scale_and_the_yield_moves_the_other_way():
    stored = record()
    live = repriced_fields(stored, 200.0)
    assert live["fundamentals"] == {
        "pe": 28.0,
        "peg": 1.8,
        "pb": 6.0,
        "market_cap": 2000.0,
        "dividend_yield": 1.0,
        "roe": 20.0,
    }
    assert signal(stored, "pe") == "buy" and signal(live, "pe") == "neutral"
    assert live["fundamental_score"] < stored["fundamental_score"]
    assert stored["fundamentals"]["pe"] == 14.0  # the stored record is not changed


def test_a_fund_gets_figures_only_and_nothing_without_a_base_price():
    live = repriced_fields(record("ETF"), 50.0)
    assert live["fundamentals"]["pe"] == 7.0 and "fundamental_signals" not in live
    assert repriced_fields({"fundamentals": FIGURES}, 50.0) == {}
    assert repriced_fields({"last_price": 1.0}, 50.0) == {}


def test_the_live_view_carries_the_repriced_fundamentals():
    fields = live_indicators(record(), 300.0, today=set())
    assert fields["fundamentals"]["pe"] == 42.0 and signal(fields, "pe") == "sell"

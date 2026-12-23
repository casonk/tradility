"""Ladder rungs sized in dollars, and the page's geometric rung generator."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from tests.test_trading import POLICY, Fake
from tradility import order_templates as ot
from tradility import trading as t

PAGE = Path(__file__).resolve().parents[1] / "src" / "tradility" / "templates" / "index.html"


@pytest.fixture
def trader(tmp_path):
    send = Fake()
    brokers = {
        "schwab": lambda: t.SchwabTrader("tok", send),
        "binance": lambda: t.BinanceTrader("K", "S", send, clock=lambda: 1.0),
    }
    return t.Trader(POLICY, brokers, t.Audit(tmp_path / "a.jsonl"))


def ladder(ticker, *rungs):
    return {"ticker": ticker, "side": "buy", "account": "1234", "rungs": list(rungs)}


def test_dollars_become_whole_shares_rounded_down_at_each_rung_price(trader):
    pv = trader.preview_batch(
        ladder("AAPL", {"dollars": 350, "offset_pct": -1}, {"dollars": 200, "offset_pct": -3})
    )
    assert [(o["quantity"], o["price"]) for o in pv["orders"]] == [(3, 99.0), (2, 97.0)]


def test_dollars_become_coin_lot_steps(trader):
    pv = trader.preview_batch(ladder("BTC-USD", {"dollars": 100, "offset_pct": -2}))
    assert pv["orders"][0]["quantity"] == pytest.approx(0.00204)  # 100 / 49000, in 0.00001 steps


@pytest.mark.parametrize(
    ("rung", "message"),
    [
        ({"dollars": 50}, "does not buy"),
        ({"dollars": -1}, "positive"),
        ({"dollars": 200, "quantity": 1}, "not both"),
    ],
)
def test_bad_dollar_rungs_are_refused(trader, rung, message):
    with pytest.raises(t.TradingError, match=message):
        trader.preview_batch(ladder("AAPL", {**rung, "offset_pct": -1}))


def test_templates_store_dollar_rungs():
    base = {"name": "D", "side": "buy", "rungs": [{"dollars": "100", "offset_pct": -1}]}
    assert ot.clean(base)["rungs"] == [{"dollars": 100.0, "offset_pct": -1.0}]
    for rung, message in (
        ({"dollars": 0}, "dollars must be positive"),
        ({"dollars": 5, "quantity": 1}, "not both"),
    ):
        with pytest.raises(ValueError, match=message):
            ot.clean({**base, "rungs": [{**rung, "offset_pct": -1}]})


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_the_generator_spaces_and_sizes_geometrically():
    page = PAGE.read_text(encoding="utf-8")
    start = page.index("      const spacing = Number($('gen-spacing').value)")
    end = page.index("      const make = (side, i)", start)
    script = f"""
      const values = {{'gen-spacing': '2', 'gen-factor': '2'}};
      const $ = id => ({{value: values[id]}});
      const round = x => Math.round(x * 1e6) / 1e6;
      const tplUnit = () => 'quantity';
      const d = {{}}, first = 1, step = 1, qty = 1, qstep = 0;
      {page[start:end]}
      console.log(JSON.stringify([0, 1, 2, 3].map(i => [offset(i), sized(i)])));
    """
    out = subprocess.run(["node", "-e", script], capture_output=True, text=True, check=True)
    assert json.loads(out.stdout) == [[1, 1], [2, 2], [4, 4], [8, 8]]

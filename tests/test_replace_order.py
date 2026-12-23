"""Replacing an open Schwab order: same preview, a typed phrase, one PUT."""

from __future__ import annotations

import json

import pytest

from tests.test_trading import POLICY, Fake, order
from tradility import trading as t

OPEN = {
    "status": "WORKING",
    "orderStrategyType": "SINGLE",
    "filledQuantity": 0,
    "orderLegCollection": [{"instruction": "BUY", "instrument": {"symbol": "AAPL"}}],
}


class Broker(Fake):
    def __init__(self):
        super().__init__()
        self.old = dict(OPEN)

    def __call__(self, method, url, headers, body):
        if url.endswith("/accounts/HASH/orders/555"):
            self.calls.append((method, url, body))
            if method == "GET":
                return 200, {}, self.old
            if self.fail_place:
                raise self.fail_place
            return 201, {"Location": f"{t.SCHWAB_BASE}/trader/v1/accounts/HASH/orders/888"}, {}
        return super().__call__(method, url, headers, body)


@pytest.fixture
def rig(tmp_path):
    send = Broker()
    brokers = {"schwab": lambda: t.SchwabTrader("tok", send)}
    button = t.Policy(**{**POLICY.__dict__, "confirmation": "button"})
    trader = t.Trader(button, brokers, t.Audit(tmp_path / "a.jsonl"))
    return trader, send


def writes(send):
    return [c for c in send.calls if c[0] in {"PUT", "POST", "DELETE"} and "preview" not in c[1]]


def test_a_replacement_needs_its_phrase_and_is_one_put(rig):
    trader, send = rig
    pv = trader.preview(order(replaces="555", price=99))
    assert pv["phrase"] == "REPLACE 555" and pv["confirmation"] == "phrase"
    assert pv["order"]["replaces"] == "555" and not writes(send)
    with pytest.raises(t.TradingError, match='type exactly "REPLACE 555"'):
        trader.confirm(pv["preview_id"], "")
    pv = trader.preview(order(replaces="555", price=99))
    done = trader.confirm(pv["preview_id"], "REPLACE 555")
    (sent,) = writes(send)
    assert sent[0] == "PUT" and json.loads(sent[2])["price"] == "99.00"
    assert done["broker_order_id"] == "888" and trader.audit.spent_today() == 495


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"status": "FILLED"}, "no longer open"),
        ({"filledQuantity": 2}, "partly filled"),
        ({"orderStrategyType": "TRIGGER"}, "single-leg"),
        ({"orderLegCollection": []}, "single-leg"),
        (
            {"orderLegCollection": [{"instruction": "SELL", "instrument": {"symbol": "AAPL"}}]},
            "same symbol and side",
        ),
    ],
)
def test_only_a_matching_open_unfilled_order_is_replaced(rig, change, message):
    trader, send = rig
    send.old = {**OPEN, **change}
    with pytest.raises(t.TradingError, match=message):
        trader.preview(order(replaces="555"))
    assert not writes(send)


def test_a_fill_after_the_preview_sends_nothing(rig):
    trader, send = rig
    pv = trader.preview(order(replaces="555"))
    send.old = {**OPEN, "status": "FILLED"}
    with pytest.raises(t.TradingError, match="no longer open"):
        trader.confirm(pv["preview_id"], "REPLACE 555")
    assert not writes(send)


def test_an_unknown_outcome_is_not_retried_and_counts(rig):
    trader, send = rig
    pv = trader.preview(order(replaces="555"))
    send.fail_place = OSError("timeout")
    with pytest.raises(t.TradingError, match="outcome is unknown"):
        trader.confirm(pv["preview_id"], "REPLACE 555")
    assert len(writes(send)) == 1 and trader.audit.spent_today() == 500


def test_bad_ids_and_coins_are_refused(rig):
    trader, _ = rig
    with pytest.raises(t.TradingError, match="not a Schwab order id"):
        trader.preview(order(replaces="555/../1"))
    with pytest.raises(t.TradingError, match="only a Schwab order"):
        t.parse_order(order(ticker="BTC-USD", replaces="5"))

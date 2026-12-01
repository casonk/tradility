from datetime import date

from tradility.actuals import compute_actuals, position

END = date(2026, 11, 10)
START = date(2026, 10, 11)  # a 30-day window, so a fill on 10/26 has half of it left


def fill(day, side, quantity, price, source="schwab"):
    return {
        "date": day,
        "side": side,
        "quantity": quantity,
        "price": price,
        "source": source,
        "status": "filled",
    }


def test_a_buy_mid_window_is_weighted_by_the_time_it_was_held():
    # 10 shares now at 110; 5 were bought on 10/26 at 105, so 5 were held at the start (price 100)
    gain, base = position(10, 110, 10.0, [fill("2026-10-26", "buy", 5, 105)], START, END)
    assert gain == 1100 - 500 - 525 == 75
    assert base == 500 + 525 * (15 / 30) == 762.5


def test_a_sale_mid_window_takes_cash_out():
    # 5 left at 110 after selling 5 at 108; 10 were held at the start (price 100)
    gain, base = position(5, 110, 10.0, [fill("2026-10-26", "sell", 5, 108)], START, END)
    assert gain == 550 - 1000 + 540 == 90
    assert base == 1000 - 540 * 0.5 == 730


def test_untraded_position_is_just_its_price_return():
    gain, base = position(10, 110, 10.0, [], START, END)
    assert (gain, base) == (100.0, 1000.0)


def test_fills_outside_the_window_are_ignored():
    old = fill("2026-09-01", "buy", 3, 90)
    assert position(10, 110, 10.0, [old], START, END) == (100.0, 1000.0)


def test_more_bought_than_held_is_unreconcilable():  # e.g. a reverse split
    assert position(10, 110, 10.0, [fill("2026-10-26", "buy", 50, 105)], START, END) is None


def test_opened_inside_the_window_needs_no_start_price():
    gain, base = position(5, 110, None, [fill("2026-10-26", "buy", 5, 100)], START, END)
    assert (gain, base) == (50.0, 250.0)


def test_held_at_the_start_without_a_start_price_cannot_be_valued():
    assert position(10, 110, None, [], START, END) is None


def _analysis():
    return {
        "generated_at": "2026-11-10T12:00:00Z",
        "tickers": [
            {
                "ticker": "AAA",
                "asset_class": "Stocks",
                "last_price": 110.0,
                "returns": {"1m": 10.0, "1y": 20.0},
            },
            {
                "ticker": "BTC",
                "asset_class": "Crypto",
                "last_price": 200.0,
                "returns": {"1m": 0.0, "1y": 0.0},
            },
            {"ticker": "OPT", "asset_class": "Options", "last_price": 1.0, "returns": {"1m": 0.0}},
        ],
    }


def _holdings():
    return [
        {
            "ticker": "AAA",
            "asset_class": "Stocks",
            "total_quantity": 10,
            "accounts": [{"institution": "cs"}],
        },
        {
            "ticker": "BTC",
            "asset_class": "Crypto",
            "total_quantity": 2,
            "accounts": [{"institution": "bin"}],
        },
        {
            "ticker": "OPT",
            "asset_class": "Options",
            "total_quantity": 1,
            "accounts": [{"institution": "cs"}],
        },
    ]


def test_compute_actuals_maps_brokers_skips_options_and_limits_windows_to_the_history():
    orders = {
        "orders": {
            "AAA": [fill("2026-10-26", "buy", 5, 105), fill("2025-11-12", "buy", 1, 50)],
            "BTC-USD": [fill("2025-06-26", "buy", 2, 100, source="binance")],
        }
    }
    out = compute_actuals(_analysis(), _holdings(), orders, windows=["1m", "1y"])
    assert out["tickers"]["AAA"]["1m"] == [
        75.0,
        round(500 + 525 * 15 / 31, 2),
    ]  # one calendar month = 31 days
    # the 1y window starts 2025-11-10, three days before Schwab's history, which is inside the slack
    assert "1y" in out["tickers"]["AAA"]
    assert "OPT" not in out["tickers"]
    assert out["history_starts"] == {"schwab": "2025-11-12", "binance": "2025-06-26"}
    assert out["windows"]["1m"]["positions"] == 2 and out["windows"]["1m"]["of"] == 2
    assert 0 < out["windows"]["1m"]["value_share"] <= 1


def test_a_window_older_than_the_order_history_is_not_computed():
    orders = {"orders": {"AAA": [fill("2026-10-26", "buy", 5, 105)]}}
    out = compute_actuals(_analysis(), _holdings(), orders, windows=["1m", "1y"])
    assert out["windows"]["1y"]["available"] is False
    assert "1y" not in out["tickers"].get("AAA", {})


def _income(rows, generated="2026-11-10T12:00:00Z"):
    return {"generated_at": generated, "sources": {"schwab": {"ok": True}}, "income": rows}


def _name_analysis():
    a = _analysis()
    a["tickers"][0]["company_profile"] = {"canonical_name": "Texas Instruments Incorporated"}
    return a


def test_dividends_received_in_the_window_add_to_the_gain_but_not_the_base():
    orders = {
        "orders": {"AAA": [fill("2026-10-26", "buy", 5, 105), fill("2025-11-12", "buy", 1, 50)]}
    }
    paid = [
        {
            "kind": "dividend",
            "description": "TEXAS INSTRS INC",
            "symbol": "",
            "amount": 4.0,
            "date": "2026-10-20",
        },
        {
            "kind": "dividend",
            "description": "TEXAS INSTRS INC",
            "symbol": "",
            "amount": 9.0,
            "date": "2026-08-01",
        },
        {
            "kind": "interest",
            "description": "SCHWAB GOVERNMENT MONEY INV",
            "symbol": "",
            "amount": 2.5,
            "date": "2026-10-20",
        },
        {
            "kind": "dividend",
            "description": "NO SUCH COMPANY",
            "symbol": "",
            "amount": 1.0,
            "date": "2026-10-20",
        },
    ]
    out = compute_actuals(
        _name_analysis(), _holdings(), orders, windows=["1m"], income=_income(paid)
    )
    gain, base, dividends = out["tickers"]["AAA"]["1m"]
    assert dividends == 4.0  # the August payment is outside the month
    assert gain == 75.0 + 4.0 and base == round(500 + 525 * 15 / 31, 2)
    assert out["income"]["1m"] == {"included": 4.0, "left_out": 1.0, "interest": 2.5}
    assert out["unattributed"] == [{"description": "NO SUCH COMPANY", "count": 1}]


def test_a_dividend_the_canonical_name_misses_uses_the_position_description():
    orders = {
        "orders": {"AAA": [fill("2026-10-26", "buy", 5, 105), fill("2025-11-12", "buy", 1, 50)]}
    }
    analysis = _name_analysis()
    analysis["tickers"][0]["company_profile"] = {"canonical_name": "Example Morningstar Label"}
    holdings = _holdings()
    holdings[0]["description"] = "TEXAS INSTRUMENTS INCORPORATED"
    paid = [
        {
            "kind": "dividend",
            "description": "TEXAS INSTRS INC",
            "symbol": "",
            "amount": 4.0,
            "date": "2026-10-20",
        }
    ]
    out = compute_actuals(analysis, holdings, orders, windows=["1m"], income=_income(paid))
    assert out["tickers"]["AAA"]["1m"][2] == 4.0
    assert out["unattributed"] == []
    # the same payment stays listed until an override names a held ticker
    analysis["tickers"][0]["company_profile"] = {"canonical_name": "Vanguard S&P 500 ETF"}
    holdings[0]["description"] = "VANGUARD S&P 500 ETF"
    holdings.append(
        {
            "ticker": "BBB",
            "asset_class": "Stocks",
            "total_quantity": 1,
            "description": "VANGUARD S&P 500 VALUE INDEX FUND",
            "accounts": [{"institution": "cs"}],
        }
    )
    analysis["tickers"].append(
        {
            "ticker": "BBB",
            "asset_class": "Stocks",
            "last_price": 10.0,
            "returns": {"1m": 0.0},
            "company_profile": {"canonical_name": "Vanguard S&P 500 Value Index Fund ETF Shares"},
        }
    )
    vague = [
        {
            "kind": "dividend",
            "description": "VANGUARD S&P 500 ETF",
            "symbol": "",
            "amount": 3.0,
            "date": "2026-10-20",
        }
    ]
    missed = compute_actuals(analysis, holdings, orders, windows=["1m"], income=_income(vague))
    assert missed["unattributed"] == [{"description": "VANGUARD S&P 500 ETF", "count": 1}]
    pinned = compute_actuals(
        analysis,
        holdings,
        orders,
        windows=["1m"],
        income=_income(vague),
        overrides={"VANGUARD S&P 500 ETF": "AAA"},
    )
    assert pinned["tickers"]["AAA"]["1m"][2] == 3.0 and pinned["unattributed"] == []


def test_without_an_income_export_entries_are_price_only():
    orders = {
        "orders": {"AAA": [fill("2026-10-26", "buy", 5, 105), fill("2025-11-12", "buy", 1, 50)]}
    }
    out = compute_actuals(_analysis(), _holdings(), orders, windows=["1m"])
    assert len(out["tickers"]["AAA"]["1m"]) == 2 and out["income"] == {}
    assert out["unattributed"] == []


def test_a_failed_income_export_is_ignored():
    orders = {
        "orders": {"AAA": [fill("2026-10-26", "buy", 5, 105), fill("2025-11-12", "buy", 1, 50)]}
    }
    bad = {
        "generated_at": "2026-11-10T12:00:00Z",
        "sources": {"schwab": {"ok": False}},
        "income": [],
    }
    out = compute_actuals(_analysis(), _holdings(), orders, windows=["1m"], income=bad)
    assert out["income"] == {}


def test_a_price_rounded_to_zero_does_not_become_a_total_loss():
    analysis = _analysis()
    analysis["tickers"][1]["last_price"] = 0.0  # a coin worth less than the price's four decimals
    out = compute_actuals(analysis, _holdings(), {"orders": {}}, windows=["1m"])
    assert "BTC" not in out["tickers"]


def _priced(quantity, price):
    analysis, holdings = _analysis(), _holdings()
    analysis["tickers"][0]["last_price"] = price
    analysis["tickers"][0]["returns"] = {"1m": None}
    holdings[0]["total_quantity"] = quantity
    return analysis, holdings


def _orders(aaa_fills):
    # an older fill on another ticker, so the window is inside the broker's history
    return {"orders": {"AAA": aaa_fills, "OLD": [fill("2025-01-01", "buy", 1, 1)]}}


def test_a_forward_split_restates_the_buy_so_nothing_was_held_at_the_start():
    # 5 shares bought at 20, then a 2-for-1: 10 shares held at 11, and the cash is still 100.
    analysis, holdings = _priced(10, 11)
    orders = _orders([fill("2026-10-26", "buy", 5, 20)])
    # unrestated, the 5 old shares leave 5 "held at the start", which cannot be valued
    plain = compute_actuals(analysis, holdings, orders, windows=["1m"])
    assert "AAA" not in plain["tickers"] and "AAA" in plain["unreconciled"]
    out = compute_actuals(
        analysis, holdings, orders, windows=["1m"], splits={"AAA": [("2026-10-27", 2.0)]}
    )
    assert out["tickers"]["AAA"]["1m"] == [10.0, round(100 * 15 / 31, 2)]
    assert "AAA" not in out["unreconciled"] and out["splits_restated"] == ["AAA"]


def test_a_reverse_split_fraction_cashed_out_still_reconciles():
    # 25 old shares at 1 become 2.5; the broker pays cash for the half and 2 are held at 10.
    analysis, holdings = _priced(2, 10)
    bought = fill("2026-10-26", "buy", 25, 1)
    bought["account"] = "one"
    out = compute_actuals(
        analysis,
        holdings,
        _orders([bought]),
        windows=["1m"],
        splits={"AAA": [("2026-10-27", 0.1)]},
    )
    # the cashed half share's cost stays in the flows; its proceeds are not in the order history
    assert out["tickers"]["AAA"]["1m"] == [-5.0, round(25 * 15 / 31, 2)]
    assert "AAA" not in out["unreconciled"]


def test_a_gap_wider_than_one_share_per_account_stays_unreconciled():
    # one account and one split, but 15 shares are missing: a transfer, not a cashed fraction
    analysis, holdings = _priced(10, 10)
    bought = fill("2026-10-26", "buy", 50, 1)
    bought["account"] = "one"
    out = compute_actuals(
        analysis,
        holdings,
        _orders([bought]),
        windows=["1m"],
        splits={"AAA": [("2026-10-27", 0.5)]},  # 50 old shares -> 25; only 10 are held
    )
    assert "AAA" not in out["tickers"] and "AAA" in out["unreconciled"]


def test_a_reinvested_buy_changes_the_share_count_without_adding_cash():
    drip = fill("2026-10-26", "buy", 1, 110)
    drip["reinvested"] = True
    # 10 shares now at 110; the drip means 9 were held at the start (price 100). Cash stays 0.
    gain, base = position(10, 110, 10.0, [drip], START, END)
    assert (gain, base) == (200.0, 900.0)


def _lot(day="2026-11-10", quantity=1, price=110, amount=110, account="6427"):
    return {
        "broker": "schwab",
        "account": account,
        "date": day,
        "symbol": "AAA",
        "quantity": quantity,
        "price": price,
        "amount": amount,
    }


def _dividend(amount, day="2026-11-10"):
    return {
        "kind": "dividend",
        "description": "EXAMPLE",
        "symbol": "AAA",
        "amount": amount,
        "date": day,
    }


def test_a_reinvested_dividend_is_the_shares_it_bought_and_not_extra_cash():
    # 10 shares at 110, up 10% over the month, so the start price is 100. No order in the window.
    analysis = _name_analysis()
    paid = _income([_dividend(110)])
    plain = compute_actuals(analysis, _holdings(), _orders([]), windows=["1m"], income=paid)
    assert plain["tickers"]["AAA"]["1m"] == [210.0, 1000.0, 110.0]
    paid["reinvested"] = [_lot()]
    linked = compute_actuals(analysis, _holdings(), _orders([]), windows=["1m"], income=paid)
    # start shares 9, start value 900, end 1100, no external cash; the $110 payout is not added
    assert linked["tickers"]["AAA"]["1m"] == [200.0, 900.0, 0.0]
    assert linked["reinvested"] == 1
    assert linked["income"]["1m"] == {"included": 0.0, "left_out": 0.0, "interest": 0.0}
    assert "AAA" not in linked["unreconciled"]


def test_the_cash_portion_of_a_partial_reinvestment_stays_in_the_gain():
    paid = _income([_dividend(200)])
    paid["reinvested"] = [_lot(amount=110)]
    out = compute_actuals(_name_analysis(), _holdings(), _orders([]), windows=["1m"], income=paid)
    assert out["tickers"]["AAA"]["1m"] == [290.0, 900.0, 90.0]
    assert out["income"]["1m"]["included"] == 90.0
    assert out["income"]["1m"]["left_out"] == 0.0


def test_a_reinvest_lot_already_in_the_order_history_is_not_counted_twice():
    paid = _income([_dividend(110)])
    orders = _orders([fill("2026-11-10", "buy", 1, 110)])
    plain = compute_actuals(_name_analysis(), _holdings(), orders, windows=["1m"], income=paid)
    paid["reinvested"] = [_lot(), _lot()]  # the same lot twice, and it matches the order
    linked = compute_actuals(_name_analysis(), _holdings(), orders, windows=["1m"], income=paid)
    assert linked["tickers"]["AAA"]["1m"] == plain["tickers"]["AAA"]["1m"]
    assert linked["reinvested"] == 0


def test_reinvested_lots_in_two_accounts_both_count():
    paid = _income([_dividend(220)])
    paid["reinvested"] = [_lot(account="1111"), _lot(account="2222")]
    out = compute_actuals(_name_analysis(), _holdings(), _orders([]), windows=["1m"], income=paid)
    # two shares bought with the dividends: 8 held at the start, worth 800, now worth 1100
    assert out["reinvested"] == 2
    assert out["tickers"]["AAA"]["1m"] == [300.0, 800.0, 0.0]


def test_a_reinvested_buy_does_not_repair_a_position_that_bought_more_than_it_holds():
    analysis, holdings = _priced(10, 110)
    analysis["tickers"][0]["returns"] = {"1m": 10.0}
    analysis["tickers"][0]["company_profile"] = {"canonical_name": "Example Co"}
    paid = _income([_dividend(110)])
    paid["reinvested"] = [_lot()]
    out = compute_actuals(
        analysis,
        holdings,
        _orders([fill("2026-10-26", "buy", 50, 105)]),
        windows=["1m"],
        income=paid,
    )
    assert "AAA" not in out["tickers"] and "AAA" in out["unreconciled"]
    assert out["reinvested"] == 1
    # the payout stays listed, because the position itself is not in the actual return
    assert out["income"]["1m"]["left_out"] == 110.0


def test_a_reinvested_buy_from_before_a_split_is_restated_and_the_original_cost_is_used():
    # 1 old share at $20, then a 2-for-1: 2 of the 10 shares held. The $20 payout is the cost.
    analysis, holdings = _priced(10, 11)
    analysis["tickers"][0]["returns"] = {"1m": 10.0}
    analysis["tickers"][0]["company_profile"] = {"canonical_name": "Example Co"}
    paid = _income([_dividend(20, day="2026-10-26")])
    paid["reinvested"] = [_lot(day="2026-10-26", quantity=1, price=20, amount=20)]
    out = compute_actuals(
        analysis,
        holdings,
        _orders([]),
        windows=["1m"],
        income=paid,
        splits={"AAA": [("2026-10-27", 2.0)]},
    )
    # start shares 8 at price 10, end value 110, no external cash, dividend netted to 0
    assert out["tickers"]["AAA"]["1m"] == [30.0, 80.0, 0.0]
    assert out["splits_restated"] == ["AAA"]
    assert "AAA" not in out["unreconciled"]


def test_a_fill_on_the_ex_date_is_already_in_the_new_shares():
    analysis, holdings = _priced(10, 11)
    out = compute_actuals(
        analysis,
        holdings,
        _orders([fill("2026-10-27", "buy", 10, 11)]),
        windows=["1m"],
        splits={"AAA": [("2026-10-27", 10.0)]},
    )
    assert out["splits_restated"] == []
    assert out["tickers"]["AAA"]["1m"][0] == 0.0

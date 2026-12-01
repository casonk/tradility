import json
from datetime import UTC, datetime
from urllib.error import URLError
from urllib.parse import parse_qs, urlsplit

from tradility.income import (
    REINVEST_SPLIT_AT,
    REINVEST_WINDOW_DAYS,
    attribute,
    collect,
    confirmed_reinvested,
    fetch_reinvested,
    kind_of,
    load_overrides,
    main,
    match_ticker,
    name_tokens,
    reinvest_lots,
    schwab_income,
    unattributed_payments,
)
from tradility.sources.schwab import AccessTokenResolution

NAMES = {
    "UPS": "United Parcel Service, Inc.",
    "TXN": "Texas Instruments Incorporated",
    "APD": "Air Products and Chemicals, Inc.",
    "IBM": "International Business Machines Corporation",
    "DIS": "The Walt Disney Company",
    "T": "AT&T Inc.",
    "ABT": "Abbott Laboratories",
    "VOO": "Vanguard S&P 500 ETF",
    "VOOV": "Vanguard S&P 500 Value Index Fund ETF Shares",
    "INTU": "Intuit Inc.",
    "ISRG": "Intuitive Surgical, Inc.",
}


def test_schwab_abbreviations_find_their_company():
    assert match_ticker("UNITED PARCEL SVC INC CLASS CLASS B", NAMES) == "UPS"
    assert match_ticker("TEXAS INSTRS INC", NAMES) == "TXN"
    assert match_ticker("AIR PRODS & CHEMS INC", NAMES) == "APD"
    assert match_ticker("IBM CORP", NAMES) == "IBM"  # an acronym
    assert match_ticker("DISNEY WALT CO", NAMES) == "DIS"  # words in another order
    assert match_ticker("AT&T INC", NAMES) == "T"  # not every name that has an "AT" in it


def test_an_ambiguous_or_unknown_name_is_not_guessed():
    both = {"VOO": NAMES["VOO"], "VOOV": NAMES["VOOV"]}
    assert match_ticker("VANGUARD S&P 500 ETF", both) is None  # VOO and VOOV share the words
    spy = {
        "SPY": "State Street SPDR S&P 500 ETF Trust",
        "SPLG": "SPDR Portfolio S&P 500 ETF",
    }
    assert match_ticker("SPDR S&P 500 ETF TRUST", spy) is None
    assert match_ticker("INTUIT", NAMES) == "INTU"  # a whole word beats a prefix of a longer name
    assert match_ticker("SOME UNKNOWN COMPANY", NAMES) is None


def test_name_tokens_drop_legal_and_share_class_boilerplate():
    assert name_tokens("NIKE INC CLASS CLASS B") == ["NIKE"]
    # F is glued onto SPONSORED; both halves are boilerplate, so only the company remains
    assert name_tokens("ABB LTD FSPONSORED ADR 1 ADR REPS 1 ORD SHS") == ["ABB"]
    assert name_tokens("VANGUARD TOTAL CORPORATEBD ETF") == [
        "VANGUARD",
        "TOTAL",
        "CORPORATE",
        "BOND",
    ]
    assert name_tokens("INDUSTRIAL AVERAGEETF TRUST") == ["INDUSTRIAL", "AVERAGE"]


def test_cash_interest_is_told_apart_from_dividends():
    assert kind_of("SCHWAB GOVERNMENT MONEY INV") == "interest"
    assert kind_of("SCHWAB1 INT 09/29-10/28") == "interest"
    assert kind_of("TEXAS INSTRS INC") == "dividend"


def _raw(description, amount, symbol=None, status="VALID"):
    instrument = (
        {"assetType": "EQUITY", "symbol": symbol}
        if symbol
        else {"assetType": "CURRENCY", "symbol": "CURRENCY_USD"}
    )
    return {
        "description": description,
        "netAmount": amount,
        "status": status,
        "tradeDate": "2026-11-06T05:00:00+0000",
        "transferItems": [{"instrument": instrument, "amount": amount}],
        "qualifiedDividend": True,
    }


def test_a_schwab_payment_becomes_a_flat_row_and_invalid_ones_are_dropped():
    row = schwab_income(_raw("TEXAS INSTRS INC", 1.5), "6427")
    assert row["date"] == "2026-11-06" and row["amount"] == 1.5 and row["kind"] == "dividend"
    assert row["symbol"] == "" and row["account"] == "6427"
    assert schwab_income(_raw("X", 1.0, symbol="ABC"), "6427")["symbol"] == "ABC"
    assert schwab_income(_raw("X", 1.0, status="CANCELED"), "6427") is None
    assert schwab_income({"description": "X", "netAmount": "n/a"}, "1") is None


def _div(description, amount=1.0):
    return {"kind": "dividend", "description": description, "symbol": "", "amount": amount}


def test_a_joined_name_and_a_us_abbreviation_match_the_holding():
    assert name_tokens("Schwab U.S. Dividend Equity ETF") == ["SCHWAB", "US", "DIVIDEND"]
    assert (
        match_ticker(
            "SIRIUSXM HLDGS INC EQUITCLASS EQUITY",
            {"SIRI": "Sirius XM Holdings Inc."},
        )
        == "SIRI"
    )
    assert (
        match_ticker(
            "SCHWAB US DIVIDEND EQUITY ETF",
            {"SCHD": "Schwab U.S. Dividend Equity ETF", "SCHX": "Schwab U.S. Large-Cap ETF"},
        )
        == "SCHD"
    )
    debt = {
        "MSD": "Morgan Stanley Emerging Markets Debt Fund, Inc.",
        "EDD": "Morgan Stanley Emerging Markets Domestic Debt Fund, Inc.",
    }
    # "debt" fits the domestic fund too, so the short margin stays unattributed
    assert match_ticker("MS EMERGING MARKETS DEBT", debt) is None
    assert match_ticker("MS EMERGING MARKETS DOME", debt) == "EDD"


def test_a_position_description_can_confirm_a_close_canonical_name():
    names = {
        "BLV": "Vanguard Long-Term Bond Index Fund ETF Shares",
        "VCLT": "Vanguard Long-Term Corporate Bond Index Fund ETF Shares",
    }
    prints = {
        "BLV": "VANGUARD BD INDEX FDS LONG TERM BOND",
        "VCLT": "VANGUARD SCOTTSDALE FUNDS LONG-TERM CORP BOND IDX FUND",
    }
    payment = "VANGUARD LONG-TERM BOND INDEX FUND ETF SHARES"
    assert match_ticker(payment, names) is None
    assert attribute([_div(payment)], names, descriptions=prints)[0]["ticker"] == "BLV"
    swapped = {"BLV": prints["VCLT"], "VCLT": prints["BLV"]}
    assert attribute([_div(payment)], names, descriptions=swapped)[0]["ticker"] is None


def test_a_glued_schwab_word_matches_the_fund_and_not_a_shorter_name():
    names = {
        "DIA": "State Street SPDR Dow Jones Industrial Average ETF Trust",
        "DOW": "Dow Inc.",
        "VTC": "Vanguard Total Corporate Bond ETF ETF Shares",
        "VGLT": "Vanguard Long-Term Treasury Index Fund ETF Shares",
    }
    assert match_ticker("STATE STREET SPDR DOW JONES INDUSTRIAL AVERAGEETF TRUST", names) == "DIA"
    assert match_ticker("DOW INC", names) == "DOW"
    assert match_ticker("VANGUARD TOTAL CORPORATEBD ETF", names) == "VTC"
    assert match_ticker("VANGUARD LONG-TERM TREASINDEX FD ETF SHS", names) == "VGLT"


def test_the_position_description_is_a_fallback_and_an_override_breaks_a_tie():
    both = {"VOO": NAMES["VOO"], "VOOV": NAMES["VOOV"]}
    prints = {
        "VOO": "VANGUARD INDEX FUNDS S&P 500 ETF USD",
        "VOOV": "VANGUARD S&P 500 VALUE INDEX FUND",
    }
    # the shared words stay unmatched, even if only one of the two descriptions is on file
    assert attribute([_div("VANGUARD S&P 500 ETF")], both, descriptions=prints)[0]["ticker"] is None
    one_print = attribute(
        [_div("VANGUARD S&P 500 ETF")], both, descriptions={"VOOV": prints["VOOV"]}
    )
    assert one_print[0]["ticker"] is None
    # the position print itself is specific enough
    payment = "VANGUARD INDEX FUNDS S&P 500 ETF USD"
    assert attribute([_div(payment)], both, descriptions=prints)[0]["ticker"] == "VOO"
    # an exact override names the ticker, and one for a ticker that is not held does not
    pinned = attribute(
        [_div("VANGUARD S&P 500 ETF")], both, overrides={"VANGUARD S&P 500 ETF": "VOO"}
    )
    assert pinned[0]["ticker"] == "VOO"
    absent = attribute(
        [_div("VANGUARD S&P 500 ETF")],
        {"OTHER": "Completely Different Inc."},
        overrides={"VANGUARD S&P 500 ETF": "VOO"},
    )
    assert absent[0]["ticker"] is None
    spy = {
        "SPY": "State Street SPDR S&P 500 ETF Trust",
        "SPLG": "SPDR Portfolio S&P 500 ETF",
    }
    chosen = attribute(
        [_div("SPDR S&P 500 ETF TRUST")], spy, overrides={"SPDR S&P 500 ETF TRUST": "SPY"}
    )
    assert chosen[0]["ticker"] == "SPY"


def test_a_unique_canonical_name_is_not_replaced_by_the_position_description():
    names = {"DOW": "Dow Inc.", "DIA": "State Street SPDR Dow Jones Industrial Average ETF Trust"}
    prints = {
        "DOW": "DOW INC",
        "DIA": "STATE STREET SPDR DOW JONES INDUSTRIAL AVERAGE ETF UNITS",
    }
    rows = attribute([_div("DOW INC")], names, descriptions=prints)
    assert rows[0]["ticker"] == "DOW"


def test_unattributed_payments_are_counted_by_description():
    rows = attribute(
        [_div("NO SUCH COMPANY"), _div("NO SUCH COMPANY"), _div("TEXAS INSTRS INC")], NAMES
    )
    assert unattributed_payments(rows) == [{"description": "NO SUCH COMPANY", "count": 2}]


def test_overrides_load_from_a_local_file_and_a_missing_file_is_empty(tmp_path):
    path = tmp_path / "dividend-names.json"
    assert load_overrides(path) == {}
    path.write_text(
        '{"version": 1, "names": {"Vanguard S&P 500 ETF": "voo", "bad": "not a ticker!"}}',
        encoding="utf-8",
    )
    assert load_overrides(path) == {"VANGUARD S&P 500 ETF": "VOO"}
    path.write_text("[]", encoding="utf-8")
    assert load_overrides(path) == {}


def test_attribute_uses_a_symbol_when_given_and_leaves_interest_alone():
    rows = [
        {"kind": "dividend", "description": "TEXAS INSTRS INC", "symbol": "", "amount": 2.0},
        {"kind": "dividend", "description": "ANYTHING", "symbol": "ABT", "amount": 1.0},
        {
            "kind": "interest",
            "description": "SCHWAB GOVERNMENT MONEY INV",
            "symbol": "",
            "amount": 3.0,
        },
    ]
    out = attribute(rows, NAMES)
    assert [r["ticker"] for r in out] == ["TXN", "ABT", None]


def test_collect_reports_a_missing_credential_without_rows():
    out = collect(env={}, now=datetime(2026, 11, 9, tzinfo=UTC))
    assert out["sources"]["schwab"]["ok"] is False and out["income"] == []
    assert out["reinvested"] == []


def _reinvest_raw(description="Dividend Reinvest", status="VALID", price=10, cost=-15, amount=1.5):
    return {
        "description": description,
        "status": status,
        "tradeDate": "2026-11-06T05:00:00+0000",
        "transferItems": [
            {
                "instrument": {"assetType": "EQUITY", "symbol": "aaa"},
                "amount": amount,
                "price": price,
                "cost": cost,
            },
            {"instrument": {"assetType": "CURRENCY", "symbol": "CURRENCY_USD"}, "amount": 15},
            {
                "instrument": {"assetType": "EQUITY", "symbol": "FEE"},
                "amount": 1,
                "feeType": "COMMISSION",
            },
        ],
    }


def test_a_dividend_reinvestment_becomes_a_share_lot_and_other_trades_do_not():
    lot = reinvest_lots(_reinvest_raw(), "6427")
    assert lot == [
        {
            "broker": "schwab",
            "account": "6427",
            "date": "2026-11-06",
            "symbol": "AAA",
            "quantity": 1.5,
            "price": 10.0,
            "amount": 15.0,
            "description": "DIVIDEND REINVEST",
        }
    ]
    assert reinvest_lots(_reinvest_raw("  dividend   reinvest  "), "6427") == lot
    assert reinvest_lots(_reinvest_raw("Buy"), "6427") == []
    assert reinvest_lots(_reinvest_raw(status="CANCELED"), "6427") == []
    derived = reinvest_lots(_reinvest_raw(price=None, cost=-20, amount=2), "1")
    assert derived[0]["price"] == 10 and derived[0]["amount"] == 20
    assert confirmed_reinvested(lot, []) == lot  # the old label needs no separate payment


def test_a_company_named_reinvestment_is_kept_only_when_the_dividend_matches():
    raw = {
        "description": "Starbucks Corp",
        "status": "VALID",
        "tradeDate": "2026-11-06T05:00:00+0000",
        "transferItems": [
            {
                "instrument": {"assetType": "EQUITY", "symbol": "SBUX"},
                "amount": 0.5,
                "price": 100,
                "cost": -50,
                "positionEffect": "OPENING",
            }
        ],
    }
    lot = reinvest_lots(raw, "6427")
    assert lot and lot[0]["symbol"] == "SBUX" and lot[0]["description"] == "STARBUCKS CORP"
    assert reinvest_lots({**raw, "orderId": "99"}, "6427") == []
    assert reinvest_lots({**raw, "description": ""}, "6427") == []
    closing = {
        **raw,
        "transferItems": [{**raw["transferItems"][0], "positionEffect": "CLOSING"}],
    }
    assert reinvest_lots(closing, "6427") == []
    sweep = {
        "description": "Schwab Government Money Inv",
        "status": "VALID",
        "tradeDate": "2026-11-06",
        "transferItems": [
            {
                "instrument": {"assetType": "MUTUAL_FUND", "symbol": "SNVXX"},
                "amount": 10,
                "price": 1,
                "cost": -10,
                "positionEffect": "OPENING",
            }
        ],
    }
    assert reinvest_lots(sweep, "6427") == []
    payment = {
        "kind": "dividend",
        "description": "STARBUCKS CORP",
        "symbol": "",
        "amount": 50,
        "date": "2026-11-06",
        "account": "6427",
    }
    assert confirmed_reinvested(lot, [payment]) == lot
    assert confirmed_reinvested(lot, []) == []
    assert confirmed_reinvested(lot, [{**payment, "date": "2026-11-03"}]) == lot
    assert confirmed_reinvested(lot, [{**payment, "date": "2026-10-01"}]) == []
    assert confirmed_reinvested(lot, [{**payment, "description": "DANA INC"}]) == []
    assert confirmed_reinvested(lot, [{**payment, "account": "0000"}]) == []


def test_fetch_reinvested_reads_short_windows_and_splits_a_full_page():
    now = datetime(2026, 11, 10, tzinfo=UTC)
    spans: list[int] = []

    def get(url, headers):
        assert headers["Authorization"].startswith("Bearer ")
        if url.endswith("/accountNumbers"):
            return [{"hashValue": "hash", "accountNumber": "99996427"}]
        query = parse_qs(urlsplit(url).query)
        assert query["types"] == ["TRADE"]
        start = datetime.fromisoformat(query["startDate"][0][:10]).date()
        stop = datetime.fromisoformat(query["endDate"][0][:10]).date()
        spans.append((stop - start).days)
        if (stop - start).days > 40:
            return [{}] * REINVEST_SPLIT_AT
        return [
            _reinvest_raw(),
            {
                "description": "Buy",
                "orderId": "99",
                "status": "VALID",
                "tradeDate": stop.isoformat(),
                "transferItems": [
                    {
                        "instrument": {"assetType": "EQUITY", "symbol": "NOPE"},
                        "amount": 1,
                        "price": 10,
                        "cost": -10,
                    }
                ],
            },
        ]

    lots = fetch_reinvested("not-a-real-token", get, now)
    assert lots and {lot["symbol"] for lot in lots} == {"AAA"}
    assert {lot["account"] for lot in lots} == {"6427"}
    assert max(spans) < REINVEST_WINDOW_DAYS
    assert min(spans) <= 40  # a full page was split down until the window was short enough


def test_collect_keeps_dividends_when_the_reinvest_fetch_fails(monkeypatch):
    monkeypatch.setattr(
        "tradility.income.resolve_access_token",
        lambda *args, **kwargs: AccessTokenResolution(token="present", source="environment"),
    )
    monkeypatch.setattr("tradility.income.fetch_schwab", lambda *args, **kwargs: [{"amount": 1}])

    def boom(*args, **kwargs):
        raise URLError("nope")

    monkeypatch.setattr("tradility.income.fetch_reinvested", boom)
    out = collect(
        env={"TRADILITY_SCHWAB_ACCESS_TOKEN": "present"}, now=datetime(2026, 11, 10, tzinfo=UTC)
    )
    assert out["sources"]["schwab"]["ok"] is True
    assert out["sources"]["schwab"]["reinvest_error"] == "request failed: URLError"
    assert "nope" not in out["sources"]["schwab"]["reinvest_error"]
    assert out["income"] == [{"amount": 1}] and out["reinvested"] == []


def test_a_failed_reinvest_fetch_keeps_the_lots_already_saved(tmp_path, monkeypatch):
    path = tmp_path / "income.json"
    path.write_text(json.dumps({"reinvested": [{"symbol": "AAA"}]}), encoding="utf-8")
    monkeypatch.setattr(
        "tradility.income.collect",
        lambda: {
            "version": 1,
            "generated_at": "2026-11-10T00:00:00Z",
            "sources": {
                "schwab": {"ok": True, "rows": 1, "reinvest_error": "request failed: URLError"}
            },
            "income": [{"amount": 1}],
            "reinvested": [],
        },
    )
    assert main(["--output", str(path)]) == 0
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert saved["reinvested"] == [{"symbol": "AAA"}]
    assert saved["income"] == [{"amount": 1}]

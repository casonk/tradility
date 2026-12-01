"""Split history restates a pre-split fill into today's shares, and is cached like dividends."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

from tradility.splits import load_splits, restate_fills, split_events, split_factor


def test_only_splits_after_the_fill_apply_and_they_compound():
    events = split_events(
        [("2026-06-01", 2.0), ("2026-08-01", 0.5), ("nope", "x"), ("2026-01-01", 1)]
    )
    factor, applied = split_factor(events, datetime(2026, 5, 1).date())
    assert (factor, applied) == (1.0, 2)
    assert split_factor(events, datetime(2026, 6, 1).date()) == (
        0.5,
        1,
    )  # the ex-date itself does not
    assert split_factor(events, datetime(2026, 9, 1).date()) == (1.0, 0)


def test_restate_scales_quantity_and_price_and_leaves_the_original_alone():
    original = {"date": "2026-05-01", "quantity": 30, "price": 3, "side": "buy", "account": "a"}
    restated, slack = restate_fills([original], split_events([("2026-06-01", 0.1)]))
    assert restated[0]["quantity"] == 3
    assert restated[0]["price"] == 30
    assert original["quantity"] == 30  # the caller's order is not mutated
    assert slack == 1
    # two accounts that each crossed the split may each be one share off
    other = {"date": "2026-05-02", "quantity": 10, "price": 3, "side": "sell", "account": "b"}
    _, wider = restate_fills([original, other], split_events([("2026-06-01", 0.1)]))
    assert wider == 2
    unchanged, none = restate_fills([original], [])
    assert unchanged == [original] and none == 0


def test_split_history_is_cached_for_a_day_including_an_empty_history(tmp_path):
    cache = tmp_path / "splits.json"
    calls = []

    def fetch(ticker):
        calls.append(ticker)
        return [("2026-08-14", 1 / 30)] if ticker == "BYND" else []

    now = datetime(2026, 11, 20, 12, 0, tzinfo=UTC)
    found, errors = load_splits(["BYND", "AAA"], cache_path=cache, fetch_fn=fetch, now=now)
    assert errors == {}
    assert found["AAA"] == []
    assert found["BYND"][0][0] == "2026-08-14"
    load_splits(["BYND", "AAA"], cache_path=cache, fetch_fn=fetch, now=now + timedelta(hours=23))
    assert calls == ["BYND", "AAA"]
    load_splits(["BYND"], cache_path=cache, fetch_fn=fetch, now=now + timedelta(hours=25))
    assert calls == ["BYND", "AAA", "BYND"]
    assert json.loads(cache.read_text())["schema_version"] == 1


def test_a_failed_download_reuses_a_stale_cache_and_otherwise_reports_the_ticker(tmp_path):
    cache = tmp_path / "splits.json"
    now = datetime(2026, 11, 20, 12, 0, tzinfo=UTC)

    def ok(ticker):
        return [("2026-01-02", 2.0)]

    load_splits(["MVIS"], cache_path=cache, fetch_fn=ok, now=now)

    def broken(ticker):
        raise RuntimeError("throttled")

    found, errors = load_splits(
        ["MVIS", "AMTD"], cache_path=cache, fetch_fn=broken, now=now + timedelta(days=3)
    )
    assert found["MVIS"] == [("2026-01-02", 2.0)]
    assert "AMTD" in errors and "MVIS" not in errors

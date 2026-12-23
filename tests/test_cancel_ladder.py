"""One typed phrase cancels every rung of a placed ladder."""

from __future__ import annotations

import pytest

from tests.test_trader_service import GOOD, post, svc  # noqa: F401
from tradility import trading as t


@pytest.fixture
def placed(svc, monkeypatch):  # noqa: F811
    monkeypatch.setenv("TRADILITY_SCHWAB_ACCESS_TOKEN", "tok")
    rungs = [{"quantity": 1, "offset_pct": -1}, {"quantity": 1, "offset_pct": -2}]
    ladder = {"ticker": "AAPL", "side": "buy", "account": "1234", "rungs": rungs}
    _, pv = post(svc, "/batch/preview", ladder)
    _, done = post(svc, "/batch/confirm", {"preview_id": pv["preview_id"], "phrase": pv["phrase"]})
    assert done["ladder_id"]
    return svc, done["ladder_id"]


def listed(service):
    return service.handle("GET", "/ladders", GOOD, b"")[1]["ladders"]


def deletes(service):
    return [c for c in service.fake.calls if c[0] == "DELETE"]


def test_a_placed_ladder_is_listed_and_cancelled_with_its_phrase(placed):
    service, ladder_id = placed
    (ladder,) = listed(service)
    assert ladder["ladder_id"] == ladder_id and len(ladder["orders"]) == 2
    code, refused = post(service, "/batch/cancel", {"ladder_id": ladder_id, "phrase": "CANCEL"})
    assert code == 422 and "CANCEL LADDER" in refused["error"] and not deletes(service)
    body = {"ladder_id": ladder_id, "phrase": f"CANCEL LADDER {ladder_id}"}
    code, done = post(service, "/batch/cancel", body)
    assert code == 200 and done["cancelled"] == 2 and done["failed"] == 0
    assert len(deletes(service)) == 2 and listed(service) == []
    assert post(service, "/batch/cancel", body)[0] == 422


@pytest.mark.parametrize(
    ("error", "status"), [(t.TradingError("filled"), "failed"), (OSError("timeout"), "unknown")]
)
def test_one_failed_cancel_does_not_stop_the_rest(placed, monkeypatch, error, status):
    service, ladder_id = placed
    real, seen = t.SchwabTrader.cancel, []

    def flaky(self, order_id, account=""):
        seen.append(order_id)
        if len(seen) == 1:
            raise error
        return real(self, order_id, account)

    monkeypatch.setattr(t.SchwabTrader, "cancel", flaky)
    body = {"ladder_id": ladder_id, "phrase": f"CANCEL LADDER {ladder_id}"}
    _, done = post(service, "/batch/cancel", body)
    assert [r["status"] for r in done["results"]] == [status, "cancelled"] and len(seen) == 2
    assert listed(service)  # still offered, so the failed rung can be retried


def test_old_ladders_and_damaged_lines_are_ignored(tmp_path):
    audit = t.Audit(tmp_path / "a.jsonl")
    audit.path.write_text(
        'not json\n[1]\n{"event": "batch_done", "ts": "2020-01-01", "ladder_id": "x"}\n'
    )
    assert t.Trader(t.Policy(), {}, audit).ladders() == []

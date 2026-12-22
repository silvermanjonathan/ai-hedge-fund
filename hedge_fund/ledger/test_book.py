"""The carried paper book, over hand-written closes — no network."""

from __future__ import annotations

import json

import pytest

from hedge_fund.data.errors import DataClientError
from hedge_fund.data.models import Price
from hedge_fund.ledger.book import load_targets, render_books, replay

D1, D2, D3 = "2026-11-02", "2026-11-09", "2026-11-16"
FLAT = {D1: 100.0, D2: 100.0, D3: 100.0}


class FakeData:
    def __init__(self, **closes):
        self.closes = {"SPY": FLAT, **closes}
        self.requests = []

    def get_prices(self, ticker, start_date, end_date, **kw):
        self.requests.append(ticker)
        if ticker == "BOOM":
            raise DataClientError("rate limited")
        return [
            Price(open=c, close=c, high=c, low=c, volume=1, time=f"{d}T00:00:00Z")
            for d, c in self.closes.get(ticker, {}).items()
            if start_date <= d <= end_date
        ]


def _record(path, desk, day, weights):
    path.write_text(json.dumps({"fund": desk, "as_of": day, "final_weights": weights}))
    return path


def test_gains_carry_into_the_next_week_instead_of_resetting():
    """+10% then +10% on a full position is +21%, not two fresh starts."""
    data = FakeData(A={D1: 100.0, D2: 110.0, D3: 121.0})
    book = replay("d", {D1: {"A": 1.0}, D2: {"A": 1.0}}, data, D3, cost_bps=0)
    assert [p.nav for p in book.points] == pytest.approx([1.0, 1.10, 1.21])
    assert book.traded == pytest.approx(1.0)  # bought once; the second week needed no trade


def test_a_short_earns_when_the_price_falls_and_cash_sits_still():
    data = FakeData(A={D1: 100.0, D2: 80.0}, B={D1: 50.0, D2: 50.0})
    book = replay("d", {D1: {"A": -0.5, "B": 0.25}}, data, D2, cost_bps=0)
    assert book.total_return == pytest.approx(0.10)
    assert book.weights == pytest.approx({"A": -0.4 / 1.1, "B": 0.25 / 1.1})


def test_a_dropped_name_is_sold_and_every_trade_is_charged():
    data = FakeData(A=FLAT, B=FLAT)
    book = replay("d", {D1: {"A": 1.0}, D2: {"B": 1.0}}, data, D3, cost_bps=100)
    # 1% to buy A. Then sell 1.00 and buy 0.99 of B, on 0.99 of NAV with 0.01 borrowed.
    assert book.points[0].nav == pytest.approx(0.99)
    assert book.points[-1].nav == pytest.approx(0.99 - 0.0199)
    assert set(book.weights) == {"B"}
    assert book.cost == pytest.approx(0.0299)


def test_drawdown_is_measured_from_the_peak_and_spy_from_the_start():
    data = FakeData(A={D1: 100.0, D2: 150.0, D3: 120.0}, SPY={D1: 100.0, D2: 90.0, D3: 105.0})
    book = replay("d", {D1: {"A": 1.0}, D2: {"A": 1.0}}, data, D3, cost_bps=0)
    assert book.max_drawdown == pytest.approx(-0.20)
    assert book.benchmark_return == pytest.approx(0.05)


def test_a_name_that_stops_trading_holds_its_last_close_and_is_named():
    data = FakeData(A={D1: 100.0, D2: 90.0})
    late = "2026-11-30"
    data.closes["SPY"] = {**FLAT, late: 100.0}
    book = replay("d", {D1: {"A": 1.0}}, data, late, cost_bps=0)
    assert book.total_return == pytest.approx(-0.10)
    assert book.stale == ["A"]
    assert "no recent price for A" in render_books([book])


def test_an_unpriced_target_is_not_bought_but_a_failed_request_propagates():
    book = replay("d", {D1: {"GONE": 1.0}}, FakeData(), D2)
    assert book.weights == {} and book.total_return == 0.0
    with pytest.raises(DataClientError):
        replay("d", {D1: {"BOOM": 1.0}}, FakeData(), D2)


def test_a_target_that_could_not_be_bought_is_named_with_its_size():
    data = FakeData(A=FLAT, LATE={D3: 100.0})
    targets = {D1: {"A": 0.5, "LATE": 0.02}, D2: {"A": 0.5, "LATE": -0.03}, D3: {"A": 0.5, "LATE": 0.02}}
    book = replay("d", targets, data, D3)
    assert book.skipped == {"LATE": [0.02, -0.03]}
    assert "approximate: LATE (2 of 3 records, up to -3.0%)" in render_books([book])
    assert "approximate" not in render_books([replay("d", {D1: {"A": 1.0}}, data, D3)])


def test_each_name_is_requested_once_so_a_split_cannot_straddle_two_requests():
    data = FakeData(A=FLAT)
    replay("d", {D1: {"A": 1.0}, D2: {"A": 0.5}, D3: {"A": 1.0}}, data, D3)
    assert sorted(data.requests) == ["A", "SPY"]


def test_records_group_by_desk_and_a_conflicting_day_is_refused(tmp_path):
    a = _record(tmp_path / "a.json", "quality", D1, {"A": 0.5, "Z": 0.0})
    b = _record(tmp_path / "b.json", "value", D1, {"B": 1.0})
    same = _record(tmp_path / "same.json", "quality", D1, {"A": 0.5})
    assert load_targets([a, b, same]) == {"quality": {D1: {"A": 0.5}}, "value": {D1: {"B": 1.0}}}
    other = _record(tmp_path / "other.json", "quality", D1, {"A": 0.9})
    with pytest.raises(ValueError, match="different book"):
        load_targets([a, other])


def test_a_record_after_today_is_ignored_and_none_at_all_is_an_error():
    book = replay("d", {D1: {"A": 1.0}, D3: {}}, FakeData(A=FLAT), D2)
    assert book.points[-1].day == D2 and book.weights
    with pytest.raises(ValueError, match="no record"):
        replay("d", {D3: {"A": 1.0}}, FakeData(A=FLAT), D2)

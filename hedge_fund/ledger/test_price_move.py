"""Price move since the filing, over a fake data client — no network."""

from __future__ import annotations

import pytest

from hedge_fund.data.errors import DataClientError
from hedge_fund.data.models import Price
from hedge_fund.ledger.price_move import annotate_price_moves, move_since
from hedge_fund.ledger.rules import Candidate, render_candidates, write_candidates_csv


class FakeData:
    def __init__(self, closes):
        self.closes = closes  # ticker -> {day: close}

    def get_prices(self, ticker, start_date, end_date, **kw):
        if ticker == "BOOM":
            raise DataClientError("rate limited")
        return [
            Price(open=c, close=c, high=c, low=c, volume=1, time=f"{d}T00:00:00Z")
            for d, c in self.closes.get(ticker, {}).items()
            if start_date <= d <= end_date
        ]


def _candidate(ticker, filed="2026-10-31"):
    return Candidate(ticker, "long", ["consensus_long"], ["a"], [], [], 70.0, filed)


def test_move_runs_from_the_close_on_or_before_the_filing():
    # 2026-10-31 is a Saturday, so the base is Friday's close.
    data = FakeData({"X": {"2026-10-30": 100.0, "2026-11-02": 90.0, "2026-12-21": 120.0}})
    assert move_since(data, "X", "2026-10-31", "2026-12-22") == pytest.approx(0.20)


def test_no_base_or_a_stale_latest_close_is_unknown_not_zero():
    data = FakeData({"LATE": {"2026-11-20": 1.0, "2026-12-21": 2.0}, "HALTED": {"2026-10-30": 1.0, "2026-11-20": 2.0}})
    assert move_since(data, "LATE", "2026-10-31", "2026-12-22") is None
    assert move_since(data, "HALTED", "2026-10-31", "2026-12-22") is None
    assert move_since(data, "NONE", "2026-10-31", "2026-12-22") is None


def test_only_a_large_move_warns_and_one_failure_spares_the_rest(tmp_path):
    data = FakeData(
        {
            "DOWN": {"2026-10-30": 100.0, "2026-12-21": 78.0},
            "CALM": {"2026-10-30": 100.0, "2026-12-21": 104.0},
        }
    )
    cs = [_candidate("BOOM"), _candidate("DOWN"), _candidate("CALM"), _candidate("UNDATED", filed=None)]
    assert annotate_price_moves(cs, data, "2026-12-22") == ["DOWN"]
    boom, down, calm, undated = cs
    assert boom.price_since_filing is None and undated.price_since_filing is None
    assert down.warnings == ["price -22% since the 2026-10-31 filing the schools judged"]
    assert calm.price_since_filing == pytest.approx(0.04) and calm.warnings == []

    text = render_candidates(cs)
    assert "since filing" in text and "-22%" in text and "+4%" in text
    assert "price_since_filing" in write_candidates_csv(cs, tmp_path / "c.csv").read_text().splitlines()[0]

"""A paper book per desk, carried from one weekly record to the next.

Every live cycle starts from the mandate's capital in cash, so its NAV says
nothing about how the desk has done. The records do hold what each cycle
wanted to own (`final_weights`), and that is enough: this replays them in
order, holding each book until the next record and trading the difference.

It is recomputed from the records every time and stores nothing, so it can
start from the first record on disk, a re-run changes nothing, and no state
file can drift from the receipts. It never feeds back into a cycle.

What it assumes, all of it visible in the output or here:
- Trades fill at the close of the record's date (the last close before it
  on a holiday), in fractional shares, at a flat cost per dollar traded.
- Each name's prices come from one request covering the whole replay, so a
  split between two weeks cannot read as a gain or a loss.
- Dividends, interest on cash and the cost of borrowing shorts are left out,
  for the book and for SPY alike.
- A held name whose prices stop (a delisting, a halt) keeps its last close,
  is sold there at the next record, and is named under the table until then.
- A target with no recent price is not bought, and its share stays in cash.
  It is named under the table with how often and how much, because a book
  missing names is not the book the desk asked for.
- Value is sampled at each record and today, so a drawdown between two
  records is missed.
"""

from __future__ import annotations

import json
from bisect import bisect_right
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import date, timedelta
from pathlib import Path

from hedge_fund.data.protocol import DataClient
from hedge_fund.ledger.store import BENCHMARK, PRICE_LOOKBACK_DAYS

DEFAULT_COST_BPS = 10.0


@dataclass
class Point:
    """The book at one close, after any trading that day."""

    day: str
    nav: float  # growth of 1.0
    benchmark: float  # SPY, growth of 1.0 from the same day


@dataclass
class DeskBook:
    desk: str
    points: list[Point]
    weights: dict[str, float]  # today's, after drift, as shares of NAV
    traded: float  # dollars traded per dollar of NAV, summed over rebalances
    cost: float  # the part of starting capital spent on trading
    stale: list[str] = field(default_factory=list)  # held now, with no recent price
    skipped: dict[str, list[float]] = field(default_factory=dict)  # ticker -> each target weight not bought
    n_records: int = 0

    @property
    def total_return(self) -> float:
        return self.points[-1].nav - 1

    @property
    def benchmark_return(self) -> float:
        return self.points[-1].benchmark - 1

    @property
    def max_drawdown(self) -> float:
        peak, worst = 1.0, 0.0
        for p in self.points:
            peak = max(peak, p.nav)
            worst = min(worst, p.nav / peak - 1)
        return worst


def load_targets(paths: Iterable[str | Path]) -> dict[str, dict[str, dict[str, float]]]:
    """desk -> date -> target weights, read from CycleRecord files.

    Two different books for one desk on one day is an error, not a choice to
    make quietly: it means an ad-hoc run was passed in beside the weekly one.
    """
    targets: dict[str, dict[str, dict[str, float]]] = defaultdict(dict)
    for path in paths:
        record = json.loads(Path(path).read_text())
        desk, day = record["fund"], record["as_of"]
        weights = {t: w for t, w in record["final_weights"].items() if w}
        if targets[desk].get(day, weights) != weights:
            raise ValueError(f"{path}: {desk} already has a different book for {day}")
        targets[desk][day] = weights
    return dict(targets)


class _Closes:
    """Closes by ticker, each fetched once over the whole replay."""

    def __init__(self, data_client: DataClient, start: str, today: str) -> None:
        self._client = data_client
        self._start = (date.fromisoformat(start) - timedelta(days=PRICE_LOOKBACK_DAYS)).isoformat()
        self._today = today
        self._series: dict[str, tuple[list[str], list[float]]] = {}

    def at(self, ticker: str, day: str) -> tuple[float | None, bool]:
        """(last close on or before *day*, whether it is recent)."""
        if ticker not in self._series:
            bars = self._client.get_prices(ticker, self._start, self._today)
            closes = sorted((b.time[:10], b.close) for b in bars if b.close and b.time[:10] <= self._today)
            self._series[ticker] = ([d for d, _ in closes], [c for _, c in closes])
        days, closes = self._series[ticker]
        i = bisect_right(days, day)
        if i == 0:
            return None, False
        oldest = (date.fromisoformat(day) - timedelta(days=PRICE_LOOKBACK_DAYS)).isoformat()
        return closes[i - 1], days[i - 1] >= oldest


def replay(
    desk: str,
    targets: dict[str, dict[str, float]],
    data_client: DataClient,
    today: str,
    cost_bps: float = DEFAULT_COST_BPS,
) -> DeskBook:
    """Carry one desk's book through *targets* (date -> weights) to *today*.

    A target with no recent price is not bought: the book cannot trade what
    it cannot price. Data-layer failures propagate; a book missing a week of
    prices would be wrong, not incomplete.
    """
    days = sorted(d for d in targets if d <= today)
    if not days:
        raise ValueError(f"{desk}: no record on or before {today}")
    closes = _Closes(data_client, days[0], today)
    spy_start, _ = closes.at(BENCHMARK, days[0])
    if not spy_start:
        raise ValueError(f"{desk}: no {BENCHMARK} close on or before {days[0]}")

    shares: dict[str, float] = {}
    cash, traded, cost = 1.0, 0.0, 0.0
    points: list[Point] = []
    skipped: dict[str, list[float]] = defaultdict(list)
    for day in days + ([today] if today > days[-1] else []):
        # A held name was priced when it was bought, so a close always exists.
        nav = cash + sum(n * closes.at(t, day)[0] for t, n in shares.items())
        if day in targets:
            if nav <= 0:
                raise ValueError(f"{desk}: the paper book is worth {nav:.4f} on {day}; it cannot be sized")
            wanted: dict[str, float] = {}
            for ticker, weight in targets[day].items():
                close, recent = closes.at(ticker, day)
                if recent:
                    wanted[ticker] = weight * nav / close
                else:
                    skipped[ticker].append(weight)
            moved = sum(
                abs(wanted.get(t, 0.0) - shares.get(t, 0.0)) * closes.at(t, day)[0] for t in set(wanted) | set(shares)
            )
            fee = moved * cost_bps / 10_000
            traded += moved / nav
            cost += fee
            nav -= fee
            shares = {t: n for t, n in wanted.items() if n}
            cash = nav - sum(n * closes.at(t, day)[0] for t, n in shares.items())
        points.append(Point(day, nav, closes.at(BENCHMARK, day)[0] / spy_start))

    end = points[-1]
    return DeskBook(
        desk=desk,
        points=points,
        weights={t: n * closes.at(t, end.day)[0] / end.nav for t, n in shares.items()},
        traded=traded,
        cost=cost,
        stale=sorted(t for t in shares if not closes.at(t, end.day)[1]),
        skipped=dict(skipped),
        n_records=len(days),
    )


def render_books(books: list[DeskBook], cost_bps: float = DEFAULT_COST_BPS) -> str:
    lines = [
        f"PAPER BOOK — each desk's target weights carried week to week, {cost_bps:g} bps per dollar traded",
        "Simulated. Excludes dividends, interest and borrow costs. Not orders, not advice.",
        "",
    ]
    head = f"{'desk':18}| {'since':10} | {'return':>8} | {'SPY':>8} | {'vs SPY':>8} | {'worst drop':>10} | {'long':>5} | {'short':>5} | {'names':>5} | {'largest':>14} | {'traded':>6} | {'cost':>6}"  # noqa: E501
    lines += [head, "-" * len(head)]
    for b in books:
        long = sum(w for w in b.weights.values() if w > 0)
        short = -sum(w for w in b.weights.values() if w < 0)
        top = max(b.weights.items(), key=lambda kv: abs(kv[1]), default=None)
        largest = f"{top[0]} {top[1]:+.0%}" if top else "-"
        lines.append(
            f"{b.desk:18}| {b.points[0].day:10} | {b.total_return:>+8.2%} | {b.benchmark_return:>+8.2%} | {b.total_return - b.benchmark_return:>+8.2%} | {b.max_drawdown:>10.2%} | {long:>5.0%} | {short:>5.0%} | {len(b.weights):>5} | {largest:>14} | {b.traded:>5.1f}x | {b.cost:>6.2%}"  # noqa: E501
        )
    for b in books:
        if b.stale:
            lines.append(f"{b.desk}: no recent price for {', '.join(b.stale)}; held at the last close")
        if b.skipped:
            names = ", ".join(
                f"{t} ({len(ws)} of {b.n_records} records, up to {max(ws, key=abs):+.1%})"
                for t, ws in sorted(b.skipped.items())
            )
            lines.append(f"{b.desk}: not bought for want of a price, so the return is approximate: {names}")
    return "\n".join(lines)

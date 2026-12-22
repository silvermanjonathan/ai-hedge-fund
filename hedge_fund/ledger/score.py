"""The scorecard: per-school, per-horizon forward performance.

A bullish or bearish verdict is scored once its horizon (21, 63, or 126
trading days) has fully elapsed: excess return over SPY from the entry close
to the close of the horizon-th trading day after the event date, signed by
the call. Neutral verdicts are not scored for return; they count toward a
school's neutral share. Alongside the SPY comparison, each verdict is
measured against the equal-weight return of every ticker the same school saw
on the same desk on the same day — the fairer bar when the universe itself
was screened for quality.

Every school in hedge_fund.roster appears in the output, whether or not it
has a single call, each carrying a coverage state (see ledger/coverage.py).
That is deliberate: this scorecard exists to decide which schools keep
their seat, and it cannot do that for a school it silently omits. A ranking
of the nine schools that happen to run weekly, printed with no mention of
the other nine, reads as complete when it is not.

The unit being scored is a VIEW: a run of consecutive verdicts by one
school on one name with the same signal from the same model. It is scored
once per horizon, from its first entry, provided it stood for the whole
horizon (rule 3). A new filing that leaves the signal unchanged continues
the view rather than ending it; companies file about every 63 trading
days, so ending it there discarded over half of all 63-day results and
every 126-day one. A changed signal, or a different model, ends the view.
The neutral and "cant tell" shares read the latest row per name, so
neither a repeat nor a prompt edit moves them on its own.

Entry and exit prices come from one price series fetched together, never
from the ledger's stored entry_close: that was read before any later
split, while the exit is split-adjusted, and mixing them scored a 4:1
split as a 75% loss.

Two columns, two questions. `coverage` says whether the numbers may be read
as a result at all. `status` is the judgment, and is only filled in when
coverage is "scored":

    earned     the mean clears zero by more than its margin of error (a
               one-sided 95% t-test, calls entered in the same week grouped
               together) and the hit rate is above one half
    unclear    the mean is positive and most calls hit, but by no more
               than luck could produce
    probation  the mean is not positive, or no more than half the calls hit

Before Dec 2026 "unclear" read as "earned", which a school with no skill
reached 35-43% of the time. The test is still approximate: a sample
dominated by one week passes by luck more often than 5% (up to about 13%
in simulation), so read `weeks` beside it. Everything here is information
for the user; nothing changes a registry or a mandate.
"""

from __future__ import annotations

import json
import logging
import math
import statistics
from collections import defaultdict
from dataclasses import asdict, dataclass
from datetime import date, timedelta

from scipy.stats import t as student_t

from hedge_fund.data.protocol import DataClient
from hedge_fund.ledger.coverage import (
    AD_HOC,
    classify,
    LEGEND,
    PROVISIONAL,
    SCORED,
    STATE_ORDER,
    UNSTAFFED,
)
from hedge_fund.ledger.store import BENCHMARK, Ledger, PRICE_LOOKBACK_DAYS
from hedge_fund.roster import blocked_reason, SCHOOLS

logger = logging.getLogger(__name__)

HORIZONS = (21, 63, 126)
STATUS_HORIZON = 63
# Horizons are counted in REAL trading days: forward_closes() keeps the bars
# the market actually printed and the scorer waits for len(closes) >= h, so
# holidays and half-days need no modelling and no market-calendar
# dependency. These two constants only size the price FETCH window.
#
# The pad is constant rather than proportional because holidays are roughly
# constant per window, not per trading day. At the old flat 1.6 multiplier
# the 21-day horizon had about two trading days of margin, and a window
# spanning Thanksgiving, Christmas and New Year can eat that — leaving
# fewer than 21 bars, which makes the verdict silently unscorable rather
# than raising. ~13 trading days of margin at every horizon now.
# Smallest cohort that makes the universe bar a mean rather than a
# comparison. A verdict is graded against the equal-weight return of the
# names sharing its (school, desk, event_date) group; at one name that is
# raw - raw = 0 by construction, and at two it is half the pairwise spread
# whatever the school said. Four leaves at least three others in the
# average.
#
# This matters more than it sounds: rows are dated by the cycle that made
# them and a cycle only writes rows for names whose snapshot changed, so
# over 269 weeks of quality-screen history the MEDIAN cohort is 1 and only
# 29% of weeks clear this floor. Below it the answer is None, not 0.0 —
# zeros would pull every school's mean toward zero and compress exactly
# the differences the metric exists to show. See ARCHITECTURE.md §11.6 for
# the standing-position design that would fix the cause.
MIN_UNIVERSE_COHORT = 4

_CALENDAR_STRETCH = 1.5  # calendar days per trading day (252/365 ~ 1.45)
_CALENDAR_PAD = 14  # absorbs any holiday cluster in the window

EARNED_CONFIDENCE = 0.95  # one-sided; how clearly a mean must clear zero to read "earned"

# Rows logged before Dec 2026 do not say which model wrote them. The default
# switched once in that time, after the 2026-11-21 catch-up run, so the date
# settles it. Rows since then carry a "model" field and never reach this.
_LEGACY_SWITCH_DATE = "2026-11-21"
_LEGACY_MODELS = ("claude-fable-5-1", "claude-fable-5-2")


@dataclass
class ScoreRow:
    school: str
    horizon: int
    n: int
    hit_rate: float | None
    mean_signed: float | None
    median_signed: float | None
    conf_weighted_mean: float | None
    stderr: float | None  # of mean_signed, calls entered in one ISO week grouped; None with a single week
    n_weeks: int  # distinct ISO weeks the scored calls were entered in
    mean_vs_universe: float | None
    n_vs_universe: int  # verdicts whose cohort cleared MIN_UNIVERSE_COHORT
    neutral_share: float | None
    insufficient_share: float | None
    coverage: str
    status: str


@dataclass
class Scorecard:
    today: str
    min_calls: int
    horizons: tuple[int, ...]
    rows: list[ScoreRow]
    since: str | None = None
    unpriced: tuple[str, ...] = ()  # tickers with a graded call whose prices are missing or stop early

    @property
    def coverage_by_state(self) -> dict[str, list[str]]:
        """school names grouped by coverage state, every roster school once."""
        seen: dict[str, str] = {}
        for r in self.rows:
            seen[r.school] = r.coverage
        grouped: dict[str, list[str]] = {state: [] for state in STATE_ORDER}
        for school, state in sorted(seen.items()):
            grouped.setdefault(state, []).append(school)
        return grouped

    def render(self) -> str:
        lines = [
            f"Scorecard as of {self.today} (min_calls={self.min_calls}; excess over SPY, signed by the call)"
            + (f"\n  counting verdicts made on or after {self.since}" if self.since else ""),
            "",
            self._render_coverage(),
            "",
        ]

        head = f"{'school':26}| {'h':>4} | {'n':>4} | {'weeks':>5} | {'hit':>6} | {'mean vs SPY':>18} | {'vs universe':>12} | {'neutral':>8} | {'cant tell':>9} | {'coverage':12} | status"  # noqa: E501
        lines += [head, "-" * len(head)]
        ranked = [r for r in self.rows if r.n or r.coverage in (SCORED, PROVISIONAL)]
        for r in ranked:
            mean = (
                "-"
                if r.mean_signed is None
                else f"{r.mean_signed:+.2%}" + ("" if r.stderr is None else f" ± {r.stderr:.2%}")
            )
            lines.append(
                f"{r.school:26}| {r.horizon:>4} | {r.n:>4} | {r.n_weeks:>5} | {_pct(r.hit_rate):>6} | {mean:>18} | {_pct(r.mean_vs_universe, signed=True):>12} | {_pct(r.neutral_share):>8} | {_pct(r.insufficient_share):>9} | {r.coverage:12} | {r.status}"  # noqa: E501
            )

        # Schools with no rows at all are named here rather than printed as
        # empty table rows, so the table stays readable and they still cannot
        # be mistaken for absent.
        silent = [r.school for r in self.rows if not r.n and r.coverage not in (SCORED, PROVISIONAL)]
        for school in sorted(set(silent)):
            state = next(r.coverage for r in self.rows if r.school == school)
            note = blocked_reason(school)
            detail = f" — {note.split('.')[0]}." if note else ""
            lines.append(
                f"{school:26}|    - |    - |     - |      - |                  - |            - |        - |         - | {state:12} | not ranked{detail}"  # noqa: E501
            )  # noqa: E501
        if self.unpriced:
            lines += [
                "",
                f"No prices, or prices that stop early: {', '.join(self.unpriced)}. Calls on these are left out of the "
                "table wherever a horizon cannot be measured.",
            ]
        return "\n".join(lines)

    def _render_coverage(self) -> str:
        grouped = self.coverage_by_state
        total = sum(len(v) for v in grouped.values())
        out = [f"Coverage — {total} schools in the registry"]
        for state in STATE_ORDER:
            names = grouped.get(state) or []
            shown = ", ".join(names) if names else "—"
            out.append(f"  {state:12} ({len(names):>2})  {shown}")
        out.append("")
        for state in STATE_ORDER:
            out.append(f"  {state:12} {LEGEND[state]}")
        if grouped.get(AD_HOC):
            out.append("")
            out.append(
                "  Schools marked ad-hoc are ranked below on the calls they have, but no "
                "mandate\n  scanned here staffs them, so those numbers will not grow. Do not "
                "read them\n  against a scored school."
            )
        if grouped.get(UNSTAFFED) or grouped.get("blocked"):
            out.append("")
            out.append(
                "  A school with no calls has no row in the table below. Absence here is not "
                "a poor\n  result — it is no result. Note the ledger holds only what was "
                "ingested: a school run\n  ad-hoc whose record never went through "
                "`aihf-ledger ingest` reads as unstaffed here."
            )
        return "\n".join(out)

    def to_json(self) -> str:
        return json.dumps(
            {
                "today": self.today,
                "min_calls": self.min_calls,
                "horizons": list(self.horizons),
                "since": self.since,
                "unpriced": list(self.unpriced),
                "rows": [asdict(r) for r in self.rows],
            },
            indent=2,
        )


def scorecard(
    ledger: Ledger,
    data_client: DataClient,
    today: str,
    horizons: tuple[int, ...] = HORIZONS,
    min_calls: int = 20,
    staffed: set[str] | None = None,
    since: str | None = None,
) -> Scorecard:
    """Score every school in the roster, not only those with calls.

    *staffed* is the set of school names some running mandate staffs, from
    ledger.coverage.staffed_schools(). It decides provisional vs ad-hoc; the
    ledger cannot, because a school in the rotation adds no rows between
    filings. None means "unknown", which reports every school with calls as
    ad-hoc rather than inventing a rotation.
    """
    rows = ledger.rows(since)
    staffed = staffed or set()
    with_calls = {r["school"] for r in rows}
    # The roster, plus anything in the ledger the roster has since dropped —
    # a renamed or retired school must not vanish from its own history.
    schools = sorted(set(SCHOOLS) | with_calls)

    # Rule 3: a view is scored only if it stood unchanged for its whole
    # horizon. One revised earlier than that never got a fair test —
    # grading it anyway measures a school on an opinion it had already
    # revised. ended_by[key] is the first later verdict that ended the view
    # this row belongs to, or None if it still stands. The whole row rather
    # than just its date, because disqualifying an earlier verdict also asks
    # whether the later one revised it at all (see _is_reask). *openers* are
    # the rows a view began on: the only ones graded, so a school repeating
    # itself every quarter is one call and not four. *latest* is each pair's
    # most recent row, which is what the share columns describe.
    by_pair: dict[tuple[str, str], list[dict]] = defaultdict(list)
    for r in rows:
        by_pair[(r["school"], r["ticker"])].append(r)
    ended_by: dict[str, dict | None] = {}
    openers: set[str] = set()
    latest: set[str] = set()
    for pair_rows in by_pair.values():
        ordered = sorted(pair_rows, key=lambda r: (r.get("event_date") or "", r.get("logged_at") or ""))
        latest.add(ordered[-1]["key"])
        for view, successor in _views(ordered):
            openers.add(view[0]["key"])
            for r in view:
                ended_by[r["key"]] = successor

    # The share columns come off *standing*, the latest row per name. They
    # cannot apply rule 3's horizon test: they are horizon-free and need no
    # prices, so they take its horizon-free projection instead, that a
    # replaced verdict is not a second opinion.
    # Without it a prompt edit moved these numbers on its own, because a
    # re-ask writes a second row under a new identity: the Sept 2026 edit
    # shifted akre's neutral share 8 points and pabrai's 10 without a single
    # school changing its mind. The cost is that a verdict a school itself
    # revised leaves the profile, so both columns read "of what a school
    # still says", not "of everything it ever said".
    standing = [r for r in rows if r["key"] in latest]
    neutral_share = {s: _share([r for r in standing if r["school"] == s]) for s in schools}
    # Of what a school still says, how much is "I cannot tell from this".
    # A high number is a data problem wearing a judgment's clothes.
    insufficient_share = {s: _insufficient([r for r in standing if r["school"] == s]) for s in schools}

    # Entry and forward closes per (ticker, event_date), fetched once per pair.
    max_h = max(horizons)
    bars_cache: dict[tuple[str, str], tuple[float | None, list[tuple[str, float]]]] = {}

    unpriced: set[tuple[str, str]] = set()  # (ticker, event_date) with a hole a wait will not fill

    def priced(ticker: str, event_date: str) -> tuple[float | None, list[tuple[str, float]]]:
        """(entry close, [(day, close) for each trading day after it]).

        The entry is the last close on or before *event_date*, None when
        there is none. One request covers both sides, so they share a split
        basis. The days matter: rule 3 needs the date a horizon ends, to
        know whether a verdict was superseded before it got there."""
        key = (ticker, event_date)
        if key not in bars_cache:
            start = date.fromisoformat(event_date)
            span = math.ceil(max_h * _CALENDAR_STRETCH) + _CALENDAR_PAD
            end = min(start + timedelta(days=span), date.fromisoformat(today))
            first = start - timedelta(days=PRICE_LOOKBACK_DAYS)
            try:
                bars = data_client.get_prices(ticker, first.isoformat(), end.isoformat())
            except Exception as exc:
                logger.warning("scorecard: no prices for %s from %s: %s", ticker, event_date, exc)
                bars = []
            days = sorted((b.time[:10], b.close) for b in bars if b.time[:10] <= today)
            before = [close for day, close in days if day <= event_date]
            # A verdict too young for a horizon has prices up to now; one on
            # a delisted name does not, and would otherwise just never score.
            recent = (end - timedelta(days=PRICE_LOOKBACK_DAYS)).isoformat()
            if not before or days[-1][0] < recent:
                unpriced.add(key)
            bars_cache[key] = (before[-1] if before else None, [d for d in days if d[0] > event_date])
        return bars_cache[key]

    # Raw forward returns for every priced row (neutral included: they define the universe bar).
    raw: dict[tuple[str, int], float] = {}  # (row key, horizon) -> close_h / entry - 1
    spy: dict[tuple[str, int], float] = {}  # (event_date, horizon) -> spy_h / spy_close - 1
    for r in rows:
        entry, closes = priced(r["ticker"], r["event_date"])
        spy_entry, spy_closes = priced(BENCHMARK, r["event_date"])
        if not entry or not spy_entry:
            continue
        for h in horizons:
            if len(closes) < h or len(spy_closes) < h:
                continue
            # Rule 3, which a view can fail two ways. The horizon ends on
            # the h-th trading day, and one revised on or before that day
            # was not held to the end of it. Separately, a re-ask on the
            # same filing is not a revision at all, so the earlier row
            # goes however long it stood — without that a prompt edit or a
            # model switch a quarter later scores one set of facts twice.
            later = ended_by[r["key"]]
            if later is not None and (_is_reask(r, later) or later["event_date"] <= closes[h - 1][0]):
                continue
            raw[(r["key"], h)] = closes[h - 1][1] / entry - 1
            spy[(r["event_date"], h)] = spy_closes[h - 1][1] / spy_entry - 1

    # Universe bar: equal-weight mean raw return of every ticker the school
    # saw on that desk that day — with CARRIED names in their own group.
    #
    # A carried name is one the school still holds a directional view on
    # after it left the screen. Pooling it with the screen's names would
    # benchmark a school partly against its own past holdings, which is the
    # one thing the universe bar must not do. Kept separate, a carried
    # cohort is usually one or two names and therefore falls below
    # MIN_UNIVERSE_COHORT, so carried verdicts get no universe bar at all.
    # That is the honest answer: a name off the screen has no screen cohort
    # to be compared with. It still scores against SPY, which is the
    # comparison that matters for a flip.
    #
    # Repeats of a standing view stay in the bar: they are not graded again,
    # but the school was shown the name that day all the same.
    groups: dict[tuple[str, str, bool, str, int], dict[str, float]] = defaultdict(dict)
    for r in rows:
        for h in horizons:
            if (r["key"], h) in raw:
                # Keyed by ticker: a name asked twice in one day is one name.
                cohort = groups[(r["school"], r["desk"], bool(r.get("carried")), r["event_date"], h)]
                cohort[r["ticker"]] = raw[(r["key"], h)]
    universe_mean = {
        g: (sum(v.values()) / len(v) if len(v) >= MIN_UNIVERSE_COHORT else None) for g, v in groups.items()
    }

    # (signed_vs_spy, conf, signed_vs_universe, entry week)
    stats: dict[tuple[str, int], list[tuple[float, float, float | None, tuple[int, int]]]] = defaultdict(list)
    for r in rows:
        if r["signal"] not in ("bullish", "bearish") or r["key"] not in openers:
            continue
        week = tuple(date.fromisoformat(r["event_date"]).isocalendar()[:2])
        direction = 1.0 if r["signal"] == "bullish" else -1.0
        for h in horizons:
            if (r["key"], h) not in raw:
                continue
            excess = raw[(r["key"], h)] - spy[(r["event_date"], h)]
            bar = universe_mean[(r["school"], r["desk"], bool(r.get("carried")), r["event_date"], h)]
            vs_universe = None if bar is None else direction * (raw[(r["key"], h)] - bar)
            stats[(r["school"], h)].append(
                (direction * excess, (r.get("confidence") or 0.0) / 100.0, vs_universe, week)
            )

    def summary(school: str, h: int) -> dict:
        xs = stats.get((school, h), [])
        n = len(xs)
        if n == 0:
            return {
                "n": 0,
                "hit_rate": None,
                "mean_signed": None,
                "median_signed": None,
                "conf_weighted_mean": None,
                "stderr": None,
                "n_weeks": 0,
                "mean_vs_universe": None,
                "n_vs_universe": 0,
            }
        signed = [x[0] for x in xs]
        weights = [x[1] for x in xs]
        # Only verdicts whose cohort cleared MIN_UNIVERSE_COHORT are graded
        # against the universe; the rest have no honest bar to grade against.
        graded = [x[2] for x in xs if x[2] is not None]
        return {
            "n": n,
            "hit_rate": sum(1 for v in signed if v > 0) / n,
            "mean_signed": sum(signed) / n,
            "median_signed": statistics.median(signed),
            "conf_weighted_mean": (sum(v * w for v, w in zip(signed, weights)) / sum(weights))
            if sum(weights) > 0
            else None,
            "stderr": _clustered_stderr(signed, [x[3] for x in xs]),
            "n_weeks": len({x[3] for x in xs}),
            "mean_vs_universe": (sum(graded) / len(graded)) if graded else None,
            "n_vs_universe": len(graded),
        }

    out: list[ScoreRow] = []
    for school in schools:
        anchor = summary(school, STATUS_HORIZON) if STATUS_HORIZON in horizons else None
        coverage = classify(
            school,
            n_at_anchor=anchor["n"] if anchor else 0,
            has_calls=school in with_calls,
            staffed=staffed,
            min_calls=min_calls,
        )
        for h in horizons:
            s = summary(school, h)
            # A verdict is only offered when the sample earns one. Anything
            # short of "scored" gets "-", so a thin sample cannot be read as
            # a ranking just because a word appears in the column.
            if coverage != SCORED or s["n"] < min_calls or anchor is None:
                status = "-"
            else:
                status = _judge(anchor)
            out.append(
                ScoreRow(
                    school=school,
                    horizon=h,
                    neutral_share=neutral_share[school],
                    insufficient_share=insufficient_share[school],
                    coverage=coverage,
                    status=status,
                    **s,
                )
            )
    missing = {
        r["ticker"]
        for r in rows
        if r["key"] in openers and r["signal"] != "neutral" and (r["ticker"], r["event_date"]) in unpriced
    }
    return Scorecard(
        today=today,
        min_calls=min_calls,
        horizons=tuple(horizons),
        rows=out,
        since=since,
        unpriced=tuple(sorted(missing)),
    )


def _model(row: dict) -> str:
    """The model that wrote *row*; inferred from its date when unrecorded."""
    recorded = row.get("model")
    if recorded:
        return recorded
    return _LEGACY_MODELS[(row.get("event_date") or "") > _LEGACY_SWITCH_DATE]


def _views(ordered: list[dict]) -> list[tuple[list[dict], dict | None]]:
    """Split one school's verdicts on one name, oldest first, into views.

    Each is (its rows, the verdict that ended it or None). A different model
    ends a view even when it agrees: it is a different analyst, and its
    record should not begin with calls it did not make.
    """
    views: list[list[dict]] = []
    for row in ordered:
        last = views[-1][-1] if views else None
        if last is not None and last["signal"] == row["signal"] and _model(last) == _model(row):
            views[-1].append(row)
        else:
            views.append([row])
    successors = [v[0] for v in views[1:]] + [None]
    return list(zip(views, successors))


def _clustered_stderr(values: list[float], weeks: list[tuple[int, int]]) -> float | None:
    """Standard error of the mean with calls entered in one week grouped.

    Twenty calls made on one Monday ride one market, so they are nearer to
    one observation than to twenty; the plain formula calls them twenty.
    None for a single week, which has no spread between weeks to measure.
    """
    n, groups = len(values), len(set(weeks))
    if groups < 2:
        return None
    mean = sum(values) / n
    totals: dict[tuple[int, int], float] = defaultdict(float)
    for value, week in zip(values, weeks):
        totals[week] += value - mean
    return math.sqrt(groups / (groups - 1) * sum(t * t for t in totals.values())) / n


def _judge(anchor: dict) -> str:
    """earned / unclear / probation for a sample big enough to judge."""
    if anchor["mean_signed"] <= 0 or anchor["hit_rate"] <= 0.5:
        return "probation"
    if anchor["stderr"] is None:
        return "unclear"
    margin = float(student_t.ppf(EARNED_CONFIDENCE, anchor["n_weeks"] - 1)) * anchor["stderr"]
    return "earned" if anchor["mean_signed"] > margin else "unclear"


def _is_reask(earlier: dict, later: dict) -> bool:
    """Did *later* re-ask *earlier*'s question rather than revise it?

    Ledger identity keys on the prompt, so editing one, or switching
    model, re-logs a whole cohort against filings that never moved. Those two rows are one
    opinion asked twice; counting both grades a school twice on a single
    judgment, which the horizon test alone cannot prevent once enough
    time has passed between the edits.

    Both dates must be present. A missing filing_date means "not known",
    and two unknowns are not a match — rows predating the field, or whose
    snapshot carried no period, fall back to the horizon test rather than
    being silently collapsed into each other.
    """
    earlier_filing = earlier.get("filing_date")
    return bool(earlier_filing) and earlier_filing == later.get("filing_date")


def _share(rows: list[dict]) -> float | None:
    return (sum(1 for r in rows if r["signal"] == "neutral") / len(rows)) if rows else None


def _insufficient(rows: list[dict]) -> float | None:
    """Share of a school's verdicts that reported basis "insufficient".

    None when no row carries a basis at all — rows written before the field
    existed say nothing, and 0.0 would claim they said "judged"."""
    known = [r for r in rows if r.get("basis")]
    if not known:
        return None
    return sum(1 for r in known if r["basis"] == "insufficient") / len(known)


def _pct(v: float | None, signed: bool = False) -> str:
    if v is None:
        return "-"
    return f"{v:+.2%}" if signed else f"{v:.0%}"

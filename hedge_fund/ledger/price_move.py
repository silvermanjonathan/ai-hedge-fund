"""How far a candidate has moved since the filing its verdicts judged.

The snapshot values a company at its close on the filing date, so a P/E a
school called cheap can be months old by the time the name is listed. The
Finviz screen uses today's price, so the two can disagree. This puts the
gap next to the candidate. It is read-only and never reaches a prompt: the
schools go on judging the filing-date multiple.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable
from datetime import date, timedelta

from hedge_fund.data.errors import DataClientError
from hedge_fund.data.protocol import DataClient
from hedge_fund.ledger.rules import Candidate
from hedge_fund.ledger.store import PRICE_LOOKBACK_DAYS

logger = logging.getLogger(__name__)

WARN_MOVE = 0.15  # past this, the multiple the schools judged is materially out of date
WARNING = "price {move:+.0%} since the {filed} filing the schools judged"


def move_since(data_client: DataClient, ticker: str, filing_date: str, today: str) -> float | None:
    """Return from the last close on or before *filing_date* to the last one
    on or before *today*, or None when either is missing.

    One request covers both ends, so a split between them cannot read as a
    move. A latest close older than the lookback is stale, not current.
    """
    start = date.fromisoformat(filing_date) - timedelta(days=PRICE_LOOKBACK_DAYS)
    fresh_from = (date.fromisoformat(today) - timedelta(days=PRICE_LOOKBACK_DAYS)).isoformat()
    bars = data_client.get_prices(ticker, start.isoformat(), today)
    closes = sorted((b.time[:10], b.close) for b in bars if b.time[:10] <= today)
    base = [close for day, close in closes if day <= filing_date]
    if not base or not base[-1] or closes[-1][0] < fresh_from:
        return None
    return closes[-1][1] / base[-1] - 1


def annotate_price_moves(candidates: Iterable[Candidate], data_client: DataClient, today: str) -> list[str]:
    """Fill price_since_filing on each candidate and warn past WARN_MOVE;
    returns the tickers warned about. A failed price request leaves that
    candidate blank: the list is still worth printing without it."""
    moved: list[str] = []
    for c in candidates:
        if not c.filing_date:
            continue
        try:
            c.price_since_filing = move_since(data_client, c.ticker, c.filing_date, today)
        except DataClientError as exc:
            logger.warning("candidates: no price move for %s: %s", c.ticker, exc)
            continue
        if c.price_since_filing is not None and abs(c.price_since_filing) >= WARN_MOVE:
            c.warnings.append(WARNING.format(move=c.price_since_filing, filed=c.filing_date))
            moved.append(c.ticker)
    return moved

"""Insider cluster buying: a deterministic, explainable baseline signal.

Rationale: open-market purchases by several officers/directors of the same company within a
short window are a well-documented positive predictor of future returns (opportunistic, not
routine, insider buying). Pre-scheduled Rule 10b5-1 plan trades carry little information and are
excluded by default. Only data accepted by the SEC *before* ``now`` is used (point-in-time).

Transaction code P ("open market or private purchase") also covers purchases that are not
discretionary buys of the US-listed security; the footnotes attached to the transaction flag them
at ingestion (``trader.data.edgar.footnotes``) and they are excluded by default: employee and
compensation plans (ESPP, LTI/incentive plans, 401(k), DRIP), purchases from the issuer in an
offering or under a purchase agreement (IPO, PIPE, private placement), and foreign lines or
foreign-currency prices of foreign issuers, whose insiders file Form 4 since 18 March 2026
(Holding Foreign Insiders Accountable Act): their price may be per ordinary share, not per ADS.
"""

from __future__ import annotations

import logging
from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import func, or_, select

from trader.broker.calendar import NEW_YORK
from trader.db import Database, FilingRow, InsiderTransactionRow
from trader.domain import Signal
from trader.marketdata import PriceData

# (ticker, day) -> last unadjusted close on or before ``day``, or None when unknown.
ReferenceClose = Callable[[str, date], Decimal | None]

log = logging.getLogger(__name__)

_UNCLASSIFIED = or_(
    InsiderTransactionRow.plan_purchase.is_(None),
    InsiderTransactionRow.offering_purchase.is_(None),
    InsiderTransactionRow.foreign_security.is_(None),
)


def unclassified_purchases(db: Database, start: datetime, end: datetime) -> int:
    """Code-P rows accepted in (start, end] stored before the footnote flags existed: the screen
    cannot exclude them, so results over that window are not fully filtered."""
    with db.session() as s:
        n = s.scalar(
            select(func.count())
            .select_from(InsiderTransactionRow)
            .where(
                InsiderTransactionRow.accepted_at > start,
                InsiderTransactionRow.accepted_at <= end,
                InsiderTransactionRow.code == "P",
                _UNCLASSIFIED,
            )
        )
    return int(n or 0)


SOURCE = "insider_cluster"
_SENIOR = ("CEO", "CHIEF EXECUTIVE", "CFO", "CHIEF FINANCIAL", "PRESIDENT", "CHAIR")


@dataclass(frozen=True)
class InsiderClusterParams:
    lookback_days: int = 30
    min_insiders: int = 2
    min_total_value: Decimal = Decimal("100000")
    min_insider_value: Decimal = Decimal("10000")
    min_purchase_price: Decimal = Decimal("5")
    exclude_10b5_1: bool = True
    # Footnote flags stored per transaction (see the module docstring).
    exclude_plan_purchases: bool = True
    exclude_offering_purchases: bool = True
    exclude_foreign_securities: bool = True
    # Optional sanity check, active only when a ``reference_close`` is passed: skip a purchase whose
    # price differs from the listed close by more than this fraction (ADS ratio, untranslated
    # currency, typos). None disables it.
    max_price_deviation: Decimal | None = None
    require_officer_or_director: bool = True
    require_senior_buyer: bool = False  # at least one CEO/CFO/President/Chair among the buyers
    horizon_days: int = 60
    stop_loss_pct: Decimal = Decimal("0.10")


@dataclass
class _Buyer:
    name: str
    title: str
    value: Decimal
    senior: bool


def _is_senior(title: str) -> bool:
    upper = title.upper()
    return any(s in upper for s in _SENIOR)


def reference_close_from_bars(prices: PriceData, max_staleness_days: int = 7) -> ReferenceClose:
    """``ReferenceClose`` over unadjusted daily bars: the last close on or before the day, if it is
    at most ``max_staleness_days`` old (a split in between could otherwise fake a deviation)."""

    def close(ticker: str, day: date) -> Decimal | None:
        bars = prices.get(ticker)
        if not bars:
            return None
        for back in range(max_staleness_days + 1):
            bar = bars.get(day - timedelta(days=back))
            if bar is not None:
                return bar.close
        return None

    return close


def _price_deviates(
    t: InsiderTransactionRow, p: InsiderClusterParams, now: datetime, reference_close: ReferenceClose | None
) -> bool:
    if p.max_price_deviation is None or reference_close is None or t.price is None or t.ticker is None:
        return False
    # Point-in-time: never a close from the decision day itself (it may not be final yet).
    day = min(t.transaction_date, now.astimezone(NEW_YORK).date() - timedelta(days=1))
    ref = reference_close(t.ticker, day)
    if ref is None or ref <= 0:
        return False  # no price data: the check cannot say anything
    return abs(t.price - ref) / ref > p.max_price_deviation


def _excluded_kinds(p: InsiderClusterParams) -> str:
    kinds = [
        label
        for on, label in (
            (p.exclude_10b5_1, "piani 10b5-1"),
            (p.exclude_plan_purchases, "piani per dipendenti"),
            (p.exclude_offering_purchases, "offerte dell'emittente"),
            (p.exclude_foreign_securities, "titoli esteri"),
        )
        if on
    ]
    return f" (esclusi {', '.join(kinds)})" if kinds else ""


def find_insider_clusters(
    db: Database,
    now: datetime,
    params: InsiderClusterParams | None = None,
    *,
    reference_close: ReferenceClose | None = None,
) -> list[Signal]:
    p = params or InsiderClusterParams()
    start = now - timedelta(days=p.lookback_days)
    with db.session() as s:
        rows = list(
            s.scalars(
                select(InsiderTransactionRow).where(
                    InsiderTransactionRow.accepted_at > start,
                    InsiderTransactionRow.accepted_at <= now,
                    InsiderTransactionRow.code == "P",
                    InsiderTransactionRow.acquired_disposed == "A",
                    InsiderTransactionRow.ticker.is_not(None),
                )
            )
        )
        accessions = sorted({r.accession for r in rows})
        urls: dict[str, str] = {}
        for i in range(0, len(accessions), 900):  # stay below SQLite's bound-parameter limit
            chunk = accessions[i : i + 900]
            for acc, url in s.execute(
                select(FilingRow.accession, FilingRow.url).where(FilingRow.accession.in_(chunk))
            ):
                urls[acc] = url

    filtering = p.exclude_plan_purchases or p.exclude_offering_purchases or p.exclude_foreign_securities
    unclassified = sum(1 for r in rows if None in (r.plan_purchase, r.offering_purchase, r.foreign_security))
    if filtering and unclassified:
        log.warning(
            "%d purchases in the window have no footnote flags (stored before they existed): "
            "run `trader data reflag-insider`; until then they are not filtered",
            unclassified,
        )

    by_ticker: dict[str, list[InsiderTransactionRow]] = defaultdict(list)
    for r in rows:
        if r.price is None or r.price < p.min_purchase_price:
            continue
        if p.exclude_10b5_1 and r.is_10b5_1:
            continue
        if p.exclude_plan_purchases and r.plan_purchase:
            continue
        if p.exclude_offering_purchases and r.offering_purchase:
            continue
        if p.exclude_foreign_securities and r.foreign_security:
            continue
        if _price_deviates(r, p, now, reference_close):
            continue
        if p.require_officer_or_director and not (r.is_officer or r.is_director):
            continue
        assert r.ticker is not None
        by_ticker[r.ticker].append(r)

    signals: list[Signal] = []
    for ticker, txs in sorted(by_ticker.items()):
        buyers: dict[int, _Buyer] = {}
        for t in txs:
            assert t.price is not None
            b = buyers.setdefault(
                t.owner_cik, _Buyer(t.owner_name, t.officer_title, Decimal("0"), _is_senior(t.officer_title))
            )
            b.value += t.shares * t.price
        qualified = {k: b for k, b in buyers.items() if b.value >= p.min_insider_value}
        total = sum((b.value for b in qualified.values()), Decimal("0"))
        if len(qualified) < p.min_insiders or total < p.min_total_value:
            continue
        if p.require_senior_buyer and not any(b.senior for b in qualified.values()):
            continue

        latest = max(t.accepted_at for t in txs)
        conviction = Decimal("0.55") + Decimal("0.10") * (len(qualified) - p.min_insiders)
        conviction += Decimal("0.10") * (total / p.min_total_value).log10()
        if any(b.senior for b in qualified.values()):
            conviction += Decimal("0.05")
        conviction = min(max(conviction, Decimal("0")), Decimal("0.95")).quantize(Decimal("0.01"))

        evidence: list[dict[str, Any]] = [
            {
                "owner": t.owner_name,
                "title": t.officer_title or ("Director" if t.is_director else ""),
                "transaction_date": t.transaction_date.isoformat(),
                "accepted_at": t.accepted_at.isoformat(),
                "shares": str(t.shares),
                "price": str(t.price),
                "value": str((t.shares * t.price).quantize(Decimal("0.01"))) if t.price else "0",
                "accession": t.accession,
                "url": urls.get(t.accession, ""),
            }
            for t in sorted(txs, key=lambda x: x.accepted_at)
            if t.owner_cik in qualified
        ]
        names = ", ".join(f"{b.name} ({b.title or 'Director'})" for b in qualified.values())
        iso = latest.isocalendar()
        signals.append(
            Signal(
                source=SOURCE,
                ticker=ticker,
                horizon_days=p.horizon_days,
                conviction=conviction,
                stop_loss_pct=p.stop_loss_pct,
                thesis=(
                    f"{len(qualified)} insider hanno acquistato azioni {ticker} sul mercato aperto negli "
                    f"ultimi {p.lookback_days} giorni per un totale di ${total:,.0f}: {names}. "
                    f"Acquisti discrezionali sul mercato{_excluded_kinds(p)}."
                ),
                evidence=evidence,
                dedup_key=f"{SOURCE}:{ticker}:{iso.year}-W{iso.week:02d}",
                created_at=now,
            )
        )
    return signals

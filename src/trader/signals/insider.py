"""Insider cluster buying: a deterministic, explainable baseline signal.

Rationale: open-market purchases by several officers/directors of the same company within a
short window are a well-documented positive predictor of future returns (opportunistic, not
routine, insider buying). Pre-scheduled Rule 10b5-1 plan trades carry little information and are
excluded by default. Only data accepted by the SEC *before* ``now`` is used (point-in-time).

Not every purchase coded "P" is a discretionary buy on the market: footnotes reveal employee plan
purchases (ESPP, dividend reinvestment), allocations in an IPO or offering and prices translated
from another currency (foreign issuers). Those transactions are excluded (see ``form4.py``).

A cluster is proposed only while it is fresh: its newest qualifying filing must be at most
``max_stale_sessions`` completed NYSE sessions old, as in the phase 2 study where the signal is
evaluated every day at the close and entered at the next open. Without this, the first run after a
backfill or downtime would propose clusters that are weeks old.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, fields, replace
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import yaml
from sqlalchemy import select

from trader.broker.calendar import first_session_open_after, nth_session_after, sessions_closed_between
from trader.db import Database, FilingRow, InsiderTransactionRow, SignalRow
from trader.domain import Signal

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
    require_officer_or_director: bool = True
    require_senior_buyer: bool = False  # at least one CEO/CFO/President/Chair among the buyers
    exclude_plan_purchases: bool = True  # ESPP, dividend reinvestment, 401(k), incentive plans
    exclude_offering_purchases: bool = True  # IPO, underwritten/registered offerings, placements
    exclude_converted_prices: bool = True  # price translated from another currency
    require_parsed_footnotes: bool = True  # with a footnote filter on, skip rows whose notes were never read
    max_stale_sessions: int | None = 1  # newest filing at most this many closed sessions old
    cooldown_days: int = 30  # no new signal for a ticker proposed within this many days
    horizon_days: int = 60  # calendar days; ignored when horizon_sessions is set
    horizon_sessions: int | None = None  # time exit after N sessions from the expected entry
    stop_loss_pct: Decimal = Decimal("0.10")


def load_params(path: Path) -> InsiderClusterParams:
    """Production parameters from ``config/signals.yaml`` (section ``insider_cluster``); missing file or
    keys keep the defaults. Unknown keys are an error, so a typo cannot silently change the signal."""
    params = InsiderClusterParams()
    if not path.exists():
        return params
    loaded = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    if not isinstance(loaded, dict):
        raise ValueError(f"{path}: expected a mapping at top level")
    section = loaded.get("insider_cluster") or {}
    if not isinstance(section, dict):
        raise ValueError(f"{path}: 'insider_cluster' must be a mapping")
    types = {f.name: f.type for f in fields(InsiderClusterParams)}
    values: dict[str, Any] = {}
    for key, value in section.items():
        if key not in types:
            raise ValueError(f"{path}: unknown insider_cluster parameter {key!r}")
        if "Decimal" in str(types[key]) and value is not None:
            value = Decimal(str(value))
        values[key] = value
    params = replace(params, **values)
    if params.stop_loss_pct <= 0 or params.stop_loss_pct >= 1:
        raise ValueError(f"{path}: stop_loss_pct must be in (0, 1)")
    if params.horizon_sessions is not None and not 1 <= params.horizon_sessions <= 250:
        raise ValueError(f"{path}: horizon_sessions must be in [1, 250]")
    return params


@dataclass
class _Buyer:
    name: str
    title: str
    value: Decimal
    senior: bool


def _is_senior(title: str) -> bool:
    upper = title.upper()
    return any(s in upper for s in _SENIOR)


def find_insider_clusters(
    db: Database, now: datetime, params: InsiderClusterParams | None = None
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

        recent: set[str] = set()
        if p.cooldown_days > 0:  # tickers already proposed by this generator (production database)
            recent = set(
                s.scalars(
                    select(SignalRow.ticker).where(
                        SignalRow.source == SOURCE,
                        SignalRow.created_at > now - timedelta(days=p.cooldown_days),
                        SignalRow.created_at <= now,
                    )
                )
            )

    by_ticker: dict[str, list[InsiderTransactionRow]] = defaultdict(list)
    for r in rows:
        if r.price is None or r.price < p.min_purchase_price:
            continue
        if p.exclude_10b5_1 and r.is_10b5_1:
            continue
        footnote_filter = (
            p.exclude_plan_purchases or p.exclude_offering_purchases or p.exclude_converted_prices
        )
        if footnote_filter and p.require_parsed_footnotes and not r.footnotes_parsed:
            continue  # unknown is not clean: run `trader ingest refresh-flags`
        if p.exclude_plan_purchases and r.plan_purchase:
            continue
        if p.exclude_offering_purchases and r.offering_purchase:
            continue
        if p.exclude_converted_prices and r.converted_price:
            continue
        if p.require_officer_or_director and not (r.is_officer or r.is_director):
            continue
        assert r.ticker is not None
        by_ticker[r.ticker].append(r)

    if p.horizon_sessions is not None:
        entry = first_session_open_after(now)
        # Time exit during the N-th session after entry (the study measures to that session's close).
        horizon_days = max(1, (nth_session_after(entry, p.horizon_sessions) - entry).days)
    else:
        horizon_days = p.horizon_days

    signals: list[Signal] = []
    for ticker, txs in sorted(by_ticker.items()):
        if ticker in recent:
            continue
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

        latest = max(t.accepted_at for t in txs if t.owner_cik in qualified)
        if p.max_stale_sessions is not None and sessions_closed_between(latest, now) > p.max_stale_sessions:
            continue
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
                horizon_days=horizon_days,
                conviction=conviction,
                stop_loss_pct=p.stop_loss_pct,
                thesis=(
                    f"{len(qualified)} insider hanno acquistato azioni {ticker} sul mercato aperto negli "
                    f"ultimi {p.lookback_days} giorni per un totale di ${total:,.0f}: {names}. "
                    f"Acquisti discrezionali (non piani 10b5-1)."
                ),
                evidence=evidence,
                dedup_key=f"{SOURCE}:{ticker}:{iso.year}-W{iso.week:02d}",
                created_at=now,
            )
        )
    return signals

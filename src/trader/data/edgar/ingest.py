"""Ingest EDGAR filings (Form 4 insider trades, 8-K current reports) into the database.

Point-in-time discipline: every stored record carries the SEC *acceptance* timestamp, which is
the earliest moment the information was public. Signals and backtests must only use records
whose ``accepted_at`` precedes the decision time.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from decimal import Decimal

from sqlalchemy import select

from trader.data.edgar.client import EdgarClient, EdgarDeferred, EdgarError
from trader.data.edgar.datasets import normalize_symbol
from trader.data.edgar.form4 import InsiderTransaction, OwnershipParseError, parse_ownership_xml
from trader.data.edgar.index import IndexEntry
from trader.data.edgar.sgml import Submission, SubmissionParseError, html_to_text, parse_submission
from trader.db import Database, FilingRow, FilingTextRow, InsiderTransactionRow

log = logging.getLogger(__name__)

LISTED_EXCHANGES = frozenset({"NYSE", "Nasdaq"})
SUPPORTED_FORMS = frozenset({"4", "8-K"})
TICKER_CACHE_KEY = "sec_ticker_map"
MAX_TICKER_MAP_AGE_DAYS = 7


@dataclass
class IngestReport:
    candidates: int = 0
    already_stored: int = 0
    fetched: int = 0
    stored: int = 0
    insider_rows: int = 0
    errors: list[str] = field(default_factory=list)
    download_errors: int = 0  # transient: worth retrying (parse errors are permanent)
    deferred: int = 0  # not attempted because the deadline passed (picked up next time)


_AMOUNT_TOLERANCE = Decimal("0.01")


def _same_amount(a: Decimal | None, b: Decimal | None) -> bool:
    """The SEC data sets round amounts (9676.539 -> 9676.54): rows loaded from them must still
    match the filing they came from."""
    if a is None or b is None:
        return a is b
    return abs(a - b) <= _AMOUNT_TOLERANCE


@dataclass
class ReflagReport:
    filings: int = 0
    rows_checked: int = 0
    rows_flagged: int = 0  # rows with at least one flag after re-reading the footnotes
    rows_changed: int = 0  # rows whose flags differ from what was stored (NULL counts as different)
    unmatched: int = 0  # stored rows with no identical transaction in the re-read filing
    deferred: int = 0
    errors: list[str] = field(default_factory=list)


class EdgarIngestor:
    def __init__(
        self,
        client: EdgarClient,
        db: Database,
        *,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        exchanges: frozenset[str] = LISTED_EXCHANGES,
        workers: int = 1,
    ) -> None:
        """``workers`` > 1 downloads filings concurrently; the client's shared throttle still caps
        the total request rate, so this only hides network latency. Storage stays sequential."""
        self.client = client
        self.db = db
        self.clock = clock
        self.exchanges = exchanges
        self.workers = max(1, workers)

    # ---------------------------------------------------------------- tickers
    def ticker_map(self, deadline: float | None = None) -> dict[int, str]:
        """CIK -> ticker for companies listed on the allowed exchanges, refreshed daily. If the
        refresh cannot finish before ``deadline``, yesterday's map is used."""
        today = self.clock().date().isoformat()
        cached = self.db.kv_get(TICKER_CACHE_KEY)
        if cached and cached.get("date") == today:
            return {int(k): v for k, v in cached["map"].items()}
        try:
            raw = self.client.ticker_exchange_map(deadline=deadline)
        except EdgarError:
            fresh_enough = (
                cached
                and (self.clock().date() - date.fromisoformat(cached["date"])).days <= MAX_TICKER_MAP_AGE_DAYS
            )
            if fresh_enough:
                return {int(k): v for k, v in cached["map"].items()}
            raise
        mapping = {cik: t for cik, (t, exch) in raw.items() if exch in self.exchanges}
        self.db.kv_set(TICKER_CACHE_KEY, {"date": today, "map": {str(k): v for k, v in mapping.items()}})
        return mapping

    # ----------------------------------------------------------------- ingest
    def ingest_day(
        self,
        day: date,
        forms: Iterable[str] = SUPPORTED_FORMS,
        tickers: dict[int, str] | None = None,
        deadline: float | None = None,
    ) -> IngestReport:
        entries = self.client.master_index(day, deadline=deadline)
        return self.ingest_entries(entries, forms, tickers=tickers, deadline=deadline)

    def ingest_latest(
        self, forms: Iterable[str] = SUPPORTED_FORMS, deadline: float | None = None
    ) -> IngestReport:
        entries: list[IndexEntry] = []
        for form in forms:
            entries.extend(self.client.latest(form, deadline=deadline))
        return self.ingest_entries(entries, forms, deadline=deadline)

    def ingest_entries(
        self,
        entries: Iterable[IndexEntry],
        forms: Iterable[str],
        *,
        tickers: dict[int, str] | None = None,
        deadline: float | None = None,
    ) -> IngestReport:
        """``tickers`` (CIK -> ticker) overrides today's listing map, e.g. for historical backfills
        that must include companies delisted since (no survivorship bias). ``deadline``
        (time.monotonic) stops starting downloads; what is left is reported as deferred."""
        wanted = set(forms) & SUPPORTED_FORMS
        tickers = tickers if tickers is not None else self.ticker_map(deadline=deadline)
        by_accession: dict[str, list[IndexEntry]] = {}
        for e in entries:
            if e.form in wanted:
                by_accession.setdefault(e.accession, []).append(e)
        # Keep only filings that involve a listed issuer (Form 4s are indexed under issuer and owner).
        relevant = {acc: es for acc, es in by_accession.items() if any(e.cik in tickers for e in es)}
        report = IngestReport(candidates=len(relevant))
        with self.db.session() as s:
            known = set(s.scalars(select(FilingRow.accession).where(FilingRow.accession.in_(list(relevant)))))
        report.already_stored = len(known)
        todo = [
            (acc, next((e for e in es if e.cik in tickers), es[0]))
            for acc, es in sorted(relevant.items())
            if acc not in known
        ]

        def fetch(item: tuple[str, IndexEntry]) -> tuple[str, IndexEntry, Submission | Exception]:
            acc, entry = item
            try:
                return (
                    acc,
                    entry,
                    parse_submission(self.client.submission_text(entry.path, deadline=deadline)),
                )
            except (SubmissionParseError, ValueError, RuntimeError) as exc:
                return acc, entry, exc

        if self.workers == 1:
            results: Iterable[tuple[str, IndexEntry, Submission | Exception]] = map(fetch, todo)
        else:
            pool = ThreadPoolExecutor(max_workers=self.workers)
            results = pool.map(fetch, todo)
        try:
            for acc, entry, outcome in results:
                if isinstance(outcome, EdgarDeferred):
                    report.deferred += 1
                    continue
                try:
                    if isinstance(outcome, EdgarError) and outcome.transient:
                        report.download_errors += 1
                    if isinstance(outcome, Exception):
                        raise outcome
                    report.fetched += 1
                    report.insider_rows += self.store(outcome, entry, tickers)
                    report.stored += 1
                except (SubmissionParseError, OwnershipParseError, ValueError, RuntimeError) as exc:
                    msg = f"{acc}: {exc}"
                    log.warning("ingest failed %s", msg)
                    report.errors.append(msg)
        finally:
            if self.workers > 1:
                pool.shutdown(wait=True, cancel_futures=True)
        return report

    # ----------------------------------------------------------------- reflag
    def reflag_purchases(self, since: datetime, deadline: float | None = None) -> ReflagReport:
        """Re-derive the footnote flags of stored code-P rows accepted after ``since`` by reading
        their filings again (rows stored before the flags existed read False).

        Rows are matched to the re-parsed transactions by content (code, date, ownership, shares and
        price within 0.01), not by position: the quarterly data sets number transactions in their
        own order and round amounts.
        """
        report = ReflagReport()
        with self.db.session() as s:
            rows = list(
                s.scalars(
                    select(InsiderTransactionRow)
                    .where(InsiderTransactionRow.accepted_at > since, InsiderTransactionRow.code == "P")
                    .order_by(InsiderTransactionRow.accession, InsiderTransactionRow.seq)
                )
            )
            by_acc: dict[str, list[InsiderTransactionRow]] = {}
            for r in rows:
                by_acc.setdefault(r.accession, []).append(r)
            urls: dict[str, str] = {}
            accessions = sorted(by_acc)
            for i in range(0, len(accessions), 900):  # stay below SQLite's bound-parameter limit
                chunk = accessions[i : i + 900]
                for acc, url in s.execute(
                    select(FilingRow.accession, FilingRow.url).where(FilingRow.accession.in_(chunk))
                ):
                    urls[acc] = url
        for acc in accessions:
            url = urls.get(acc, "")
            if "/Archives/" not in url:
                report.errors.append(f"{acc}: no EDGAR URL stored")
                continue
            try:
                sub = parse_submission(
                    self.client.submission_text(url.split("/Archives/", 1)[1], deadline=deadline)
                )
                doc = sub.first("4")
                if doc is None or not doc.xml:
                    raise SubmissionParseError("Form 4 without XML document")
                parsed = list(parse_ownership_xml(doc.xml).transactions)
            except EdgarDeferred:
                report.deferred += 1
                continue
            except (SubmissionParseError, OwnershipParseError, ValueError, RuntimeError) as exc:
                report.errors.append(f"{acc}: {exc}")
                continue
            report.filings += 1
            updates: list[tuple[int, InsiderTransaction]] = []
            for r in by_acc[acc]:
                report.rows_checked += 1
                match = next(
                    (
                        t
                        for t in parsed
                        if t.code == r.code
                        and t.acquired_disposed == r.acquired_disposed
                        and t.transaction_date == r.transaction_date
                        and t.direct == r.direct
                        and _same_amount(t.shares, r.shares)
                        and _same_amount(t.price, r.price)
                    ),
                    None,
                )
                if match is None:
                    report.unmatched += 1
                    continue
                parsed.remove(match)
                updates.append((r.id, match))
            with self.db.session() as s:
                for row_id, tx in updates:
                    row = s.get(InsiderTransactionRow, row_id)
                    if row is None:  # deleted meanwhile
                        report.unmatched += 1
                        continue
                    new = (tx.flags.plan_purchase, tx.flags.offering_purchase, tx.flags.foreign_security)
                    if (row.plan_purchase, row.offering_purchase, row.foreign_security) != new:
                        report.rows_changed += 1
                    row.plan_purchase, row.offering_purchase, row.foreign_security = new
                    report.rows_flagged += int(tx.flags.any)
        return report

    def store(self, sub: Submission, entry: IndexEntry, tickers: dict[int, str]) -> int:
        """Persist one parsed submission. Returns the number of insider transaction rows stored."""
        now = self.clock()
        url = f"https://www.sec.gov/Archives/{entry.path}"
        insider_rows = 0
        with self.db.session() as s:
            if s.get(FilingRow, sub.accession) is not None:
                return 0
            if sub.form == "4":
                doc = sub.first("4")
                xml = doc.xml if doc else None
                if not xml:
                    raise SubmissionParseError("Form 4 without XML document")
                own = parse_ownership_xml(xml)
                ticker = tickers.get(own.issuer_cik) or normalize_symbol(own.ticker)
                s.add(
                    FilingRow(
                        accession=sub.accession,
                        cik=own.issuer_cik,
                        ticker=ticker,
                        company=own.issuer_name,
                        form="4",
                        items="",
                        filed_date=sub.filed_date,
                        accepted_at=sub.accepted_at,
                        ingested_at=now,
                        url=url,
                    )
                )
                owner = own.primary_owner
                for tx in own.transactions:
                    s.add(
                        InsiderTransactionRow(
                            accession=sub.accession,
                            seq=tx.seq,
                            issuer_cik=own.issuer_cik,
                            ticker=ticker,
                            owner_cik=owner.cik,
                            owner_name=owner.name,
                            is_director=owner.is_director,
                            is_officer=owner.is_officer,
                            is_ten_pct_owner=owner.is_ten_pct_owner,
                            officer_title=owner.officer_title,
                            transaction_date=tx.transaction_date,
                            code=tx.code,
                            acquired_disposed=tx.acquired_disposed,
                            shares=tx.shares,
                            price=tx.price,
                            shares_owned_after=tx.shares_owned_after,
                            direct=tx.direct,
                            is_10b5_1=own.is_10b5_1,
                            plan_purchase=tx.flags.plan_purchase,
                            offering_purchase=tx.flags.offering_purchase,
                            foreign_security=tx.flags.foreign_security,
                            accepted_at=sub.accepted_at,
                            ingested_at=now,
                        )
                    )
                    insider_rows += 1
            elif sub.form == "8-K":
                cik = next((c for c in sub.ciks if c in tickers), entry.cik)
                docs = [sub.first("8-K"), *sub.by_prefix("EX-99")]
                parts = [
                    f"=== {d.type} ({d.filename}) ===\n{html_to_text(d.text)}" for d in docs if d is not None
                ]
                s.add(
                    FilingRow(
                        accession=sub.accession,
                        cik=cik,
                        ticker=tickers.get(cik),
                        company=entry.company,
                        form="8-K",
                        items=" | ".join(sub.items),
                        filed_date=sub.filed_date,
                        accepted_at=sub.accepted_at,
                        ingested_at=now,
                        url=url,
                    )
                )
                s.add(FilingTextRow(accession=sub.accession, text="\n\n".join(parts)))
            else:
                raise SubmissionParseError(f"unsupported form {sub.form}")
        return insider_rows

"""Bulk history of insider transactions from the SEC "Insider Transactions Data Sets".

Quarterly ZIP files (``<YYYY>q<N>_form345.zip``) with the flattened XML of Forms 3/4/5.
Only original Form 4 filings are loaded (amendments 4/A are skipped to avoid double counting).

Point-in-time: the data sets carry the *filing date*, not the acceptance time. ``accepted_at`` is
set to 23:59:59 New York time of the filing date. Forms 3/4/5 submitted by 22:00 ET get that
day's filing date (Regulation S-T, Rule 13(a)(4)); later submissions get the next business day,
so the stored time is never earlier than the real acceptance and backtests act at worst one
session late. Residual risk: filing-date adjustments granted by the SEC (Rule 13(b)) or hardship
exemptions can, rarely, date a filing before its public dissemination.
Filings already stored from the live EDGAR feed (exact acceptance time) are left untouched.

Footnotes (FOOTNOTES.tsv) referenced by the transaction's own columns are classified into the
same purchase flags as the live parser (see ``trader.data.edgar.footnotes``). The data sets have
no ``issuerForeignTradingSymbol``: a foreign line is recognised only from a currency footnote.
"""

from __future__ import annotations

import csv
import io
import logging
import re
import zipfile
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time
from decimal import Decimal, InvalidOperation
from pathlib import Path

from sqlalchemy import insert, select

from trader.broker.base import NEW_YORK
from trader.data.edgar.client import WWW, EdgarClient, EdgarError
from trader.data.edgar.footnotes import (
    TRANSACTION_FOOTNOTE_COLUMNS,
    PurchaseFlags,
    classify_footnotes,
    footnote_ids,
)
from trader.db import Database, FilingRow, InsiderTransactionRow
from trader.domain import normalize_ticker

log = logging.getLogger(__name__)

# SEC moved the newer quarters (2026q2 onwards) to a different folder; older ones stay put.
DATASET_URLS = (
    WWW + "/files/datastandardsinnovation/data/insider-transactions-data-sets/{quarter}_form345.zip",
    WWW + "/files/structureddata/data/insider-transactions-data-sets/{quarter}_form345.zip",
)
_QUARTER = re.compile(r"^\d{4}q[1-4]$")
_TICKER = re.compile(r"^[A-Z]{1,6}(-[A-Z])?$")
_TRUE = {"1", "true"}

csv.field_size_limit(1 << 30)


def normalize_symbol(raw: str) -> str | None:
    """As-filed trading symbol -> SEC-style ticker, or None when unusable ('NONE', 'N/A', ...)."""
    s = raw.strip().upper()
    if ":" in s:  # e.g. "NASDAQ: ABCD"
        s = s.rsplit(":", 1)[1].strip()
    if s.replace(".", "").replace("/", "").replace(" ", "") in {"NONE", "NA", "", "-", "--"}:
        return None
    s = normalize_ticker(s)
    return s if _TICKER.match(s) else None


def _parse_date(raw: str) -> date | None:
    raw = raw.strip()
    if not raw:
        return None
    for fmt in ("%d-%b-%Y", "%Y-%m-%d"):
        try:
            return datetime.strptime(raw, fmt).date()  # noqa: DTZ007 - calendar date only
        except ValueError:
            continue
    return None


def _dec(raw: str) -> Decimal | None:
    raw = raw.strip()
    if not raw:
        return None
    try:
        return Decimal(raw)
    except InvalidOperation:
        return None


def end_of_filing_day(day: date) -> datetime:
    return datetime.combine(day, time(23, 59, 59), tzinfo=NEW_YORK).astimezone(UTC)


def download_quarter(client: EdgarClient, quarter: str, cache_dir: Path) -> Path:
    if not _QUARTER.match(quarter):
        raise ValueError(f"quarter must look like 2025q1, got {quarter!r}")
    cache_dir.mkdir(parents=True, exist_ok=True)
    target = cache_dir / f"{quarter}_form345.zip"
    if not target.exists():
        resp = None
        error: EdgarError | None = None
        for url in DATASET_URLS:
            try:
                resp = client.get(url.format(quarter=quarter), allow_404=True)
            except EdgarError as exc:  # try the other folder before giving up
                error = exc
                continue
            if resp is not None:
                break
        if resp is None:
            if error is not None:
                raise error
            raise FileNotFoundError(f"SEC data set {quarter} not published yet")
        tmp = target.with_suffix(".tmp")
        tmp.write_bytes(resp.content)
        tmp.replace(target)
    return target


def _rows(zf: zipfile.ZipFile, name: str) -> Iterator[dict[str, str]]:
    with zf.open(name) as raw:
        text = io.TextIOWrapper(raw, encoding="utf-8", errors="replace", newline="")
        yield from csv.DictReader(text, delimiter="\t", quoting=csv.QUOTE_NONE)


@dataclass
class DatasetReport:
    quarter_file: str
    form4_filings: int = 0
    skipped_existing: int = 0
    skipped_no_ticker: int = 0
    filings_stored: int = 0
    transactions_stored: int = 0
    # With refresh_flags: footnote flags recomputed on rows already stored from this data set.
    flags_refreshed: int = 0
    flags_changed: int = 0
    flags_unmatched: int = 0
    flags_skipped_feed: int = 0  # filings stored from the live feed: use `reflag-insider` for them
    notes: list[str] = field(default_factory=list)


_ContentKey = tuple[date, str, str, Decimal, Decimal | None, bool, Decimal | None]


def _flags(acc: str, t: dict[str, str], footnotes: dict[tuple[str, str], str]) -> PurchaseFlags:
    return classify_footnotes(
        [
            footnotes.get((acc, fid), "")
            for col in TRANSACTION_FOOTNOTE_COLUMNS
            for fid in footnote_ids(t.get(col, ""))
        ]
    )


def _content_key(t: dict[str, str]) -> _ContentKey | None:
    shares = _dec(t.get("TRANS_SHARES", ""))
    tdate = _parse_date(t.get("TRANS_DATE", ""))
    if shares is None or tdate is None:
        return None
    return (
        tdate,
        t.get("TRANS_CODE", "").strip()[:4],
        t.get("TRANS_ACQUIRED_DISP_CD", "").strip()[:1],
        shares,
        _dec(t.get("TRANS_PRICEPERSHARE", "")),
        t.get("DIRECT_INDIRECT_OWNERSHIP", "").strip() != "I",
        _dec(t.get("SHRS_OWND_FOLWNG_TRANS", "")),
    )


def load_quarter(
    db: Database, zip_path: Path, *, now: datetime | None = None, refresh_flags: bool = False
) -> DatasetReport:
    """Load the original Form 4 filings of one quarter. ``refresh_flags`` also recomputes the
    footnote flags of rows already stored from this data set (offline, no download); rows that came
    from the live feed keep theirs (they were classified from the XML, which has more information)."""
    now = now or datetime.now(UTC)
    report = DatasetReport(quarter_file=zip_path.name)
    with zipfile.ZipFile(zip_path) as zf:
        subs = {
            r["ACCESSION_NUMBER"]: r
            for r in _rows(zf, "SUBMISSION.tsv")
            if r.get("DOCUMENT_TYPE", "").strip() == "4"
        }
        report.form4_filings = len(subs)
        owners: dict[str, list[dict[str, str]]] = {}
        for r in _rows(zf, "REPORTINGOWNER.tsv"):
            if r["ACCESSION_NUMBER"] in subs:
                owners.setdefault(r["ACCESSION_NUMBER"], []).append(r)
        txs: dict[str, list[dict[str, str]]] = {}
        for r in _rows(zf, "NONDERIV_TRANS.tsv"):
            if not txs and not report.notes:
                missing = [c for c in TRANSACTION_FOOTNOTE_COLUMNS if c not in r]
                if missing:
                    report.notes.append(f"NONDERIV_TRANS.tsv lacks {missing}: their footnotes are ignored")
            if r["ACCESSION_NUMBER"] in subs:
                txs.setdefault(r["ACCESSION_NUMBER"], []).append(r)
        footnotes: dict[tuple[str, str], str] = {}
        if "FOOTNOTES.tsv" in zf.namelist():
            for r in _rows(zf, "FOOTNOTES.tsv"):
                if r["ACCESSION_NUMBER"] in txs:
                    footnotes[(r["ACCESSION_NUMBER"], r.get("FOOTNOTE_ID", "").strip())] = " ".join(
                        (r.get("FOOTNOTE_TXT") or "").split()
                    )
        else:
            report.notes.append("FOOTNOTES.tsv missing: purchase flags not set")

    existing: set[str] = set()
    accessions = list(subs)
    with db.session() as s:
        for i in range(0, len(accessions), 900):  # stay below SQLite's bound-parameter limit
            chunk = accessions[i : i + 900]
            existing.update(s.scalars(select(FilingRow.accession).where(FilingRow.accession.in_(chunk))))
    report.skipped_existing = len(existing)

    filing_rows: list[dict[str, object]] = []
    tx_rows: list[dict[str, object]] = []
    refresh: dict[str, tuple[datetime | None, list[tuple[_ContentKey, PurchaseFlags]]]] = {}
    for acc, sub in subs.items():
        if acc in existing:
            if refresh_flags:
                filed_day = _parse_date(sub.get("FILING_DATE", ""))
                refresh[acc] = (
                    end_of_filing_day(filed_day) if filed_day else None,
                    [(k, _flags(acc, t, footnotes)) for t in txs.get(acc, []) if (k := _content_key(t))],
                )
            continue
        filed = _parse_date(sub.get("FILING_DATE", ""))
        ticker = normalize_symbol(sub.get("ISSUERTRADINGSYMBOL", ""))
        cik_raw = sub.get("ISSUERCIK", "").strip()
        if filed is None or not cik_raw.isdigit():
            continue
        if ticker is None:
            report.skipped_no_ticker += 1
            continue
        accepted = end_of_filing_day(filed)
        cik = int(cik_raw)
        filing_rows.append(
            {
                "accession": acc,
                "cik": cik,
                "ticker": ticker,
                "company": sub.get("ISSUERNAME", "")[:200],
                "form": "4",
                "items": "",
                "filed_date": filed,
                "accepted_at": accepted,
                "ingested_at": now,
                "url": f"https://www.sec.gov/Archives/edgar/data/{cik}/{acc}.txt",
                "analyzed": False,
            }
        )
        ows = owners.get(acc, [])
        # Joint filings: attribute the transaction once, preferring an officer/director.
        primary = next(
            (o for o in ows if {"Officer", "Director"} & set(o.get("RPTOWNER_RELATIONSHIP", "").split(","))),
            ows[0] if ows else None,
        )
        if primary is None:
            continue
        rel = set(primary.get("RPTOWNER_RELATIONSHIP", "").split(","))
        owner_cik = primary.get("RPTOWNERCIK", "").strip()
        plan = sub.get("AFF10B5ONE", "").strip().lower() in _TRUE
        for seq, t in enumerate(sorted(txs.get(acc, []), key=lambda x: int(x.get("NONDERIV_TRANS_SK") or 0))):
            shares = _dec(t.get("TRANS_SHARES", ""))
            tdate = _parse_date(t.get("TRANS_DATE", ""))
            if shares is None or tdate is None:
                continue
            flags = _flags(acc, t, footnotes)
            tx_rows.append(
                {
                    "accession": acc,
                    "seq": seq,
                    "issuer_cik": cik,
                    "ticker": ticker,
                    "owner_cik": int(owner_cik) if owner_cik.isdigit() else 0,
                    "owner_name": primary.get("RPTOWNERNAME", "")[:200],
                    "is_director": "Director" in rel,
                    "is_officer": "Officer" in rel,
                    "is_ten_pct_owner": "TenPercentOwner" in rel,
                    "officer_title": primary.get("RPTOWNER_TITLE", "")[:200],
                    "transaction_date": tdate,
                    "code": t.get("TRANS_CODE", "").strip()[:4],
                    "acquired_disposed": t.get("TRANS_ACQUIRED_DISP_CD", "").strip()[:1],
                    "shares": shares,
                    "price": _dec(t.get("TRANS_PRICEPERSHARE", "")),
                    "shares_owned_after": _dec(t.get("SHRS_OWND_FOLWNG_TRANS", "")),
                    "direct": t.get("DIRECT_INDIRECT_OWNERSHIP", "").strip() != "I",
                    "is_10b5_1": plan,
                    "plan_purchase": flags.plan_purchase,
                    "offering_purchase": flags.offering_purchase,
                    "foreign_security": flags.foreign_security,
                    "accepted_at": accepted,
                    "ingested_at": now,
                }
            )

    with db.session() as s:
        for i in range(0, len(filing_rows), 5000):
            s.execute(insert(FilingRow), filing_rows[i : i + 5000])
        for i in range(0, len(tx_rows), 5000):
            s.execute(insert(InsiderTransactionRow), tx_rows[i : i + 5000])
    report.filings_stored = len(filing_rows)
    report.transactions_stored = len(tx_rows)
    if refresh:
        _refresh_flags(db, refresh, report)
    return report


def _refresh_flags(
    db: Database,
    refresh: dict[str, tuple[datetime | None, list[tuple[_ContentKey, PurchaseFlags]]]],
    report: DatasetReport,
) -> None:
    accessions = sorted(refresh)
    for i in range(0, len(accessions), 900):  # stay below SQLite's bound-parameter limit
        chunk = accessions[i : i + 900]
        with db.session() as s:
            query = select(FilingRow.accession, FilingRow.accepted_at).where(FilingRow.accession.in_(chunk))
            accepted: dict[str, datetime] = {acc: at for acc, at in s.execute(query)}
            rows: dict[str, list[InsiderTransactionRow]] = {}
            for r in s.scalars(
                select(InsiderTransactionRow)
                .where(InsiderTransactionRow.accession.in_(chunk))
                .order_by(InsiderTransactionRow.accession, InsiderTransactionRow.seq)
            ):
                rows.setdefault(r.accession, []).append(r)
            for acc in chunk:
                marker, keyed = refresh[acc]
                if marker is None or accepted.get(acc) != marker:
                    report.flags_skipped_feed += 1
                    continue
                pool = list(keyed)
                for r in rows.get(acc, []):
                    key = (
                        r.transaction_date,
                        r.code,
                        r.acquired_disposed,
                        r.shares,
                        r.price,
                        r.direct,
                        r.shares_owned_after,
                    )
                    hit = next((j for j, (k, _) in enumerate(pool) if k == key), None)
                    if hit is None:
                        report.flags_unmatched += 1
                        continue
                    flags = pool.pop(hit)[1]
                    new = (flags.plan_purchase, flags.offering_purchase, flags.foreign_security)
                    if (r.plan_purchase, r.offering_purchase, r.foreign_security) != new:
                        report.flags_changed += 1
                    r.plan_purchase, r.offering_purchase, r.foreign_security = new
                    report.flags_refreshed += 1

"""Purchases coded P that are not discretionary market buys, schema migration and flag refresh."""

from __future__ import annotations

import sqlite3
import zipfile
from datetime import UTC, date, datetime
from decimal import Decimal as D
from pathlib import Path

import httpx
from sqlalchemy import select, update

from trader.data.edgar.client import EdgarClient
from trader.data.edgar.datasets import load_quarter, refresh_quarter_flags
from trader.data.edgar.form4 import classify_footnotes, parse_ownership_xml
from trader.data.edgar.ingest import EdgarIngestor
from trader.db import Database, FilingRow, InsiderTransactionRow, add_missing_columns

# ------------------------------------------------------------- footnote classifier


def test_classify_footnotes_patterns() -> None:
    assert classify_footnotes(
        ["Shares purchased under the issuer's Employee Stock Purchase Plan"]
    ).plan_purchase
    assert classify_footnotes(["Acquired through the Company's dividend reinvestment plan."]).plan_purchase
    assert classify_footnotes(
        ["Purchased pursuant to a Rule 10b5-1 trading plan adopted on May 1"]
    ).plan_purchase
    assert not classify_footnotes(
        ["This purchase was not made pursuant to a Rule 10b5-1 plan."]
    ).plan_purchase
    assert classify_footnotes(
        ["Reflects Common Shares purchased in the Issuer's initial public offering."]
    ).any
    assert classify_footnotes(["Purchased in the underwritten public offering at $12.00"]).offering_purchase
    assert classify_footnotes(["Acquired in a private placement under a securities purchase agreement"]).any
    assert classify_footnotes(["The price was translated from New Taiwan dollars, NT$1,995."]).converted_price
    assert classify_footnotes(["Price of C$14.20 per share on the TSX"]).converted_price
    assert classify_footnotes(["Price in EUR converted at the ECB rate"]).converted_price
    # Ordinary purchase footnotes stay unflagged.
    plain = classify_footnotes(
        [
            "The price reported is a weighted average; shares were bought at prices from $10.01 to $10.40.",
            "Price per share is in US$ and includes no commissions.",
            "Each Series A Preferred Share automatically converted into Common Shares at a rate of 1:1.",
        ]
    )
    assert not plain.any
    assert not classify_footnotes([]).any


def _ownership_xml(transactions: str, footnotes: str) -> str:
    return f"""<?xml version="1.0"?>
<ownershipDocument>
  <schemaVersion>X0508</schemaVersion>
  <documentType>4</documentType>
  <issuer><issuerCik>0000000111</issuerCik><issuerName>ACME CORP</issuerName>
    <issuerTradingSymbol>ACME</issuerTradingSymbol></issuer>
  <reportingOwner>
    <reportingOwnerId><rptOwnerCik>0000000500</rptOwnerCik>
      <rptOwnerName>DOE JANE</rptOwnerName></reportingOwnerId>
    <reportingOwnerRelationship><isDirector>1</isDirector><isOfficer>1</isOfficer>
      <officerTitle>CEO</officerTitle></reportingOwnerRelationship>
  </reportingOwner>
  <aff10b5One>0</aff10b5One>
  <nonDerivativeTable>{transactions}</nonDerivativeTable>
  <footnotes>{footnotes}</footnotes>
</ownershipDocument>"""


def _tx(
    day: str, shares: str, price: str, *, price_fn: str = "", shares_fn: str = "", holding_fn: str = ""
) -> str:
    def ref(fn: str) -> str:
        return f'<footnoteId id="{fn}"/>' if fn else ""

    return f"""<nonDerivativeTransaction>
      <securityTitle><value>Common Stock</value></securityTitle>
      <transactionDate><value>{day}</value></transactionDate>
      <transactionCoding><transactionFormType>4</transactionFormType><transactionCode>P</transactionCode>
        <equitySwapInvolved>0</equitySwapInvolved></transactionCoding>
      <transactionAmounts>
        <transactionShares><value>{shares}</value>{ref(shares_fn)}</transactionShares>
        <transactionPricePerShare><value>{price}</value>{ref(price_fn)}</transactionPricePerShare>
        <transactionAcquiredDisposedCode><value>A</value></transactionAcquiredDisposedCode>
      </transactionAmounts>
      <postTransactionAmounts><sharesOwnedFollowingTransaction><value>9000</value>{ref(holding_fn)}
        </sharesOwnedFollowingTransaction></postTransactionAmounts>
      <ownershipNature><directOrIndirectOwnership><value>D</value></directOrIndirectOwnership></ownershipNature>
    </nonDerivativeTransaction>"""


FOOTNOTES = """
  <footnote id="F1">Reflects Common Shares purchased in the Issuer's initial public offering.</footnote>
  <footnote id="F2">The price per share was translated from New Taiwan dollars
    at the rate of NT$32.9 to US$1.</footnote>
  <footnote id="F3">Includes 1,200 shares acquired under the Company's
    Employee Stock Purchase Plan.</footnote>
  <footnote id="F4">Weighted average price; range $20.10 to $20.60.</footnote>
"""


def test_parser_flags_only_the_transaction_footnotes() -> None:
    doc = parse_ownership_xml(
        _ownership_xml(
            _tx("2026-11-16", "1000", "17.00", shares_fn="F1")
            + _tx("2026-11-17", "2000", "60.57", price_fn="F2")
            + _tx("2026-11-18", "300", "20.35", price_fn="F4", holding_fn="F3"),
            FOOTNOTES,
        )
    )
    ipo, converted, market = doc.transactions
    assert ipo.flags.offering_purchase and not ipo.flags.plan_purchase
    assert converted.flags.converted_price and not converted.flags.offering_purchase
    # The ESPP footnote is on the holdings after the trade, not on the purchase: not flagged.
    assert not market.flags.any


# ------------------------------------------------------------------ SEC data sets

SUB = "ACCESSION_NUMBER\tFILING_DATE\tDOCUMENT_TYPE\tISSUERCIK\tISSUERNAME\tISSUERTRADINGSYMBOL\tAFF10B5ONE\n"
OWN = "ACCESSION_NUMBER\tRPTOWNERCIK\tRPTOWNERNAME\tRPTOWNER_RELATIONSHIP\tRPTOWNER_TITLE\n"
TRX = (
    "ACCESSION_NUMBER\tNONDERIV_TRANS_SK\tTRANS_DATE\tTRANS_CODE\tTRANS_SHARES\tTRANS_SHARES_FN\t"
    "TRANS_PRICEPERSHARE\tTRANS_PRICEPERSHARE_FN\tTRANS_ACQUIRED_DISP_CD\tSHRS_OWND_FOLWNG_TRANS\t"
    "SHRS_OWND_FOLWNG_TRANS_FN\tDIRECT_INDIRECT_OWNERSHIP\n"
)
FNS = "ACCESSION_NUMBER\tFOOTNOTE_ID\tFOOTNOTE_TXT\n"


def make_zip(path: Path, *, with_footnotes: bool = True) -> Path:
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr(
            "SUBMISSION.tsv", SUB + "0000000001-26-000001\t16-NOV-2026\t4\t0000000111\tACME CORP\tACME\t0\n"
        )
        zf.writestr("REPORTINGOWNER.tsv", OWN + "0000000001-26-000001\t0000000500\tDOE JANE\tDirector\t\n")
        zf.writestr(
            "NONDERIV_TRANS.tsv",
            TRX
            + "0000000001-26-000001\t1\t16-NOV-2026\tP\t1000\tF1\t17.0\t\tA\t1000\t\tD\n"
            + "0000000001-26-000001\t2\t17-NOV-2026\tP\t500\t\t18.0\tF2\tA\t1500\t\tD\n"
            + "0000000001-26-000001\t3\t18-NOV-2026\tP\t500\t\t19.0\t\tA\t2000\tF3\tD\n",
        )
        if with_footnotes:
            zf.writestr(
                "FOOTNOTES.tsv",
                FNS
                + "0000000001-26-000001\tF1\tPurchased in the Issuer's initial public offering.\n"
                + "0000000001-26-000001\tF2\tPrice translated from CHF at the exchange rate of the day.\n"
                + "0000000001-26-000001\tF3\tIncludes shares bought through the ESPP.\n",
            )
    return path


def _flags(db: Database) -> list[tuple[int, bool, bool, bool, bool]]:
    with db.session() as s:
        return [
            (r.seq, r.offering_purchase, r.converted_price, r.plan_purchase, r.footnotes_parsed)
            for r in s.scalars(select(InsiderTransactionRow).order_by(InsiderTransactionRow.seq))
        ]


def test_dataset_loader_flags_from_footnote_columns(tmp_path: Path) -> None:
    db = Database(f"sqlite:///{tmp_path / 'ds.sqlite'}")
    report = load_quarter(db, make_zip(tmp_path / "2026q4_form345.zip"))
    assert report.flagged == 2 and not report.notes
    assert _flags(db) == [
        (0, True, False, False, True),
        (1, False, True, False, True),
        (2, False, False, False, True),
    ]


def test_refresh_quarter_flags_fills_rows_loaded_without_footnotes(tmp_path: Path) -> None:
    db = Database(f"sqlite:///{tmp_path / 'ds.sqlite'}")
    report = load_quarter(db, make_zip(tmp_path / "old.zip", with_footnotes=False))
    assert report.notes and all(not parsed for *_, parsed in _flags(db))
    updated, flagged = refresh_quarter_flags(db, make_zip(tmp_path / "new.zip"))
    assert (updated, flagged) == (3, 2)
    assert _flags(db) == [
        (0, True, False, False, True),
        (1, False, True, False, True),
        (2, False, False, False, True),
    ]
    assert refresh_quarter_flags(db, make_zip(tmp_path / "new.zip")) == (0, 0)  # idempotent


# ---------------------------------------------------------------------- migration


def test_existing_database_gets_new_columns(tmp_path: Path) -> None:
    path = tmp_path / "old.sqlite"
    Database(f"sqlite:///{path}").engine.dispose()
    con = sqlite3.connect(path)
    for col in ("plan_purchase", "offering_purchase", "converted_price", "footnotes_parsed"):
        con.execute(f"ALTER TABLE insider_transactions DROP COLUMN {col}")
    con.execute(
        "INSERT INTO insider_transactions (accession, seq, issuer_cik, owner_cik, owner_name, "
        "is_director, is_officer, is_ten_pct_owner, officer_title, transaction_date, code, "
        "acquired_disposed, shares, direct, is_10b5_1, accepted_at, ingested_at) VALUES "
        "('a', 0, 1, 2, 'x', 1, 0, 0, '', '2026-11-02', 'P', 'A', '10', 1, 0, "
        "'2026-11-02 15:00:00', '2026-11-02 15:00:00')"
    )
    con.commit()
    con.close()
    db = Database(f"sqlite:///{path}")  # migrates on open
    with db.session() as s:
        row = s.scalars(select(InsiderTransactionRow)).one()
        assert row.footnotes_parsed is False and row.plan_purchase is False
    assert add_missing_columns(db.engine) == []


# ------------------------------------------------------------- refresh from EDGAR


def _submission(accession: str, xml: str) -> str:
    return f"""<SEC-DOCUMENT>{accession}.txt : 20261117
<SEC-HEADER>{accession}.hdr.sgml : 20261117
<ACCEPTANCE-DATETIME>20261117180501
ACCESSION NUMBER:		{accession}
CONFORMED SUBMISSION TYPE:	4
PUBLIC DOCUMENT COUNT:		1
FILED AS OF DATE:		20261117
ISSUER:
	COMPANY DATA:
		CENTRAL INDEX KEY:			0000000111
</SEC-HEADER>
<DOCUMENT>
<TYPE>4
<SEQUENCE>1
<FILENAME>doc.xml
<TEXT>
<XML>
{xml}
</XML>
</TEXT>
</DOCUMENT>
</SEC-DOCUMENT>"""


def test_refresh_flags_rereads_stored_purchases(tmp_path: Path) -> None:
    acc = "0000000009-26-000009"
    xml = _ownership_xml(
        _tx("2026-11-16", "1000", "17.00", shares_fn="F1") + _tx("2026-11-18", "300", "20.35", price_fn="F4"),
        FOOTNOTES,
    )
    db = Database(f"sqlite:///{tmp_path / 'r.sqlite'}")
    accepted = datetime(2026, 11, 17, 23, 5, tzinfo=UTC)
    with db.session() as s:
        s.add(
            FilingRow(
                accession=acc,
                cik=111,
                ticker="ACME",
                company="ACME CORP",
                form="4",
                items="",
                filed_date=date(2026, 11, 17),
                accepted_at=accepted,
                ingested_at=accepted,
                url=f"https://www.sec.gov/Archives/edgar/data/111/{acc}.txt",
            )
        )
        for seq, (day, shares, price) in enumerate([(16, "1000", "17.00"), (18, "300", "20.35")]):
            s.add(
                InsiderTransactionRow(
                    accession=acc,
                    seq=seq,
                    issuer_cik=111,
                    ticker="ACME",
                    owner_cik=500,
                    owner_name="DOE JANE",
                    is_director=True,
                    is_officer=True,
                    is_ten_pct_owner=False,
                    officer_title="CEO",
                    transaction_date=date(2026, 11, day),
                    code="P",
                    acquired_disposed="A",
                    shares=D(shares),
                    price=D(price),
                    shares_owned_after=None,
                    direct=True,
                    is_10b5_1=False,
                    accepted_at=accepted,
                    ingested_at=accepted,
                )
            )
    requested: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requested.append(request.url.path)
        return httpx.Response(200, text=_submission(acc, xml))

    client = EdgarClient(
        "test-suite research",
        http=httpx.Client(transport=httpx.MockTransport(handler)),
        sleep=lambda _s: None,
    )
    report = EdgarIngestor(client, db).refresh_flags()
    assert report.candidates == 1 and report.insider_rows == 2 and not report.errors
    assert requested == [f"/Archives/edgar/data/111/{acc}.txt"]
    assert _flags(db) == [(0, True, False, False, True), (1, False, False, False, True)]
    again = EdgarIngestor(client, db).refresh_flags()
    assert again.candidates == 0 and len(requested) == 1
    # Rows outside the window are left for a later run.
    with db.session() as s:
        s.execute(update(InsiderTransactionRow).values(footnotes_parsed=False))
    late = EdgarIngestor(client, db).refresh_flags(since=datetime(2026, 11, 20, tzinfo=UTC))
    assert late.candidates == 0


def test_refresh_quarter_flags_matches_rows_by_content_not_position(tmp_path: Path) -> None:
    db = Database(f"sqlite:///{tmp_path / 'feed.sqlite'}")
    accepted = datetime(2026, 11, 18, 23, tzinfo=UTC)
    # Rows stored from the live feed, numbered in XML order (reverse of the data set's SK order).
    feed_rows = [(0, 18, "500", "19.0"), (1, 17, "500", "18.0"), (2, 16, "1000", "17.0")]
    with db.session() as s:
        for seq, day, shares, price in feed_rows:
            s.add(
                InsiderTransactionRow(
                    accession="0000000001-26-000001",
                    seq=seq,
                    issuer_cik=111,
                    ticker="ACME",
                    owner_cik=500,
                    owner_name="DOE JANE",
                    is_director=True,
                    is_officer=False,
                    is_ten_pct_owner=False,
                    officer_title="",
                    transaction_date=date(2026, 11, day),
                    code="P",
                    acquired_disposed="A",
                    shares=D(shares),
                    price=D(price),
                    shares_owned_after=None,
                    direct=True,
                    is_10b5_1=False,
                    accepted_at=accepted,
                    ingested_at=accepted,
                )
            )
    assert refresh_quarter_flags(db, make_zip(tmp_path / "q.zip")) == (3, 2)
    with db.session() as s:
        got = {
            r.transaction_date.day: (r.offering_purchase, r.converted_price)
            for r in s.scalars(select(InsiderTransactionRow))
        }
    assert got == {16: (True, False), 17: (False, True), 18: (False, False)}


def test_refresh_flags_keeps_identical_purchases_apart(tmp_path: Path) -> None:
    acc = "0000000009-26-000010"
    xml = _ownership_xml(
        _tx("2026-11-16", "1000", "17.00", shares_fn="F1") + _tx("2026-11-16", "1000", "17.00"),
        FOOTNOTES,
    )
    db = Database(f"sqlite:///{tmp_path / 'dup.sqlite'}")
    accepted = datetime(2026, 11, 17, 23, 5, tzinfo=UTC)
    with db.session() as s:
        s.add(
            FilingRow(
                accession=acc,
                cik=111,
                ticker="ACME",
                company="ACME CORP",
                form="4",
                items="",
                filed_date=date(2026, 11, 17),
                accepted_at=accepted,
                ingested_at=accepted,
                url=f"https://www.sec.gov/Archives/edgar/data/111/{acc}.txt",
            )
        )
        for seq in (0, 1):
            s.add(
                InsiderTransactionRow(
                    accession=acc,
                    seq=seq,
                    issuer_cik=111,
                    ticker="ACME",
                    owner_cik=500,
                    owner_name="DOE JANE",
                    is_director=True,
                    is_officer=True,
                    is_ten_pct_owner=False,
                    officer_title="CEO",
                    transaction_date=date(2026, 11, 16),
                    code="P",
                    acquired_disposed="A",
                    shares=D("1000"),
                    price=D("17.00"),
                    shares_owned_after=None,
                    direct=True,
                    is_10b5_1=False,
                    accepted_at=accepted,
                    ingested_at=accepted,
                )
            )

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text=_submission(acc, xml))

    client = EdgarClient(
        "test-suite research",
        http=httpx.Client(transport=httpx.MockTransport(handler)),
        sleep=lambda _s: None,
    )
    report = EdgarIngestor(client, db).refresh_flags()
    assert report.insider_rows == 2
    assert _flags(db) == [(0, True, False, False, True), (1, False, False, False, True)]

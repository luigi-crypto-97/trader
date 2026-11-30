"""Form 4 footnote flags: plan purchases, offering purchases and foreign lines are not clusters."""

from __future__ import annotations

import logging
import sqlite3
import time
import zipfile
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal as D
from pathlib import Path

import httpx
import pytest
from sqlalchemy import select

import trader.db as dbmod
from trader.audit import AuditLog
from trader.data.edgar.client import EdgarClient
from trader.data.edgar.datasets import load_quarter
from trader.data.edgar.footnotes import classify_footnotes, footnote_ids
from trader.data.edgar.form4 import parse_ownership_xml
from trader.data.edgar.index import IndexEntry
from trader.data.edgar.ingest import EdgarIngestor
from trader.data.edgar.sgml import parse_submission
from trader.db import Database, InsiderTransactionRow
from trader.marketdata import Bar
from trader.research.insider_study import default_variants
from trader.signals.insider import (
    InsiderClusterParams,
    find_insider_clusters,
    reference_close_from_bars,
    unclassified_purchases,
)

FIX = Path(__file__).parent / "fixtures" / "edgar"
NOW = datetime(2026, 11, 24, 21, tzinfo=UTC)
NO_FOOTNOTE_FILTERS = InsiderClusterParams(
    exclude_plan_purchases=False, exclude_offering_purchases=False, exclude_foreign_securities=False
)


def fixture_xml(name: str) -> str:
    return (FIX / name).read_text(encoding="utf-8")


def submission(xml: str, accession: str, accepted: str = "20261123080000") -> str:
    """Wrap an ownership XML into a minimal EDGAR full-submission text."""
    return (
        f"<SEC-DOCUMENT>{accession}.txt : 20261123\n<SEC-HEADER>{accession}.hdr.sgml : 20261123\n"
        f"<ACCEPTANCE-DATETIME>{accepted}\nACCESSION NUMBER:\t\t{accession}\n"
        "CONFORMED SUBMISSION TYPE:\t4\nFILED AS OF DATE:\t\t20261123\n</SEC-HEADER>\n"
        f"<DOCUMENT>\n<TYPE>4\n<SEQUENCE>1\n<FILENAME>doc.xml\n<TEXT>\n<XML>\n{xml}\n</XML>\n</TEXT>\n"
        "</DOCUMENT>\n</SEC-DOCUMENT>\n"
    )


def store(db: Database, fixture: str, accession: str, ticker: str, accepted: str = "20261123080000") -> None:
    ing = EdgarIngestor(EdgarClient("test-suite research"), db, clock=lambda: NOW)
    sub = parse_submission(submission(fixture_xml(fixture), accession, accepted))
    entry = IndexEntry(cik=1, company="X", form="4", filed=date(2026, 11, 23), path=f"edgar/{accession}.txt")
    own = parse_ownership_xml(fixture_xml(fixture))
    ing.store(sub, entry, {own.issuer_cik: ticker})


def db_at(tmp_path: Path, name: str = "f.sqlite") -> Database:
    return Database(f"sqlite:///{tmp_path / name}")


# --------------------------------------------------------------- classifier


def test_classifier_patterns() -> None:
    assert classify_footnotes(
        ["Shares acquired pursuant to the Issuer's Employee Stock Purchase Plan."]
    ).plan_purchase
    assert classify_footnotes(["Shares acquired through the dividend reinvestment plan."]).plan_purchase
    assert classify_footnotes(
        ["Elected to receive stock in lieu of the quarterly cash retainer."]
    ).plan_purchase
    assert classify_footnotes(
        ["Represents shares purchased from the underwriters in the IPO."]
    ).offering_purchase
    assert classify_footnotes(["The securities were purchased in a private placement."]).offering_purchase
    fx = classify_footnotes(
        ["The price was translated from New Taiwan dollars, NT$1,750, at NT$31.98 to US$1."]
    )
    assert fx.foreign_security and not fx.plan_purchase
    assert classify_footnotes(
        ["Converted into U.S. dollars from Japanese yen at JPY158.66 = US$1.00."]
    ).foreign_security
    # Ordinary open-market wording, USD only: nothing flagged ("S$" inside "US$" is not a currency).
    plain = classify_footnotes(
        ["Weighted average price in US$; shares bought on the open market at $40.50 to $41.50."]
    )
    assert not plain.any
    assert not classify_footnotes(["The exchange rate risk is borne by the reporting person."]).any
    # The home-market line of a foreign issuer, recognised from the security title.
    assert classify_footnotes(
        [], security_title="Common Shares (9999.TW)", foreign_symbol="9999.TW"
    ).foreign_security
    assert not classify_footnotes(
        [], security_title="American Depositary Shares", foreign_symbol="9999.TW"
    ).any
    # Whole token only, and never when the home-market symbol is the US symbol itself.
    assert not classify_footnotes([], security_title="Sapphire Ordinary Shares", foreign_symbol="SAP").any
    assert not classify_footnotes(
        [], security_title="Ordinary Shares (SAP)", foreign_symbol="SAP", us_symbol="SAP"
    ).any
    assert footnote_ids("F2, F1") == ["F2", "F1"] and footnote_ids("") == []


# ------------------------------------------------------------------ parser


def test_parse_plan_purchases_only_from_transaction_footnotes() -> None:
    own = parse_ownership_xml(fixture_xml("form4_plan_purchase.xml"))
    espp, lti, open_market = own.transactions
    assert espp.flags.plan_purchase and lti.flags.plan_purchase
    # Its holdings-after footnote mentions the ESPP but describes other shares: still a real buy.
    assert not open_market.flags.any and open_market.is_open_market_purchase


def test_parse_ipo_purchase() -> None:
    own = parse_ownership_xml(fixture_xml("form4_ipo_purchase.xml"))
    ipo, conversion = own.transactions
    assert ipo.code == "P" and ipo.flags.offering_purchase and not ipo.flags.plan_purchase
    assert conversion.code == "C"
    assert own.primary_owner.is_director  # director by deputization: passes the role filter


def test_parse_foreign_line_vs_ads() -> None:
    line = parse_ownership_xml(fixture_xml("form4_fpi_foreign_line.xml"))
    assert line.foreign_symbol == "9999.TW"
    (tx,) = line.transactions  # the holdings carry the ESPP/LTI footnotes, not the purchase
    assert tx.flags.foreign_security and not tx.flags.plan_purchase
    ads = parse_ownership_xml(fixture_xml("form4_fpi_ads_purchase.xml"))
    (atx,) = ads.transactions
    assert not atx.flags.any and atx.is_open_market_purchase


def test_ingest_stores_flags(tmp_path: Path) -> None:
    db = db_at(tmp_path)
    store(db, "form4_plan_purchase.xml", "0009100001-26-000001", "EXPL")
    store(db, "form4_ipo_purchase.xml", "0009200001-26-000001", "EXBO")
    store(db, "form4_fpi_foreign_line.xml", "0009300001-26-000001", "EXSC")
    with db.session() as s:
        rows = {(r.accession, r.seq): r for r in s.scalars(select(InsiderTransactionRow))}
    plan = [rows[("0009100001-26-000001", i)].plan_purchase for i in range(3)]
    assert plan == [True, True, False]
    assert rows[("0009200001-26-000001", 0)].offering_purchase
    assert rows[("0009300001-26-000001", 0)].foreign_security


# ----------------------------------------------------------------- clusters


def test_foreign_line_does_not_complete_a_cluster(tmp_path: Path) -> None:
    """TSM-style: a director's ADS buy plus an officer's home-market buy (price per ordinary share
    translated from NT$) looked like a two-insider cluster."""
    db = db_at(tmp_path)
    store(db, "form4_fpi_ads_purchase.xml", "0009300002-26-000001", "EXSC", "20261118170000")
    store(db, "form4_fpi_foreign_line.xml", "0009300001-26-000001", "EXSC", "20261120170000")
    assert find_insider_clusters(db, NOW) == []
    (sig,) = find_insider_clusters(db, NOW, NO_FOOTNOTE_FILTERS)  # what the screen did before
    assert sig.ticker == "EXSC"


def test_ipo_allocations_do_not_form_a_cluster(tmp_path: Path) -> None:
    """WWB-style: two VC funds with board seats buy in the IPO."""
    db = db_at(tmp_path)
    store(db, "form4_ipo_purchase.xml", "0009200001-26-000001", "EXBO")
    other_fund = (
        fixture_xml("form4_ipo_purchase.xml")
        .replace("0009200001", "0009200011")
        .replace("0009200002", "0009200012")
        .replace("EXAMPLE VENTURE ADVISORS LLC", "OTHER CAPITAL LP")
    )
    ing = EdgarIngestor(EdgarClient("test-suite research"), db, clock=lambda: NOW)
    entry = IndexEntry(cik=1, company="X", form="4", filed=date(2026, 11, 23), path="edgar/b.txt")
    ing.store(parse_submission(submission(other_fund, "0009200011-26-000001")), entry, {9000002: "EXBO"})
    assert find_insider_clusters(db, NOW) == []
    assert [s.ticker for s in find_insider_clusters(db, NOW, NO_FOOTNOTE_FILTERS)] == ["EXBO"]


def test_plan_purchases_do_not_form_a_cluster(tmp_path: Path) -> None:
    db = db_at(tmp_path)
    store(db, "form4_plan_purchase.xml", "0009100001-26-000001", "EXPL")
    second = fixture_xml("form4_plan_purchase.xml").replace("0009100001", "0009100002")
    ing = EdgarIngestor(EdgarClient("test-suite research"), db, clock=lambda: NOW)
    entry = IndexEntry(cik=1, company="X", form="4", filed=date(2026, 11, 23), path="edgar/c.txt")
    ing.store(parse_submission(submission(second, "0009100002-26-000001")), entry, {9000001: "EXPL"})
    # Each officer still made one genuine 4,000-share buy at $41: a real cluster of 164k USD,
    # but the plan purchases no longer add to it.
    (sig,) = find_insider_clusters(db, NOW)
    assert {e["shares"] for e in sig.evidence} == {"4000"}
    assert "piani per dipendenti" in sig.thesis
    (loose,) = find_insider_clusters(db, NOW, NO_FOOTNOTE_FILTERS)
    assert len(loose.evidence) == 6


def test_price_deviation_check_is_optional_and_point_in_time(tmp_path: Path) -> None:
    db = db_at(tmp_path)
    store(db, "form4_fpi_ads_purchase.xml", "0009300002-26-000001", "EXSC", "20261118170000")
    store(db, "form4_fpi_foreign_line.xml", "0009300001-26-000001", "EXSC", "20261120170000")
    calls: list[tuple[str, date]] = []

    def close(ticker: str, day: date) -> D | None:
        calls.append((ticker, day))
        return D("305")

    checked = InsiderClusterParams(exclude_foreign_securities=False, max_price_deviation=D("0.25"))
    # Without price data the check is inert; with it, $60 per ordinary share vs a $305 ADS is dropped.
    assert [s.ticker for s in find_insider_clusters(db, NOW, checked)] == ["EXSC"]
    assert find_insider_clusters(db, NOW, checked, reference_close=close) == []
    assert ("EXSC", date(2026, 11, 20)) in calls and ("EXSC", date(2026, 11, 18)) in calls
    # A purchase dated on the decision day is checked against the previous close, never today's.
    calls.clear()
    same_day = datetime(2026, 11, 20, 22, tzinfo=UTC)
    find_insider_clusters(db, same_day, checked, reference_close=close)
    assert all(day <= date(2026, 11, 19) for _, day in calls)

    bars = {"EXSC": {date(2026, 11, 17): Bar(date(2026, 11, 17), D("1"), D("1"), D("1"), D("298"), D("1"))}}
    ref = reference_close_from_bars(bars, max_staleness_days=3)
    assert ref("EXSC", date(2026, 11, 18)) == D("298")
    assert ref("EXSC", date(2026, 11, 25)) is None  # too stale
    assert ref("NOPE", date(2026, 11, 18)) is None


# ------------------------------------------------------------- data sets


def test_load_quarter_flags_only_transaction_footnotes(tmp_path: Path) -> None:
    sub = (
        "ACCESSION_NUMBER\tFILING_DATE\tDOCUMENT_TYPE\tISSUERCIK\tISSUERNAME\tISSUERTRADINGSYMBOL\t"
        "AFF10B5ONE\n"
    )
    own = "ACCESSION_NUMBER\tRPTOWNERCIK\tRPTOWNERNAME\tRPTOWNER_RELATIONSHIP\tRPTOWNER_TITLE\n"
    trx = (
        "ACCESSION_NUMBER\tNONDERIV_TRANS_SK\tTRANS_DATE\tTRANS_CODE\tTRANS_SHARES\tTRANS_SHARES_FN\t"
        "TRANS_PRICEPERSHARE\tTRANS_PRICEPERSHARE_FN\tTRANS_ACQUIRED_DISP_CD\tSHRS_OWND_FOLWNG_TRANS\t"
        "SHRS_OWND_FOLWNG_TRANS_FN\tDIRECT_INDIRECT_OWNERSHIP\tNATURE_OF_OWNERSHIP_FN\n"
    )
    acc = "0000000009-26-000001"
    path = tmp_path / "2026q3_form345.zip"
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("SUBMISSION.tsv", sub + f"{acc}\t03-NOV-2026\t4\t0000000999\tEXAMPLE\tEXMP\t0\n")
        zf.writestr("REPORTINGOWNER.tsv", own + f"{acc}\t0000000500\tDOE JANE\tOfficer\tCFO\n")
        zf.writestr(
            "NONDERIV_TRANS.tsv",
            trx
            + f"{acc}\t1\t02-NOV-2026\tP\t100\tF1\t20\t\tA\t1100\tF3\tD\t\n"  # IPO
            + f"{acc}\t2\t02-NOV-2026\tP\t100\t\t20\tF2, F4\tA\t1200\t\tD\t\n"  # NT$ price
            + f"{acc}\t3\t02-NOV-2026\tP\t100\t\t20\t\tA\t1300\tF3\tI\tF5\n",  # genuine
        )
        zf.writestr(
            "FOOTNOTES.tsv",
            "ACCESSION_NUMBER\tFOOTNOTE_ID\tFOOTNOTE_TXT\n"
            f"{acc}\tF1\tReflects shares purchased in the Issuer's initial public offering.\n"
            f"{acc}\tF2\tThe price was translated from New Taiwan dollars at NT$32.5 to US$1.\n"
            f"{acc}\tF3\tIncludes shares acquired under the Employee Stock Purchase Plan.\n"
            f"{acc}\tF4\tWeighted average price.\n"
            f"{acc}\tF5\tBalance reflects dividend reinvestment.\n",
        )
    db = db_at(tmp_path)
    load_quarter(db, path)
    with db.session() as s:
        rows = list(s.scalars(select(InsiderTransactionRow).order_by(InsiderTransactionRow.seq)))
    assert [(r.offering_purchase, r.foreign_security, r.plan_purchase) for r in rows] == [
        (True, False, False),
        (False, True, False),
        (False, False, False),  # holdings-after and ownership-nature footnotes do not count
    ]


# ------------------------------------------------------ migration, reflag


def test_existing_database_gets_the_new_columns(tmp_path: Path) -> None:
    path = tmp_path / "old.sqlite"
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE insider_transactions (id INTEGER PRIMARY KEY, accession VARCHAR(25))")
    con.execute("INSERT INTO insider_transactions (accession) VALUES ('old')")
    con.commit()
    con.close()
    Database(f"sqlite:///{path}")
    Database(f"sqlite:///{path}")  # idempotent
    con = sqlite3.connect(path)
    cols = {r[1] for r in con.execute("PRAGMA table_info(insider_transactions)")}
    assert {"plan_purchase", "offering_purchase", "foreign_security"} <= cols
    rows = con.execute("SELECT plan_purchase, foreign_security FROM insider_transactions").fetchall()
    assert rows == [(None, None)]  # stored before the flags: "not classified", not "no"
    con.close()


def old_schema_with_new_columns(path: Path) -> None:
    con = sqlite3.connect(path)
    con.execute(
        "CREATE TABLE insider_transactions (id INTEGER PRIMARY KEY, accession VARCHAR(25), "
        "plan_purchase BOOLEAN NOT NULL DEFAULT FALSE, offering_purchase BOOLEAN NOT NULL DEFAULT FALSE, "
        "foreign_security BOOLEAN NOT NULL DEFAULT FALSE)"
    )
    con.commit()
    con.close()


def test_migration_tolerates_a_concurrent_process(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Runtime and MCP server start together: the other process adds the column between our
    check and our ALTER. "Duplicate column" must count as done, not stop the startup."""
    path = tmp_path / "race.sqlite"
    old_schema_with_new_columns(path)  # as left by the other process
    real = dbmod._has_column
    stale: set[str] = set()

    def checked_before_the_other_process(engine: object, table: str, column: str) -> bool:
        if column not in stale:
            stale.add(column)
            return False
        return real(engine, table, column)  # type: ignore[arg-type]

    monkeypatch.setattr(dbmod, "_has_column", checked_before_the_other_process)
    with caplog.at_level(logging.CRITICAL, logger="trader.db"):
        Database(f"sqlite:///{path}")
    assert stale == {"plan_purchase", "offering_purchase", "foreign_security"}
    assert not [r for r in caplog.records if r.levelno >= logging.CRITICAL]


def test_failed_migration_does_not_block_startup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    bad = (*dbmod._ADDED_COLUMNS, ("insider_transactions", "broken", "NOT A TYPE (("))
    monkeypatch.setattr(dbmod, "_ADDED_COLUMNS", bad)
    with caplog.at_level(logging.CRITICAL, logger="trader.db"):
        db = Database(f"sqlite:///{tmp_path / 'f.sqlite'}")
    assert any("insider_transactions.broken" in r.getMessage() for r in caplog.records)
    db.kv_set("kill_switch", {"active": True})  # the kill switch still works
    assert db.kv_get("kill_switch") == {"active": True}


def test_reflag_rows_stored_before_the_flags(tmp_path: Path) -> None:
    db = db_at(tmp_path)
    acc = "0009300001-26-000001"
    store(db, "form4_fpi_foreign_line.xml", acc, "EXSC", "20261120170000")
    store(db, "form4_fpi_ads_purchase.xml", "0009300002-26-000001", "EXSC", "20261118170000")
    with db.session() as s:  # as if stored by the previous version
        for r in s.scalars(select(InsiderTransactionRow)):
            r.foreign_security = False
    assert len(find_insider_clusters(db, NOW)) == 1

    texts = {
        f"{acc}.txt": submission(fixture_xml("form4_fpi_foreign_line.xml"), acc),
        "0009300002-26-000001.txt": submission(
            fixture_xml("form4_fpi_ads_purchase.xml"), "0009300002-26-000001"
        ),
    }

    def handler(request: httpx.Request) -> httpx.Response:
        name = request.url.path.rsplit("/", 1)[-1]
        return httpx.Response(200, text=texts[name]) if name in texts else httpx.Response(404)

    client = EdgarClient("test-suite research", http=httpx.Client(transport=httpx.MockTransport(handler)))
    report = EdgarIngestor(client, db, clock=lambda: NOW).reflag_purchases(NOW - timedelta(days=30))
    assert report.filings == 2 and report.rows_checked == 2 and report.rows_flagged == 1
    assert report.unmatched == 0 and not report.errors
    assert find_insider_clusters(db, NOW) == []


def non_insider_dump(path: Path) -> list[str]:
    con = sqlite3.connect(path)
    try:
        return [line for line in con.iterdump() if "insider_transactions" not in line]
    finally:
        con.close()


def copy_row(r: InsiderTransactionRow, **changes: object) -> InsiderTransactionRow:
    cols = {c.name: getattr(r, c.name) for c in InsiderTransactionRow.__table__.columns if c.name != "id"}
    return InsiderTransactionRow(**{**cols, **changes})


def test_reflag_error_paths_and_isolation(tmp_path: Path) -> None:
    path = tmp_path / "ops.sqlite"
    db = Database(f"sqlite:///{path}")
    line, ads, plan = "0009300001-26-000001", "0009300002-26-000001", "0009100001-26-000001"
    store(db, "form4_fpi_foreign_line.xml", line, "EXSC", "20261120170000")
    store(db, "form4_fpi_ads_purchase.xml", ads, "EXSC", "20261118170000")
    store(db, "form4_plan_purchase.xml", plan, "EXPL")
    with db.session() as s:
        rows = list(s.scalars(select(InsiderTransactionRow)))
        for r in rows:
            r.foreign_security = False  # stored by the previous version
            r.plan_purchase = r.accession == ads  # a wrong flag must be cleared, not only set
        ads_row = next(r for r in rows if r.accession == ads)
        s.add(copy_row(ads_row, accession="0000000000-26-000000"))  # no filing row: no URL
        s.add(copy_row(ads_row, seq=9, shares=D("7")))  # matches nothing in the filing
    AuditLog(db).record("test", {"note": "before reflag"}, ts=NOW)
    db.kv_set("kill_switch", {"active": False})
    before = non_insider_dump(path)

    texts = {
        f"{line}.txt": submission(fixture_xml("form4_fpi_foreign_line.xml"), line),
        f"{ads}.txt": submission(fixture_xml("form4_fpi_ads_purchase.xml"), ads),
    }  # the plan filing answers 404

    def handler(request: httpx.Request) -> httpx.Response:
        name = request.url.path.rsplit("/", 1)[-1]
        return httpx.Response(200, text=texts[name]) if name in texts else httpx.Response(404)

    client = EdgarClient("test-suite research", http=httpx.Client(transport=httpx.MockTransport(handler)))
    ing = EdgarIngestor(client, db, clock=lambda: NOW)
    late = ing.reflag_purchases(NOW - timedelta(days=30), deadline=time.monotonic() - 1)
    assert late.deferred == 3 and late.filings == 0 and len(late.errors) == 1  # orphan: no URL
    report = ing.reflag_purchases(NOW - timedelta(days=30))
    assert report.filings == 2 and report.rows_checked == 3 and report.unmatched == 1
    assert report.rows_flagged == 1 and len(report.errors) == 2
    with db.session() as s:
        after = {(r.accession, r.seq): r for r in s.scalars(select(InsiderTransactionRow))}
    assert after[(line, 0)].foreign_security
    assert not after[(ads, 0)].plan_purchase  # cleared
    assert non_insider_dump(path) == before  # audit log, kv, orders, signals untouched
    assert AuditLog(db).verify().ok


def test_study_can_reproduce_results_without_the_footnote_filters(tmp_path: Path) -> None:
    db = db_at(tmp_path)
    store(db, "form4_fpi_ads_purchase.xml", "0009300002-26-000001", "EXSC", "20261118170000")
    store(db, "form4_fpi_foreign_line.xml", "0009300001-26-000001", "EXSC", "20261120170000")
    filtered = {v.name: v.generator(NOW) for v in default_variants(db)}
    legacy = {v.name: v.generator(NOW) for v in default_variants(db, footnote_filters=False)}
    assert all(not sigs for sigs in filtered.values())
    assert [s.ticker for s in legacy["A"]] == ["EXSC"]


# ------------------------------------------------------- review follow-ups


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        # genuine open-market purchases: nothing flagged
        ("Shares purchased in the open market through a self-directed 401(k) brokerage account.", ""),
        ("Purchased in open market transactions after the closing of the Issuer's public offering.", ""),
        ("The reporting person undertakes to provide to Northwest Pipe Company full information.", ""),
        (
            "Bought to satisfy the stock ownership guidelines adopted under the 2020 Equity Incentive Plan.",
            "",
        ),
        ("Includes 412 shares acquired under the Employee Stock Purchase Plan since the last report.", ""),
        ("Ordinary shares, nominal value EUR 0.001 each.", ""),
        # not open-market purchases
        ("Shares purchased under the Non-Employee Director Stock Purchase Plan.", "plan"),
        ("Represents shares acquired through the reinvestment of dividends.", "plan"),
        ("Shares received in lieu of the director's annual cash retainer.", "plan"),
        ("Shares purchased in the subscription offering of the mutual-to-stock conversion.", "offering"),
        ("Purchased pursuant to a Subscription Agreement with the Issuer.", "offering"),
        ("Shares acquired from the Company in a privately negotiated transaction.", "offering"),
        ("The securities were purchased in the PIPE at $4.00 per share.", "offering"),
        # prices not in USD per US-listed share, translated or not
        ("The price per ordinary share is JPY 3,050.", "foreign"),
        ("The price reported in Column 4 is in Canadian dollars.", "foreign"),
        ("Converted from CDN$ at the exchange rate in effect on the transaction date.", "foreign"),
    ],
)
def test_classifier_wordings(text: str, expected: str) -> None:
    flags = classify_footnotes([text])
    got = {
        k
        for k, on in (
            ("plan", flags.plan_purchase),
            ("offering", flags.offering_purchase),
            ("foreign", flags.foreign_security),
        )
        if on
    }
    assert got == ({expected} if expected else set())


TRX_FN = (
    "ACCESSION_NUMBER\tNONDERIV_TRANS_SK\tSECURITY_TITLE\tSECURITY_TITLE_FN\tTRANS_DATE\tTRANS_CODE\t"
    "TRANS_SHARES\tTRANS_SHARES_FN\tTRANS_PRICEPERSHARE\tTRANS_PRICEPERSHARE_FN\tTRANS_ACQUIRED_DISP_CD\t"
    "SHRS_OWND_FOLWNG_TRANS\tSHRS_OWND_FOLWNG_TRANS_FN\tDIRECT_INDIRECT_OWNERSHIP\n"
)


def plan_fixture_zip(path: Path, title_fn: str = "") -> Path:
    """The plan-purchase fixture XML expressed as SEC data set rows."""
    acc = "0009100001-26-000001"
    sub = (
        "ACCESSION_NUMBER\tFILING_DATE\tDOCUMENT_TYPE\tISSUERCIK\tISSUERNAME\tISSUERTRADINGSYMBOL\t"
        "AFF10B5ONE\n"
    )
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr(
            "SUBMISSION.tsv", sub + f"{acc}\t23-NOV-2026\t4\t0009000001\tEXAMPLE PLAN CORP\tEXPL\t0\n"
        )
        zf.writestr(
            "REPORTINGOWNER.tsv",
            "ACCESSION_NUMBER\tRPTOWNERCIK\tRPTOWNERNAME\tRPTOWNER_RELATIONSHIP\tRPTOWNER_TITLE\n"
            f"{acc}\t0009100001\tExample Officer One\tOfficer\tVP\n",
        )
        zf.writestr(
            "NONDERIV_TRANS.tsv",
            TRX_FN
            + f"{acc}\t1\tCommon Shares\t{title_fn}\t20-NOV-2026\tP\t3000\tF1\t40.00\t\tA\t13000\t\tI\n"
            + f"{acc}\t2\tCommon Shares\t{title_fn}\t20-NOV-2026\tP\t2000\t\t40.00\t\tA\t7000\t\tI\n"
            + f"{acc}\t3\tCommon Shares\t{title_fn}\t21-NOV-2026\tP\t4000\t\t41.00\tF3\tA\t24000\tF4\tD\n",
        )
        zf.writestr(
            "FOOTNOTES.tsv",
            "ACCESSION_NUMBER\tFOOTNOTE_ID\tFOOTNOTE_TXT\n"
            f"{acc}\tF1\tCommon Shares purchased and held under the issuer's Employee Stock Purchase Plan.\n"
            f"{acc}\tF3\tWeighted average price; bought on the open market at $40.50 to $41.50.\n"
            f"{acc}\tF4\tIncludes 1,000 shares previously acquired under the Employee Stock Purchase Plan.\n"
            f"{acc}\tF9\tIncludes 1,000 shares acquired under the Employee Stock Purchase Plan.\n",
        )
    return path


def test_xml_and_data_set_paths_agree(tmp_path: Path) -> None:
    """Same purchases, same footnotes: the live parser and the data set loader give the same flags
    (the second XML purchase carries its LTI footnote on the transaction code, which the data set
    has no column for, so it is left out of the data set version)."""
    xml = parse_ownership_xml(fixture_xml("form4_plan_purchase.xml")).transactions
    db = db_at(tmp_path)
    load_quarter(db, plan_fixture_zip(tmp_path / "2026q4_form345.zip"))
    with db.session() as s:
        rows = list(s.scalars(select(InsiderTransactionRow).order_by(InsiderTransactionRow.seq)))
    assert rows[0].plan_purchase == xml[0].flags.plan_purchase is True
    assert rows[2].plan_purchase == xml[2].flags.plan_purchase is False
    assert not rows[1].plan_purchase


def test_holdings_text_on_the_security_title_does_not_flag(tmp_path: Path) -> None:
    db = db_at(tmp_path)
    load_quarter(db, plan_fixture_zip(tmp_path / "2026q4_form345.zip", title_fn="F9"))
    with db.session() as s:
        rows = list(s.scalars(select(InsiderTransactionRow).order_by(InsiderTransactionRow.seq)))
    assert [r.plan_purchase for r in rows] == [True, False, False]


def test_refresh_flags_offline_leaves_feed_rows_alone(tmp_path: Path) -> None:
    db = db_at(tmp_path)
    z = plan_fixture_zip(tmp_path / "2026q4_form345.zip")
    load_quarter(db, z)
    store(db, "form4_ipo_purchase.xml", "0009200001-26-000001", "EXBO")  # from the live feed
    with db.session() as s:
        for r in s.scalars(select(InsiderTransactionRow)):
            r.plan_purchase = r.offering_purchase = r.foreign_security = None
    report = load_quarter(db, z, refresh_flags=True)
    assert report.filings_stored == 0 and report.flags_refreshed == 3 and report.flags_changed == 3
    assert report.flags_unmatched == 0 and report.flags_skipped_feed == 0
    with db.session() as s:
        rows = {(r.accession, r.seq): r for r in s.scalars(select(InsiderTransactionRow))}
    assert [rows[("0009100001-26-000001", i)].plan_purchase for i in range(3)] == [True, False, False]
    assert rows[("0009200001-26-000001", 0)].offering_purchase is None  # left to reflag-insider


def test_unclassified_rows_are_reported_and_not_silently_filtered(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    db = db_at(tmp_path)
    store(db, "form4_fpi_ads_purchase.xml", "0009300002-26-000001", "EXSC", "20261118170000")
    store(db, "form4_fpi_foreign_line.xml", "0009300001-26-000001", "EXSC", "20261120170000")
    with db.session() as s:
        for r in s.scalars(select(InsiderTransactionRow)):
            r.foreign_security = None  # stored by the previous version
    assert unclassified_purchases(db, NOW - timedelta(days=30), NOW) == 2
    with caplog.at_level(logging.WARNING, logger="trader.signals.insider"):
        assert [s.ticker for s in find_insider_clusters(db, NOW)] == ["EXSC"]
    assert any("reflag-insider" in r.getMessage() for r in caplog.records)


def test_reflag_matches_identical_rows_one_to_one(tmp_path: Path) -> None:
    db = db_at(tmp_path)
    acc = "0009300001-26-000001"
    twice = fixture_xml("form4_fpi_foreign_line.xml").replace(
        "</nonDerivativeTable>",
        fixture_xml("form4_fpi_foreign_line.xml")
        .split("<nonDerivativeTransaction>")[1]
        .split("</nonDerivativeTransaction>")[0]
        .join(["<nonDerivativeTransaction>", "</nonDerivativeTransaction></nonDerivativeTable>"]),
    )
    ing = EdgarIngestor(EdgarClient("test-suite research"), db, clock=lambda: NOW)
    entry = IndexEntry(cik=1, company="X", form="4", filed=date(2026, 11, 23), path=f"edgar/{acc}.txt")
    ing.store(parse_submission(submission(twice, acc)), entry, {9000003: "EXSC"})
    with db.session() as s:
        for r in s.scalars(select(InsiderTransactionRow)):
            r.foreign_security = None

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text=submission(twice, acc))

    client = EdgarClient("test-suite research", http=httpx.Client(transport=httpx.MockTransport(handler)))
    report = EdgarIngestor(client, db, clock=lambda: NOW).reflag_purchases(NOW - timedelta(days=30))
    assert report.rows_checked == 2 and report.rows_changed == 2 and report.unmatched == 0


def test_reflag_matches_rows_loaded_from_rounded_data_sets(tmp_path: Path) -> None:
    """The SEC data sets round amounts; reflagging their rows from the XML must still match them,
    and picks up footnotes the data sets have no column for (the LTI note on the transaction code)."""
    db = db_at(tmp_path)
    load_quarter(db, plan_fixture_zip(tmp_path / "2026q4_form345.zip"))
    with db.session() as s:
        for r in s.scalars(select(InsiderTransactionRow)):
            r.plan_purchase = r.offering_purchase = r.foreign_security = None
    acc = "0009100001-26-000001"
    xml = fixture_xml("form4_plan_purchase.xml").replace("<value>41.00</value>", "<value>41.004</value>")

    def handler(request: httpx.Request) -> httpx.Response:
        ok = request.url.path.endswith(f"/{acc}.txt")
        return httpx.Response(200, text=submission(xml, acc)) if ok else httpx.Response(404)

    client = EdgarClient("test-suite research", http=httpx.Client(transport=httpx.MockTransport(handler)))
    report = EdgarIngestor(client, db, clock=lambda: NOW).reflag_purchases(NOW - timedelta(days=30))
    assert report.rows_checked == 3 and report.unmatched == 0 and not report.errors
    with db.session() as s:
        rows = list(s.scalars(select(InsiderTransactionRow).order_by(InsiderTransactionRow.seq)))
    assert [r.plan_purchase for r in rows] == [True, True, False]

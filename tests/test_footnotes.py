"""Form 4 footnote flags: plan purchases, offering purchases and foreign lines are not clusters."""

from __future__ import annotations

import sqlite3
import zipfile
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal as D
from pathlib import Path

import httpx
from sqlalchemy import select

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
from trader.signals.insider import InsiderClusterParams, find_insider_clusters, reference_close_from_bars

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
    assert con.execute("SELECT plan_purchase, foreign_security FROM insider_transactions").fetchall() == [
        (0, 0)
    ]
    con.close()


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


def test_study_can_reproduce_results_without_the_footnote_filters(tmp_path: Path) -> None:
    db = db_at(tmp_path)
    store(db, "form4_fpi_ads_purchase.xml", "0009300002-26-000001", "EXSC", "20261118170000")
    store(db, "form4_fpi_foreign_line.xml", "0009300001-26-000001", "EXSC", "20261120170000")
    filtered = {v.name: v.generator(NOW) for v in default_variants(db)}
    legacy = {v.name: v.generator(NOW) for v in default_variants(db, footnote_filters=False)}
    assert all(not sigs for sigs in filtered.values())
    assert [s.ticker for s in legacy["A"]] == ["EXSC"]

"""Parser for SEC ownership documents (Forms 3/4/5 XML, schema X0609 and earlier)."""

from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, InvalidOperation

# Footnote patterns that mark a purchase coded "P" which is not a discretionary open-market buy.
# They are matched only against the footnotes a transaction references, never the whole filing.
_PLAN = re.compile(
    r"employee stock purchase|\bespp\b|stock purchase plan|dividend reinvestment|\bdrip\b|401\(k\)|\b401k\b"
    r"|savings plan|incentive plan|bonus plan|deferred compensation|automatic investment"
    r"|matching contribution|\b10b5-1\b",
    re.IGNORECASE,
)
_NOT_PLAN = re.compile(r"\bnot\b[^.]{0,60}\b(10b5-1|plan)\b", re.IGNORECASE)
_OFFERING = re.compile(
    r"initial public offering|\bipo\b|public offering|underwritten|private placement|registered direct"
    r"|rights offering|subscription agreement|securities purchase agreement|concurrent placement",
    re.IGNORECASE,
)
_CONVERTED_WORDS = re.compile(
    r"\btranslated\b[^.]{0,80}\b(from|at|into|using)\b|exchange rate|new taiwan dollars?|pounds? sterling"
    r"|swiss francs?|\beuros?\b|\byen\b|\brupees?\b|\brenminbi\b"
    r"|\bconverted\b[^.]{0,40}\bfrom\b[^.]{0,30}\b(dollars?|currency)\b",
    re.IGNORECASE,
)
_CURRENCY_CODES = re.compile(
    r"\b(NT|HK|NZ|S|A|C)\$|\b(RMB|CNY|TWD|HKD|CHF|EUR|GBP|JPY|CAD|AUD|ILS|NIS|SEK|DKK|NOK|INR|BRL|ARS|MXN|KRW|SGD|ZAR)\b"
)
# Parts of a transaction whose footnotes describe holdings rather than the transaction itself
# (e.g. "includes shares acquired under the ESPP"): ignored when classifying the purchase.
_HOLDING_PARTS = frozenset({"postTransactionAmounts", "ownershipNature"})


@dataclass(frozen=True)
class FootnoteFlags:
    """What the footnotes attached to one transaction say about it."""

    plan_purchase: bool = False  # ESPP, dividend reinvestment, 401(k), incentive/bonus plan, 10b5-1
    offering_purchase: bool = False  # IPO, underwritten or registered offering, private placement
    converted_price: bool = False  # price translated from another currency (not USD per listed share)

    @property
    def any(self) -> bool:
        return self.plan_purchase or self.offering_purchase or self.converted_price


def classify_footnotes(texts: Iterable[str]) -> FootnoteFlags:
    joined = " ".join(" ".join(t.split()) for t in texts)
    if not joined:
        return FootnoteFlags()
    plan = bool(_PLAN.search(joined)) and not _NOT_PLAN.search(joined)
    return FootnoteFlags(
        plan_purchase=plan,
        offering_purchase=bool(_OFFERING.search(joined)),
        converted_price=bool(_CONVERTED_WORDS.search(joined) or _CURRENCY_CODES.search(joined)),
    )


class OwnershipParseError(ValueError):
    pass


@dataclass(frozen=True)
class Owner:
    cik: int
    name: str
    is_director: bool
    is_officer: bool
    is_ten_pct_owner: bool
    officer_title: str


@dataclass(frozen=True)
class InsiderTransaction:
    seq: int
    security_title: str
    transaction_date: date
    code: str
    acquired_disposed: str
    shares: Decimal
    price: Decimal | None
    shares_owned_after: Decimal | None
    direct: bool
    flags: FootnoteFlags = FootnoteFlags()

    @property
    def value(self) -> Decimal:
        return self.shares * self.price if self.price is not None else Decimal("0")

    @property
    def is_open_market_purchase(self) -> bool:
        return (
            self.code == "P" and self.acquired_disposed == "A" and self.price is not None and self.price > 0
        )


@dataclass(frozen=True)
class OwnershipDocument:
    document_type: str
    issuer_cik: int
    issuer_name: str
    ticker: str
    owners: tuple[Owner, ...]
    transactions: tuple[InsiderTransaction, ...]
    is_10b5_1: bool

    @property
    def primary_owner(self) -> Owner:
        """Joint filings report one economic transaction for several owners: attribute it once,
        preferring an officer/director over entities."""
        insiders = [o for o in self.owners if o.is_officer or o.is_director]
        return insiders[0] if insiders else self.owners[0]


def _text(node: ET.Element | None, path: str) -> str:
    if node is None:
        return ""
    found = node.find(path)
    return (found.text or "").strip() if found is not None else ""


def _flag(node: ET.Element | None, path: str) -> bool:
    return _text(node, path).lower() in {"1", "true"}


def _decimal(raw: str) -> Decimal | None:
    if not raw:
        return None
    try:
        return Decimal(raw.replace(",", ""))
    except InvalidOperation:
        return None


def parse_ownership_xml(xml: str) -> OwnershipDocument:
    try:
        root = ET.fromstring(xml.strip())
    except ET.ParseError as exc:
        raise OwnershipParseError(f"invalid XML: {exc}") from exc
    if root.tag != "ownershipDocument":
        raise OwnershipParseError(f"unexpected root element {root.tag}")

    issuer = root.find("issuer")
    issuer_cik_raw = _text(issuer, "issuerCik")
    if not issuer_cik_raw.isdigit():
        raise OwnershipParseError("missing issuer CIK")

    owners = []
    for ro in root.findall("reportingOwner"):
        rel = ro.find("reportingOwnerRelationship")
        cik_raw = _text(ro, "reportingOwnerId/rptOwnerCik")
        owners.append(
            Owner(
                cik=int(cik_raw) if cik_raw.isdigit() else 0,
                name=_text(ro, "reportingOwnerId/rptOwnerName"),
                is_director=_flag(rel, "isDirector"),
                is_officer=_flag(rel, "isOfficer"),
                is_ten_pct_owner=_flag(rel, "isTenPercentOwner"),
                officer_title=_text(rel, "officerTitle"),
            )
        )
    if not owners:
        raise OwnershipParseError("no reporting owner")

    footnotes = {
        fn.get("id", ""): "".join(fn.itertext()) for fn in root.findall("footnotes/footnote") if fn.get("id")
    }
    transactions = []
    for seq, tx in enumerate(root.findall("nonDerivativeTable/nonDerivativeTransaction")):
        shares = _decimal(_text(tx, "transactionAmounts/transactionShares/value"))
        tx_date = _text(tx, "transactionDate/value")[:10]
        if shares is None or not tx_date:
            continue
        transactions.append(
            InsiderTransaction(
                seq=seq,
                security_title=_text(tx, "securityTitle/value"),
                transaction_date=date.fromisoformat(tx_date),
                code=_text(tx, "transactionCoding/transactionCode"),
                acquired_disposed=_text(tx, "transactionAmounts/transactionAcquiredDisposedCode/value"),
                shares=shares,
                price=_decimal(_text(tx, "transactionAmounts/transactionPricePerShare/value")),
                shares_owned_after=_decimal(
                    _text(tx, "postTransactionAmounts/sharesOwnedFollowingTransaction/value")
                ),
                direct=_text(tx, "ownershipNature/directOrIndirectOwnership/value") != "I",
                flags=classify_footnotes(
                    footnotes.get(ref.get("id", ""), "")
                    for part in tx
                    if part.tag not in _HOLDING_PARTS
                    for ref in part.iter("footnoteId")
                ),
            )
        )

    return OwnershipDocument(
        document_type=_text(root, "documentType"),
        issuer_cik=int(issuer_cik_raw),
        issuer_name=_text(issuer, "issuerName"),
        ticker=_text(issuer, "issuerTradingSymbol").upper(),
        owners=tuple(owners),
        transactions=tuple(transactions),
        is_10b5_1=_flag(root, "aff10b5One"),
    )

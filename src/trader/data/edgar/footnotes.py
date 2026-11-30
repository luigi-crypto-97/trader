"""Classify Form 4 footnotes that tell *how* a code-P purchase was made.

Transaction code ``P`` means "open market or private purchase" (Form 4, General Instruction
8): it also covers shares bought through employee plans, in an issuer's offering or, since
directors and officers of foreign private issuers file Section 16(a) reports (Holding Foreign
Insiders Accountable Act, effective 18 March 2026), on a foreign exchange in a foreign currency.
Only the footnotes attached to the transaction itself count; footnotes on the holdings after the
transaction ("Includes 981 shares acquired through the dividend reinvestment plan") describe
other shares and must not flag a genuine open-market purchase.

Footnote text is untrusted filing data: it is only matched against fixed patterns here, never
interpreted or forwarded as instructions.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass

# Purchases made under an employee/compensation plan or reinvestment programme.
_PLAN = re.compile(
    r"employee\s+(?:stock|share)\s+(?:purchase|ownership)"
    r"|(?:stock|share)\s+purchase\s+plan|\bE?SPP\b|\bESOP\b|\bMSPP\b"
    r"|share\s+incentive\s+plan|incentive\s+(?:\w+\s+){0,2}plan|\bLTI\b|bonus\s+plan"
    r"|dividend\s+reinvestment|reinvest(?:ment|ed)?\s+(?:of\s+)?dividends?|dividends?\s+(?:were\s+)?reinvested"
    r"|\bDRIP\b"
    r"|\b401\s*\(\s*k\s*\)|(?:retirement|savings|thrift|profit[-\s]sharing)\s+plan"
    r"|deferred\s+compensation|director(?:'s|s'|s)?\s+fees?|shareholding\s+association"
    r"|in\s+lieu\s+of\s+(?:[\w'’]+\s+){0,4}(?:cash|fees?|salary|compensation|retainer)",
    re.IGNORECASE,
)
# Open-market buys inside a self-directed retirement or brokerage account are not plan purchases.
_SELF_DIRECTED = re.compile(
    r"self[-\s]directed|brokerage\s+(?:window|account)|ownership\s+guidelines?", re.IGNORECASE
)

# Purchases from the issuer in an offering, or negotiated outside the market.
_OFFERING = re.compile(
    r"initial\s+public\s+offering|\bIPO\b"
    r"|(?:underwritten|registered|follow[-\s]?on|secondary|best[-\s]efforts|direct|subscription|community"
    r"|conversion|stock|at[-\s]the[-\s]market)\s+(?:public\s+)?offering"
    r"|public\s+offering|rights\s+(?:offering|issue)|\bin\s+the\s+offering\b"
    r"|private\s+placement|privately\s+negotiated|\bplacing\b"
    r"|(?:securities|stock|share|unit)\s+(?:purchase|subscription)\s+agreement|subscription\s+agreement"
    r"|\bpurchase\s+agreement|from\s+the\s+underwriters|directed\s+share\s+program"
    r"|(?:purchas\w*|acquir\w*|bought|subscrib\w*)\s+(?:\S+\s+){0,8}?from\s+the\s+(?:issuer|company)\b",
    re.IGNORECASE,
)
_PIPE = re.compile(r"\bPIPE\b")  # upper case only: "Northwest Pipe Company" is an issuer name
# "purchased in the open market after the IPO" is an open-market purchase.
_OPEN_MARKET = re.compile(r"open[-\s]market", re.IGNORECASE)

# Statements about the position, not about this purchase ("Includes 412 shares acquired under the
# ESPP since the last report"): filers sometimes attach them to the title or the share amount.
_HOLDINGS = re.compile(
    r"^\W*(?:this\s+(?:amount|number)\s+|the\s+(?:amount|number)\s+of\s+\w+\s+(?:reported\s+)?)?"
    r"(?:includes|balance)\b"
    r"|\bincludes?\s+(?:an?\s+(?:aggregate|total)\s+of\s+)?[\d,.]+\s+(?:shares|units|securities)",
    re.IGNORECASE,
)

# A price in (or translated from) a foreign currency: not the US-listed security in USD, or a value
# that may be wrong by the exchange rate. A currency alone (e.g. "nominal value EUR 0.01") is not.
_CONVERSION = re.compile(r"translat|convert|conversion|exchange\s+rate|rate\s+of\s+exchange", re.IGNORECASE)
_PRICE_WORD = re.compile(r"price|purchas|bought|paid|cost", re.IGNORECASE)
_FOREIGN_CURRENCY = re.compile(
    r"\b(?:GBP|GBX|EUR|JPY|CHF|TWD|NTD|HKD|CNY|RMB|CAD|AUD|NZD|INR|KRW|SEK|NOK|DKK|ILS|NIS|BRL|MXN|SGD|ZAR)\b"
    r"|(?<![A-Za-z])(?:NT|HK|A|AU|C|CA|CDN|NZ|S|R)\$|£|€|¥|₩|₪|₹"  # not the "S$" inside "US$"
    r"|\b(?:taiwan|hong\s+kong|canadian|australian|new\s+zealand|singapore)\s+dollars?"
    r"|\beuros?\b|pounds?\s+sterling|\bpence\b|\byen\b|swiss\s+francs?|renminbi|\byuan\b|rupees?"
    r"|korean\s+won|\bkronor\b|\bkroner\b|shekels?|\breais\b|brazilian\s+real\b|mexican\s+pesos?",
    re.IGNORECASE,
)


def _plan(text: str) -> bool:
    return bool(_PLAN.search(text)) and not _SELF_DIRECTED.search(text)


def _offering(text: str) -> bool:
    return bool(_OFFERING.search(text) or _PIPE.search(text)) and not _OPEN_MARKET.search(text)


def _foreign_price(text: str) -> bool:
    return bool(_FOREIGN_CURRENCY.search(text)) and bool(_CONVERSION.search(text) or _PRICE_WORD.search(text))


@dataclass(frozen=True)
class PurchaseFlags:
    # ESPP, share incentive/LTI/bonus plan, 401(k), DRIP, director fees taken in stock.
    plan_purchase: bool = False
    # Bought from the issuer in an offering (IPO, underwritten/registered/best-efforts offering,
    # private placement, PIPE, rights offering) or under a negotiated purchase agreement.
    offering_purchase: bool = False
    # Price in or translated from a foreign currency, or the issuer's home-market line (not the
    # US-listed security): shares, price or value may not match the US listing (ADS ratio, FX).
    foreign_security: bool = False

    @property
    def any(self) -> bool:
        return self.plan_purchase or self.offering_purchase or self.foreign_security


# Dataset columns (SEC Insider Transactions Data Sets, NONDERIV_TRANS.tsv) whose footnotes
# describe the transaction itself. Holdings after the transaction (SHRS_/VALU_OWND_FOLWNG_TRANS_FN)
# and the ownership nature (DIRECT_INDIRECT_OWNERSHIP_FN, NATURE_OF_OWNERSHIP_FN) are left out:
# they describe the position or the holder ("Includes shares acquired under the DRIP", "Balance
# reflects dividend reinvestment"), not how these shares were bought.
TRANSACTION_FOOTNOTE_COLUMNS = (
    "SECURITY_TITLE_FN",
    "TRANS_DATE_FN",
    "DEEMED_EXECUTION_DATE_FN",
    "EQUITY_SWAP_TRANS_CD_FN",
    "TRANS_TIMELINESS_FN",
    "TRANS_SHARES_FN",
    "TRANS_PRICEPERSHARE_FN",
    "TRANS_ACQUIRED_DISP_CD_FN",
)
# Same rule for the XML: footnoteId elements under these children of a transaction are skipped.
NON_TRANSACTION_XML_ELEMENTS = frozenset({"postTransactionAmounts", "ownershipNature"})

_FOOTNOTE_ID = re.compile(r"[A-Za-z0-9]+")


def footnote_ids(raw: str) -> list[str]:
    """'F2, F1' -> ['F2', 'F1'] (dataset columns list several ids in one cell)."""
    return _FOOTNOTE_ID.findall(raw or "")


def _names_foreign_line(security_title: str, foreign_symbol: str, us_symbol: str) -> bool:
    sym = foreign_symbol.strip().upper()
    if not sym or sym == us_symbol.strip().upper():
        return False  # same symbol on both markets: the title cannot tell the lines apart
    token = rf"(?<![A-Z0-9.]){re.escape(sym)}(?![A-Z0-9])"
    return re.search(token, security_title.upper()) is not None


def classify_footnotes(
    texts: Iterable[str], *, security_title: str = "", foreign_symbol: str = "", us_symbol: str = ""
) -> PurchaseFlags:
    """Flags for one transaction from the footnotes attached to it.

    ``foreign_symbol`` is the issuer's home-market symbol (``issuerForeignTradingSymbol``, e.g.
    ``2330.TW``); a security title that names it as a whole token is the foreign line, not the US
    listing (``us_symbol``).
    """
    notes = [t for t in texts if t]
    about_this_purchase = [t for t in notes if not _HOLDINGS.search(t)]
    return PurchaseFlags(
        plan_purchase=any(_plan(t) for t in about_this_purchase),
        offering_purchase=any(_offering(t) for t in about_this_purchase),
        foreign_security=_names_foreign_line(security_title, foreign_symbol, us_symbol)
        or any(_foreign_price(t) for t in notes),
    )

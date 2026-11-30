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
    r"|\bE?SPP\b|\bESOP\b"
    r"|share\s+incentive\s+plan"
    r"|incentive\s+(?:\w+\s+){0,2}plan"
    r"|\bLTI\b|bonus\s+plan"
    r"|dividend\s+reinvestment|\bDRIP\b"
    r"|\b401\s*\(\s*k\s*\)"
    r"|(?:retirement|savings|thrift)\s+plan"
    r"|deferred\s+compensation"
    r"|in\s+lieu\s+of\s+(?:\w+\s+){0,3}(?:cash|fees?|salary|compensation|retainer)",
    re.IGNORECASE,
)

# Purchases from the issuer in an offering rather than on the open market.
_OFFERING = re.compile(
    r"initial\s+public\s+offering|\bIPO\b"
    r"|(?:underwritten|registered|follow[-\s]?on|secondary|best[-\s]efforts|direct)\s+"
    r"(?:public\s+)?offering"
    r"|public\s+offering|rights\s+offering"
    r"|private\s+placement|\bPIPE\b"
    r"|(?:securities|stock|share|subscription)\s+(?:purchase|subscription)\s+agreement"
    r"|from\s+the\s+underwriters"
    r"|directly\s+from\s+the\s+(?:issuer|company)",
    re.IGNORECASE,
)

# A price translated from a foreign currency: the trade was not in the US-listed security in USD.
_CONVERSION = re.compile(r"translat|convert|conversion|exchange\s+rate|rate\s+of\s+exchange", re.IGNORECASE)
_FOREIGN_CURRENCY = re.compile(
    r"\b(?:GBP|EUR|JPY|CHF|TWD|NTD|HKD|CNY|RMB|CAD|AUD|INR|KRW|SEK|NOK|DKK|ILS|NIS|BRL|MXN|SGD|ZAR)\b"
    r"|(?<![A-Za-z])(?:NT|HK|A|C|S|R)\$|£|€|¥|₩|₪|₹"  # not the "S$" inside "US$"
    r"|\b(?:new\s+taiwan|hong\s+kong|canadian|australian|singapore)\s+dollars?"
    r"|\beuros?\b|pounds?\s+sterling|\byen\b|swiss\s+francs?|renminbi|\byuan\b|rupees?"
    r"|korean\s+won|\bkronor\b|\bkroner\b|shekels?|\breais\b|mexican\s+pesos?",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class PurchaseFlags:
    # ESPP, share incentive/LTI/bonus plan, 401(k), DRIP, director fees taken in stock.
    plan_purchase: bool = False
    # Bought from the issuer in an offering (IPO, underwritten/registered/best-efforts offering,
    # private placement, PIPE, rights offering) or under a negotiated purchase agreement.
    offering_purchase: bool = False
    # Price translated from a foreign currency, or the issuer's home-market line (not the
    # US-listed security): shares and price are not comparable with the US listing (e.g. ADS ratio).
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
    joined = [t for t in texts if t]
    foreign_line = _names_foreign_line(security_title, foreign_symbol, us_symbol)
    return PurchaseFlags(
        plan_purchase=any(_PLAN.search(t) for t in joined),
        offering_purchase=any(_OFFERING.search(t) for t in joined),
        foreign_security=foreign_line
        or any(_CONVERSION.search(t) and _FOREIGN_CURRENCY.search(t) for t in joined),
    )

"""Interactive Brokers adapter (via ``ib_async``) for IB Gateway / TWS.

Ports: IB Gateway paper 4002, live 4001; TWS paper 7497, live 7496. Run the gateway on the same
host (or a private network) and keep the API in read-write mode only where orders are intended.

Notes verified against the ib_async data model; behaviour against a live gateway must be validated
on the PAPER account before any real-money use:
* Settled cash comes from the ``SettledCash`` account value (USD row, else BASE row if the base
  currency is USD); when absent the adapter falls back to the lower of TotalCashValue and
  AvailableFunds in USD (conservative).
* Executions are imported only once IBKR has sent their commission report, so the tax ledger
  never sees a fill with a missing commission; the pipeline re-polls with a look-back window.
* Share classes: SEC tickers use '-', IBKR uses a space (BRK-B <-> "BRK B").
"""

from __future__ import annotations

import logging
import math
import time
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any

from trader.broker.base import BrokerError
from trader.domain import (
    AccountSnapshot,
    Fill,
    OrderRequest,
    OrderResult,
    OrderStatus,
    OrderType,
    Position,
    Quote,
    Side,
)

log = logging.getLogger(__name__)

DELAYED_DATA_TYPES = frozenset({3, 4})  # 3 delayed, 4 delayed-frozen (IBKR API)
DELAYED_DATA_LAG = timedelta(minutes=15)
PAPER_ACCOUNT_PREFIX = "DU"  # IBKR paper trading accounts
FALLBACK_TIMEOUT = 10.0  # seconds per account fallback request
FALLBACK_RETRY = 60.0  # seconds between fallback attempts

UNSET_DOUBLE = 1.7976931348623157e308
_STATUS = {
    "Filled": OrderStatus.FILLED,
    "Cancelled": OrderStatus.CANCELLED,
    "ApiCancelled": OrderStatus.CANCELLED,
    "Inactive": OrderStatus.REJECTED,
}


def to_ib_symbol(ticker: str) -> str:
    return ticker.upper().replace("-", " ")


def from_ib_symbol(symbol: str) -> str:
    return symbol.upper().replace(" ", "-")


def _num(x: Any) -> Decimal | None:
    if x is None:
        return None
    try:
        f = float(x)
    except (TypeError, ValueError):
        return None
    if math.isnan(f) or math.isinf(f) or f <= 0 or f >= UNSET_DOUBLE:
        return None
    return Decimal(str(x))


def _commission(x: Any) -> Decimal | None:
    """Commission may legitimately be 0; NaN / UNSET_DOUBLE mean 'not reported yet'."""
    if x is None:
        return None
    try:
        f = float(x)
    except (TypeError, ValueError):
        return None
    if math.isnan(f) or math.isinf(f) or abs(f) >= UNSET_DOUBLE:
        return None
    return abs(Decimal(str(x)))


class IbkrBroker:
    name = "ibkr"

    def __init__(
        self,
        ib: Any,
        *,
        account: str | None = None,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        settle_wait: float = 1.0,
    ) -> None:
        self.ib = ib
        self.account_id = account or ""
        self.clock = clock
        self.settle_wait = settle_wait
        self._fallback_at = -FALLBACK_RETRY
        self.adv_fallback: Callable[[str], Decimal | None] | None = None
        # Set by the runtime only on verified paper-only sessions: USD per unit of a currency.
        self.paper_usd_per: Callable[[str], Decimal | None] | None = None
        self._contracts: dict[str, Any] = {}
        self._adv: dict[tuple[str, date], Decimal | None] = {}

    @classmethod
    def connect(
        cls, host: str, port: int, client_id: int, account: str | None, market_data_type: int = 1
    ) -> IbkrBroker:
        try:
            from ib_async import IB
        except ImportError as exc:  # pragma: no cover - optional dependency
            # Configuration problem, not a connection one: not retried at start-up.
            raise RuntimeError("ib_async not installed: uv sync --extra ibkr") from exc
        ib = IB()
        ib.connect(host, port, clientId=client_id, account=account or "", timeout=15)
        ib.reqMarketDataType(market_data_type)
        return cls(ib, account=account)

    def _require_connection(self) -> None:
        """A disconnected ib_async client reports empty trades/positions; never mistake that for
        'no orders' or 'flat account'."""
        if not self.ib.isConnected():
            raise BrokerError("IB Gateway not connected")

    def close(self) -> None:
        if self.ib.isConnected():
            self.ib.disconnect()

    # ------------------------------------------------------------- contracts
    def _contract(self, ticker: str) -> Any:
        key = ticker.upper()
        if key not in self._contracts:
            from ib_async import Stock

            qualified = self.ib.qualifyContracts(Stock(to_ib_symbol(key), "SMART", "USD"))
            if not qualified or qualified[0] is None:
                raise BrokerError(f"cannot qualify contract for {key}")
            self._contracts[key] = qualified[0]
        return self._contracts[key]

    # --------------------------------------------------------------- account
    @staticmethod
    def _collect(values: Any, account: str = "") -> dict[tuple[str, str], Decimal]:
        """(tag, currency) -> value. With ``account`` only that account's rows are kept: aggregate
        ("All") or other accounts' rows never leak into the balance."""
        out: dict[tuple[str, str], Decimal] = {}
        for v in values or []:
            if account and getattr(v, "account", None) != account:
                continue
            try:
                out[(v.tag, v.currency)] = Decimal(str(v.value))
            except (ArithmeticError, ValueError):
                continue
        return out

    def _resolved_account(self) -> str:
        """The configured account, or the only managed one; empty when it is ambiguous."""
        if self.account_id:
            return self.account_id
        managed: list[str] = list(getattr(self.ib, "managedAccounts", list)())
        return managed[0] if len(managed) == 1 else ""

    def _bounded(self, call: Callable[[], Any]) -> Any:
        """Run a blocking ib_async request with a time limit (RequestTimeout 0 means no limit)."""
        previous = getattr(self.ib, "RequestTimeout", 0)
        try:
            self.ib.RequestTimeout = FALLBACK_TIMEOUT
            return call()
        finally:
            self.ib.RequestTimeout = previous

    def _account_values(self) -> dict[tuple[str, str], Decimal]:
        """Account values. If the start-up download did not arrive (it can time out on paper
        accounts), ask again for account updates and, failing that, for the account summary, both
        with a time limit and at most once every FALLBACK_RETRY seconds. Only an unambiguous
        account is queried: with several managed accounts and none configured, nothing is guessed."""
        cash_tags = ("TotalCashValue", "CashBalance", "SettledCash")
        account = self._resolved_account()
        if not account and len(self.managed_accounts()) > 1:
            log.warning("several IBKR accounts and none configured: set TRADER_IBKR_ACCOUNT")
            return {}  # never mix the balances of different accounts
        out = self._collect(self.ib.accountValues(account or self.account_id), account)
        if any(tag in cash_tags for tag, _ in out) or not account:
            if not account and not out:
                log.warning("several IBKR accounts and none configured: set TRADER_IBKR_ACCOUNT")
            return out
        now = time.monotonic()
        if now - self._fallback_at < FALLBACK_RETRY:
            return out
        self._fallback_at = now
        if hasattr(self.ib, "reqAccountUpdates"):
            try:
                self._bounded(lambda: self.ib.reqAccountUpdates(account))
            except Exception as exc:  # depends on the gateway
                log.warning("account updates for %s failed: %s", account, type(exc).__name__)
            out = self._collect(self.ib.accountValues(account), account)
            if any(tag in cash_tags for tag, _ in out):
                return out
        if hasattr(self.ib, "accountSummary"):
            try:
                out.update(self._collect(self._bounded(lambda: self.ib.accountSummary(account)), account))
            except Exception as exc:  # depends on the gateway
                log.warning("account summary for %s failed: %s", account, type(exc).__name__)
        if not any(tag in cash_tags for tag, _ in out):
            log.warning("IBKR sent no cash values for account %s", account)
        return out

    def managed_accounts(self) -> list[str]:
        return list(getattr(self.ib, "managedAccounts", list)())

    def cash_by_currency(self) -> dict[str, Decimal]:
        """Cash balance per currency (diagnostics: the system trades only with USD cash)."""
        self._require_connection()
        return self._cash_per_currency(self._account_values())

    @staticmethod
    def _cash_per_currency(vals: dict[tuple[str, str], Decimal]) -> dict[str, Decimal]:
        cash = {cur: val for (tag, cur), val in vals.items() if tag == "CashBalance" and cur != "BASE"}
        if not cash:  # some sessions only send totals, in the base currency
            cash = {cur: val for (tag, cur), val in vals.items() if tag == "TotalCashValue" and cur != "BASE"}
        return cash

    def _paper_cash_in_usd(self, vals: dict[tuple[str, str], Decimal]) -> Decimal:
        """Paper accounts only: all cash valued in USD at the reference rate (IBKR does not let a
        paper account convert currencies). A currency without a rate is left out (conservative)."""
        total = Decimal("0")
        for cur, amount in self._cash_per_currency(vals).items():
            rate = self._usd_rate(cur)
            if rate is None:
                if amount < 0:
                    log.warning("negative %s balance without a USD rate: no cash counted", cur)
                    return Decimal("0")  # a debt we cannot value: never overstate cash
                log.warning("no USD rate for %s: its cash is not counted", cur)
                continue
            total += amount * rate
        return total.quantize(Decimal("0.01"))

    def _usd_rate(self, currency: str) -> Decimal | None:
        """USD per unit of ``currency``; None when unknown. Never raises: the account snapshot
        (and therefore exits) must not depend on the rate service being reachable."""
        if currency == "USD":
            return Decimal("1")
        if self.paper_usd_per is None:
            return None
        try:
            rate = self.paper_usd_per(currency)
        except Exception as exc:
            log.warning("USD rate for %s unavailable: %s", currency, type(exc).__name__)
            return None
        return rate if rate is not None and rate > 0 else None

    @staticmethod
    def _base_currency(vals: dict[tuple[str, str], Decimal]) -> str | None:
        for tag, cur in vals:
            if tag == "NetLiquidation" and cur not in ("BASE", ""):
                return cur
        return None

    def account(self) -> AccountSnapshot:
        self._require_connection()
        vals = self._account_values()
        if self.paper_usd_per is not None:
            paper_cash = max(self._paper_cash_in_usd(vals), Decimal("0"))
            settled_paper = paper_cash
            base = self._base_currency(vals)
            settled_base = vals.get(("SettledCash", base)) if base else None
            if settled_base is None:
                settled_base = vals.get(("SettledCash", "BASE"))
            rate = self._usd_rate(base) if base else None
            if settled_base is not None and rate is not None:
                settled_paper = min(
                    paper_cash, max(settled_base * rate, Decimal("0")).quantize(Decimal("0.01"))
                )
            return AccountSnapshot(
                ts=self.clock(),
                settled_cash=settled_paper,
                unsettled_cash=paper_cash - settled_paper,
                positions=self._positions(),
            )
        total_usd = vals.get(("TotalCashValue", "USD"), Decimal("0"))
        settled = vals.get(("SettledCash", "USD"))
        if settled is None and vals.get(("TotalCashValue", "BASE")) == total_usd:
            settled = vals.get(("SettledCash", "BASE"))
        if settled is None:
            avail = vals.get(("AvailableFunds", "USD"))
            settled = min(total_usd, avail) if avail is not None else total_usd
        settled = max(settled, Decimal("0"))
        return AccountSnapshot(
            ts=self.clock(),
            settled_cash=settled,
            unsettled_cash=max(total_usd - settled, Decimal("0")),
            positions=self._positions(),
        )

    def _positions(self) -> dict[str, Position]:
        positions: dict[str, Position] = {}
        for item in self.ib.portfolio(self.account_id):
            c = item.contract
            if getattr(c, "secType", "STK") != "STK" or getattr(c, "currency", "USD") != "USD":
                continue
            qty = Decimal(str(item.position))
            if qty == 0:
                continue
            ticker = from_ib_symbol(c.symbol)
            positions[ticker] = Position(
                ticker=ticker,
                qty=qty,
                avg_cost=Decimal(str(item.averageCost)),
                market_price=_num(item.marketPrice),
            )
        return positions

    # ----------------------------------------------------------- market data
    def _average_dollar_volume(self, ticker: str, contract: Any) -> Decimal | None:
        """20-30 session average dollar volume from IBKR daily bars; when IBKR serves no history
        (no market data subscription), from ``adv_fallback`` (e.g. the Massive price cache)."""
        key = (ticker, self.clock().date())
        if key not in self._adv:
            try:
                bars = self.ib.reqHistoricalData(
                    contract,
                    endDateTime="",
                    durationStr="30 D",
                    barSizeSetting="1 day",
                    whatToShow="TRADES",
                    useRTH=True,
                    formatDate=2,
                )
            except Exception as exc:  # no permission, pacing: use the fallback
                log.warning("historical data for %s unavailable: %s", ticker, type(exc).__name__)
                bars = []
            values = [
                Decimal(str(b.close)) * Decimal(str(b.volume)) for b in bars or [] if b.volume and b.close
            ]
            adv = (sum(values, Decimal("0")) / len(values)) if values else None
            if adv is None and self.adv_fallback is not None:
                adv = self.adv_fallback(ticker)
            self._adv[key] = adv
        return self._adv[key]

    def trading_account(self) -> str:
        return self._resolved_account()

    def is_paper_only(self) -> bool:
        """True only if every account this gateway session manages is a paper account and the
        account the system trades is one of them (a configured id is never trusted on its own)."""
        managed = self.managed_accounts()
        account = self._resolved_account()
        return bool(managed) and account in managed and all(is_paper_account(a) for a in managed)

    def use_delayed_data(self) -> None:
        """Ask for delayed data where no subscription exists (real-time is still sent when there is)."""
        self.ib.reqMarketDataType(3)

    def quote(self, ticker: str) -> Quote | None:
        self._require_connection()
        try:
            contract = self._contract(ticker)
        except BrokerError as exc:
            log.warning("%s", exc)
            return None
        tickers = self.ib.reqTickers(contract)
        if not tickers:
            return None
        t = tickers[0]
        ts = t.time if isinstance(t.time, datetime) and t.time.tzinfo else self.clock()
        delayed = getattr(t, "marketDataType", 1) in DELAYED_DATA_TYPES
        if delayed:
            # Without a real-time subscription IBKR sends US quotes 15 minutes late: date them
            # honestly and flag them; the risk engine refuses entries on delayed data.
            ts -= DELAYED_DATA_LAG
        bid, ask, last = _num(t.bid), _num(t.ask), _num(t.last) or _num(t.close)
        if bid is None and ask is None and last is None:
            return None
        return Quote(
            ticker=ticker.upper(),
            ts=ts.astimezone(UTC),
            bid=bid,
            ask=ask,
            last=last,
            avg_daily_dollar_volume=self._average_dollar_volume(ticker.upper(), contract),
            delayed=delayed,
        )

    # ---------------------------------------------------------------- orders
    def _find_trade(self, client_order_id: str) -> Any | None:
        for trade in self.ib.trades():
            if getattr(trade.order, "orderRef", "") == client_order_id:
                return trade
        return None

    def _result(self, client_order_id: str, trade: Any, message: str = "") -> OrderResult:
        st = trade.orderStatus
        filled = Decimal(str(st.filled or 0))
        status = _STATUS.get(st.status)
        if status is None:
            status = OrderStatus.PARTIALLY_FILLED if filled > 0 else OrderStatus.OPEN
        commission = Decimal("0")
        for f in getattr(trade, "fills", []) or []:
            c = _commission(getattr(f.commissionReport, "commission", None))
            commission += c or Decimal("0")
        log_msg = _trade_message(trade)
        return OrderResult(
            client_order_id=client_order_id,
            broker_order_id=str(trade.order.permId or trade.order.orderId or ""),
            status=status,
            filled_qty=filled,
            avg_fill_price=_num(st.avgFillPrice),
            commission=commission,
            message=(message or log_msg or st.status)[:500],
        )

    def place(self, order: OrderRequest) -> OrderResult:
        self._require_connection()
        existing = self._find_trade(order.client_order_id)
        if existing is not None:  # idempotent resubmission
            return self._result(order.client_order_id, existing, "already submitted")
        from ib_async import LimitOrder, MarketOrder

        try:  # nothing has been sent yet: any failure here means "certainly not submitted"
            contract = self._contract(order.ticker)
        except BrokerError:
            raise
        except Exception as exc:
            raise BrokerError(f"contract lookup failed before submission: {exc}") from exc
        action = "BUY" if order.side is Side.BUY else "SELL"
        ib_order: Any
        if order.order_type is OrderType.LIMIT:
            assert order.limit_price is not None
            ib_order = LimitOrder(action, float(order.qty), float(order.limit_price))
        else:
            ib_order = MarketOrder(action, float(order.qty))
        ib_order.orderRef = order.client_order_id
        ib_order.tif = order.tif
        ib_order.outsideRth = False
        if self.account_id:
            ib_order.account = self.account_id
        try:
            trade = self.ib.placeOrder(contract, ib_order)
            self.ib.sleep(self.settle_wait)
        except BrokerError as exc:  # after placeOrder the outcome is uncertain: never "not sent"
            raise RuntimeError(f"order submission outcome unknown: {exc}") from exc
        return self._result(order.client_order_id, trade)

    def cancel(self, client_order_id: str) -> OrderResult | None:
        self._require_connection()
        trade = self._find_trade(client_order_id)
        if trade is None:
            return None
        if trade.orderStatus.status not in _STATUS:
            self.ib.cancelOrder(trade.order)
            self.ib.sleep(self.settle_wait)
        return self._result(client_order_id, trade)

    def order_status(self, client_order_id: str) -> OrderResult | None:
        self._require_connection()
        trade = self._find_trade(client_order_id)
        return self._result(client_order_id, trade) if trade is not None else None

    def fills_since(self, since: datetime | None) -> list[Fill]:
        self._require_connection()
        out: list[Fill] = []
        for f in self.ib.fills():
            ex = f.execution
            ts = f.time if isinstance(f.time, datetime) else ex.time
            if ts.tzinfo is None:
                ts = ts.replace(tzinfo=UTC)
            if since is not None and ts < since:
                continue
            commission = _commission(getattr(f.commissionReport, "commission", None))
            if commission is None:
                continue  # commission report not received yet: import on a later sync
            out.append(
                Fill(
                    fill_id=ex.execId,
                    client_order_id=ex.orderRef or f"ib-{ex.orderId}",
                    ticker=from_ib_symbol(f.contract.symbol),
                    side=Side.BUY if ex.side == "BOT" else Side.SELL,
                    qty=Decimal(str(ex.shares)),
                    price=Decimal(str(ex.price)),
                    commission=commission,
                    ts=ts.astimezone(UTC),
                )
            )
        return out


def is_paper_account(account: str) -> bool:
    return account.upper().startswith(PAPER_ACCOUNT_PREFIX)


def _trade_message(trade: Any) -> str:
    """The broker's own explanation: the error entries of the trade log (e.g. "Error 201: Order
    rejected - reason: ..."), else the last non-empty log message."""
    entries = getattr(trade, "log", None) or []
    errors = [
        f"Error {e.errorCode}: {e.message}"
        for e in entries
        if getattr(e, "errorCode", 0) and getattr(e, "message", "")
    ]
    if errors:
        return " | ".join(dict.fromkeys(errors))
    messages = [m for e in entries if (m := getattr(e, "message", ""))]
    return messages[-1] if messages else ""

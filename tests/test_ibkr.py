"""IBKR adapter against a fake ``ib_async.IB``. Live behaviour must still be validated on paper."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal as D
from pathlib import Path
from types import SimpleNamespace as NS
from typing import Any

import pytest

from trader.broker.ibkr import IbkrBroker, from_ib_symbol, to_ib_symbol
from trader.domain import OrderRequest, OrderStatus, OrderType, Side

NOW = datetime(2026, 11, 24, 15, tzinfo=UTC)
NAN = float("nan")


class FakeIB:
    def __init__(self) -> None:
        self.connected = True
        self.placed: list[tuple[Any, Any]] = []
        self._trades: list[Any] = []
        self._fills: list[Any] = []
        self.cancelled: list[Any] = []
        self.values = [
            NS(tag="TotalCashValue", currency="USD", value="900.50"),
            NS(tag="SettledCash", currency="USD", value="800.25"),
            NS(tag="NetLiquidation", currency="BASE", value="1000"),
        ]
        self.items = [
            NS(
                contract=NS(symbol="BRK B", secType="STK", currency="USD"),
                position=0.5,
                averageCost=480.0,
                marketPrice=490.0,
            ),
            NS(
                contract=NS(symbol="EUFUND", secType="STK", currency="EUR"),
                position=3,
                averageCost=10.0,
                marketPrice=11.0,
            ),
        ]

    def isConnected(self) -> bool:
        return self.connected

    def qualifyContracts(self, c: Any) -> list[Any]:
        return [c] if c.symbol != "NOPE" else [None]

    def reqTickers(self, c: Any) -> list[Any]:
        return [NS(time=NOW, bid=49.9, ask=50.1, last=50.0, close=49.0)]

    def reqHistoricalData(self, c: Any, **kw: Any) -> list[Any]:
        return [NS(close=50.0, volume=1_000_000), NS(close=52.0, volume=500_000)]

    def accountValues(self, account: str) -> list[Any]:
        return self.values

    def portfolio(self, account: str) -> list[Any]:
        return self.items

    def placeOrder(self, contract: Any, order: Any) -> Any:
        order.permId, order.orderId = 777, 12
        trade = NS(
            contract=contract,
            order=order,
            fills=[],
            log=[NS(message="Submitted")],
            orderStatus=NS(status="Submitted", filled=0, avgFillPrice=0.0),
        )
        self.placed.append((contract, order))
        self._trades.append(trade)
        return trade

    def trades(self) -> list[Any]:
        return self._trades

    def cancelOrder(self, order: Any) -> None:
        self.cancelled.append(order)
        for t in self._trades:
            if t.order is order:
                t.orderStatus.status = "Cancelled"

    def fills(self) -> list[Any]:
        return self._fills

    def sleep(self, s: float) -> None:
        return None


@pytest.fixture
def ib() -> FakeIB:
    pytest.importorskip("ib_async")
    return FakeIB()


def test_symbol_mapping() -> None:
    assert to_ib_symbol("BRK-B") == "BRK B" and from_ib_symbol("BRK B") == "BRK-B"


def test_account_uses_settled_cash_and_usd_stocks(ib: FakeIB) -> None:
    acct = IbkrBroker(ib, clock=lambda: NOW).account()
    assert acct.settled_cash == D("800.25") and acct.unsettled_cash == D("100.25")
    assert set(acct.positions) == {"BRK-B"}
    assert acct.positions["BRK-B"].qty == D("0.5")


def test_account_conservative_fallback_without_settled_cash(ib: FakeIB) -> None:
    ib.values = [
        NS(tag="TotalCashValue", currency="USD", value="900"),
        NS(tag="AvailableFunds", currency="USD", value="700"),
    ]
    assert IbkrBroker(ib, clock=lambda: NOW).account().settled_cash == D("700")


def test_quote_with_adv(ib: FakeIB) -> None:
    q = IbkrBroker(ib, clock=lambda: NOW).quote("ACME")
    assert q is not None and q.bid == D("49.9") and q.ask == D("50.1")
    assert q.avg_daily_dollar_volume == D("38000000")
    assert IbkrBroker(ib, clock=lambda: NOW).quote("NOPE") is None


def test_place_is_idempotent_and_tagged(ib: FakeIB) -> None:
    broker = IbkrBroker(ib, clock=lambda: NOW, settle_wait=0)
    order = OrderRequest(ticker="BRK-B", side=Side.BUY, qty=D("0.25"), limit_price=D("490.10"))
    res = broker.place(order)
    assert res.status is OrderStatus.OPEN and res.broker_order_id == "777"
    contract, ib_order = ib.placed[0]
    assert contract.symbol == "BRK B" and ib_order.orderRef == order.client_order_id
    assert ib_order.lmtPrice == 490.10 and ib_order.totalQuantity == 0.25 and ib_order.outsideRth is False
    broker.place(order)
    assert len(ib.placed) == 1
    cancelled = broker.cancel(order.client_order_id)
    assert cancelled is not None and cancelled.status is OrderStatus.CANCELLED


def test_market_order_mapping(ib: FakeIB) -> None:
    broker = IbkrBroker(ib, clock=lambda: NOW, settle_wait=0)
    broker.place(OrderRequest(ticker="ACME", side=Side.SELL, qty=D("1"), order_type=OrderType.MARKET))
    assert ib.placed[0][1].action == "SELL" and ib.placed[0][1].orderType == "MKT"


def test_fills_wait_for_commission_report(ib: FakeIB) -> None:
    ex = NS(execId="E1", orderRef="coid1", orderId=1, side="BOT", shares=0.5, price=490.0, time=NOW)
    ib._fills = [NS(contract=NS(symbol="BRK B"), execution=ex, time=NOW, commissionReport=NS(commission=NAN))]
    broker = IbkrBroker(ib, clock=lambda: NOW)
    assert broker.fills_since(None) == []
    ib._fills[0].commissionReport = NS(commission=0.35)
    (fill,) = broker.fills_since(None)
    assert fill.ticker == "BRK-B" and fill.side is Side.BUY and fill.commission == D("0.35")
    assert fill.client_order_id == "coid1" and fill.qty == D("0.5")


def test_disconnected_gateway_raises_instead_of_reporting_nothing(ib: FakeIB) -> None:
    from trader.broker.base import BrokerError

    broker = IbkrBroker(ib, clock=lambda: NOW, settle_wait=0)
    broker.place(OrderRequest(ticker="ACME", side=Side.BUY, qty=D("1"), limit_price=D("50")))
    ib.connected = False
    ib._trades = []  # what ib_async exposes after a disconnect
    for call in (lambda: broker.order_status("x"), broker.account, lambda: broker.fills_since(None)):
        with pytest.raises(BrokerError):
            call()


def test_place_errors_before_and_after_submission(ib: FakeIB) -> None:
    from trader.broker.base import BrokerError

    broker = IbkrBroker(ib, clock=lambda: NOW, settle_wait=0)

    def qualify_down(c: Any) -> list[Any]:
        raise ConnectionError("socket reset")

    ib.qualifyContracts = qualify_down  # type: ignore[method-assign]
    with pytest.raises(BrokerError):  # certainly not sent
        broker.place(OrderRequest(ticker="NEWT", side=Side.BUY, qty=D("1"), limit_price=D("10")))

    ib.qualifyContracts = lambda c: [c]  # type: ignore[method-assign]

    def place_down(contract: Any, order: Any) -> Any:
        raise ConnectionError("lost after send")

    ib.placeOrder = place_down  # type: ignore[method-assign]
    with pytest.raises(Exception) as info:  # outcome unknown: must NOT look like "not sent"
        broker.place(OrderRequest(ticker="NEWT", side=Side.BUY, qty=D("1"), limit_price=D("10")))
    assert not isinstance(info.value, BrokerError)


def test_delayed_quotes_are_dated_fifteen_minutes_back(ib: FakeIB) -> None:
    from datetime import timedelta

    ib.reqTickers = lambda c: [NS(time=NOW, bid=49.9, ask=50.1, last=50.0, close=49.0, marketDataType=3)]  # type: ignore[method-assign]
    q = IbkrBroker(ib, clock=lambda: NOW).quote("ACME")
    assert q is not None and q.ts == NOW - timedelta(minutes=15) and q.delayed
    ib.reqTickers = lambda c: [NS(time=NOW, bid=49.9, ask=50.1, last=50.0, close=49.0, marketDataType=1)]  # type: ignore[method-assign]
    live = IbkrBroker(ib, clock=lambda: NOW).quote("ACME")
    assert live is not None and live.ts == NOW and not live.delayed


def test_cash_by_currency_lists_real_currencies(ib: FakeIB) -> None:
    ib.accountValues = lambda account="": [  # type: ignore[method-assign]
        NS(tag="CashBalance", currency="EUR", value="1000000"),
        NS(tag="CashBalance", currency="BASE", value="1000000"),
        NS(tag="TotalCashValue", currency="USD", value="0"),
    ]
    assert IbkrBroker(ib, clock=lambda: NOW).cash_by_currency() == {"EUR": D("1000000")}


def test_account_falls_back_when_startup_download_is_missing(ib: FakeIB) -> None:
    ib.accountValues = lambda account="": []  # type: ignore[method-assign]
    requested: list[str] = []
    ib.managedAccounts = lambda: ["DU1234567"]  # type: ignore[attr-defined]
    ib.reqAccountUpdates = lambda account: requested.append(account)  # type: ignore[attr-defined]
    ib.accountSummary = lambda account="": [  # type: ignore[attr-defined]
        NS(account="DU1234567", tag="TotalCashValue", currency="USD", value="1000"),
        NS(account="DU1234567", tag="SettledCash", currency="USD", value="1000"),
        NS(account="OTHER", tag="TotalCashValue", currency="USD", value="999999"),
    ]
    ib.items = []
    acct = IbkrBroker(ib, clock=lambda: NOW).account()
    assert requested == ["DU1234567"]
    assert acct.settled_cash == D("1000") and acct.equity == D("1000")


def test_account_fallback_never_reads_another_or_aggregate_account(ib: FakeIB) -> None:
    ib.items = []
    ib.accountValues = lambda account="": []  # type: ignore[method-assign]
    calls: list[str] = []
    ib.reqAccountUpdates = lambda account: calls.append(account)  # type: ignore[attr-defined]
    summary = [
        NS(account="DU1", tag="TotalCashValue", currency="USD", value="1000"),
        NS(account="All", tag="TotalCashValue", currency="USD", value="999999"),
        NS(account="DU2", tag="SettledCash", currency="USD", value="555555"),
    ]
    ib.accountSummary = lambda account="": summary  # type: ignore[attr-defined]
    # Two managed accounts and none configured: nothing is guessed.
    ib.managedAccounts = lambda: ["DU1", "DU2"]  # type: ignore[attr-defined]
    assert IbkrBroker(ib, clock=lambda: NOW).account().settled_cash == D("0") and calls == []
    # Configured account: only its own rows, never "All" or DU2.
    acct = IbkrBroker(ib, account="DU1", clock=lambda: NOW).account()
    assert acct.equity == D("1000") and acct.settled_cash == D("1000")


def test_account_fallback_summary_in_base_currency_is_not_usd(ib: FakeIB) -> None:
    ib.items = []
    ib.accountValues = lambda account="": []  # type: ignore[method-assign]
    ib.managedAccounts = lambda: ["DU1"]  # type: ignore[attr-defined]
    ib.reqAccountUpdates = lambda account: None  # type: ignore[attr-defined]
    ib.accountSummary = lambda account="": [  # type: ignore[attr-defined]
        NS(account="DU1", tag="TotalCashValue", currency="EUR", value="1000")
    ]
    assert IbkrBroker(ib, clock=lambda: NOW).account().settled_cash == D("0")


def test_account_fallback_is_bounded_and_not_retried_every_call(ib: FakeIB) -> None:
    ib.items = []
    ib.accountValues = lambda account="": []  # type: ignore[method-assign]
    ib.managedAccounts = lambda: ["DU1"]  # type: ignore[attr-defined]
    ib.RequestTimeout = 0  # type: ignore[attr-defined]
    seen: list[float] = []

    def slow(account: str) -> None:
        seen.append(ib.RequestTimeout)  # type: ignore[attr-defined]
        raise TimeoutError

    ib.reqAccountUpdates = slow  # type: ignore[attr-defined]
    ib.accountSummary = lambda account="": []  # type: ignore[attr-defined]
    broker = IbkrBroker(ib, clock=lambda: NOW)
    broker.account()
    broker.account()
    assert seen == [10.0]  # bounded, and the second call within a minute does not retry
    assert ib.RequestTimeout == 0  # type: ignore[attr-defined]


def test_two_accounts_without_configuration_report_no_balance(ib: FakeIB) -> None:
    ib.items = []
    ib.managedAccounts = lambda: ["DU1", "DU2"]  # type: ignore[attr-defined]
    ib.accountValues = lambda account="": [  # type: ignore[method-assign]
        NS(account="DU1", tag="TotalCashValue", currency="USD", value="1000"),
        NS(account="DU2", tag="TotalCashValue", currency="USD", value="50000"),
    ]
    assert IbkrBroker(ib, clock=lambda: NOW).account().equity == D("0")
    assert IbkrBroker(ib, account="DU2", clock=lambda: NOW).account().equity == D("50000")


def test_paper_account_detection_and_adv_fallback(ib: FakeIB) -> None:
    from trader.broker.ibkr import is_paper_account

    assert is_paper_account("DUR407949") and is_paper_account("du1234567")
    assert not is_paper_account("U1234567") and not is_paper_account("")
    ib.reqHistoricalData = lambda *a, **k: []  # type: ignore[method-assign]
    broker = IbkrBroker(ib, clock=lambda: NOW)
    broker.adv_fallback = lambda t: D("12345678") if t == "ACME" else None
    q = broker.quote("ACME")
    assert q is not None and q.avg_daily_dollar_volume == D("12345678")


def test_runtime_accepts_delayed_data_only_on_paper(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from trader.broker.ibkr import IbkrBroker
    from trader.config import Settings
    from trader.runtime import build_runtime

    for account, expected in (("DU7654321", True), ("U7654321", False)):
        fake = FakeIB()
        fake.managedAccounts = lambda a=account: [a]  # type: ignore[attr-defined]
        types: list[int] = []
        fake.reqMarketDataType = types.append  # type: ignore[attr-defined]
        monkeypatch.setattr(IbkrBroker, "connect", classmethod(lambda cls, *a, f=fake, **k: cls(f)))
        s = Settings(
            _env_file=None,  # type: ignore[call-arg]
            db_url=f"sqlite:///{tmp_path / (account + '.sqlite')}",
            broker="ibkr",
            paper_accept_delayed_data=True,
        )
        rt = build_runtime(s)
        assert rt.limits.accept_delayed_quotes is expected
        assert rt.system.limits.accept_delayed_quotes is expected
        assert types == ([3] if expected else [])
        rt.db.engine.dispose()


@pytest.mark.parametrize(
    ("configured", "managed", "setting", "expected"),
    [
        (None, ["DU7654321"], False, False),  # setting off
        ("DU1", ["U7654321"], True, False),  # configured paper id not managed by this gateway
        (None, ["DU1", "U2"], True, False),  # mixed session
        ("DU1", ["DU1", "DU2"], True, True),  # paper-only session, configured account managed
    ],
)
def test_delayed_data_needs_a_verified_paper_only_session(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    configured: str | None,
    managed: list[str],
    setting: bool,
    expected: bool,
) -> None:
    from trader.config import Settings
    from trader.runtime import build_runtime

    fake = FakeIB()
    fake.managedAccounts = lambda: managed  # type: ignore[attr-defined]
    types: list[int] = []
    fake.reqMarketDataType = types.append  # type: ignore[attr-defined]
    monkeypatch.setattr(
        IbkrBroker, "connect", classmethod(lambda cls, *a, **k: cls(fake, account=configured))
    )
    s = Settings(
        _env_file=None,  # type: ignore[call-arg]
        db_url=f"sqlite:///{tmp_path / 'p.sqlite'}",
        broker="ibkr",
        paper_accept_delayed_data=setting,
    )
    rt = build_runtime(s)
    assert rt.limits.accept_delayed_quotes is expected and rt.system.limits.accept_delayed_quotes is expected
    assert types == ([3] if expected else [])
    traded = configured or (managed[0] if len(managed) == 1 else "")
    paper_only = all(a.startswith("DU") for a in managed) and traded in managed
    assert (rt.broker.paper_usd_per is not None) is paper_only  # type: ignore[attr-defined]
    rt.db.engine.dispose()


def test_cached_adv_needs_enough_recent_sessions(tmp_path: Path) -> None:
    from datetime import date, timedelta

    from trader.data.prices import PriceCache
    from trader.marketdata import Bar
    from trader.runtime import cached_adv

    cache = PriceCache(tmp_path)
    day, written = date(2026, 11, 27), 0
    while written < 20:
        if day.weekday() < 5:
            bars = {} if written == 3 else {"ACME": Bar(day, D("10"), D("10"), D("10"), D("10"), D("1000"))}
            cache.write(day, bars)  # one empty file: a holiday
            written += 1
        day -= timedelta(days=1)
    now = datetime(2026, 11, 30, 15, tzinfo=UTC)
    assert cached_adv(tmp_path, clock=lambda: now)("ACME") == D("10000")  # 19 sessions with data
    assert cached_adv(tmp_path, clock=lambda: now)("NOPE") is None
    assert cached_adv(tmp_path, sessions=60, clock=lambda: now)("ACME") is None  # fewer than half
    later = datetime(2026, 12, 10, 15, tzinfo=UTC)
    assert cached_adv(tmp_path, clock=lambda: later)("ACME") is None  # stale cache


def test_cached_adv_ignores_a_file_dated_today(tmp_path: Path) -> None:
    from datetime import date, timedelta

    from trader.data.prices import PriceCache
    from trader.marketdata import Bar
    from trader.runtime import cached_adv

    cache = PriceCache(tmp_path)
    day, written = date(2026, 11, 27), 0
    while written < 20:
        if day.weekday() < 5:
            cache.write(day, {"ACME": Bar(day, D("10"), D("10"), D("10"), D("10"), D("1000"))})
            written += 1
        day -= timedelta(days=1)
    today = date(2026, 11, 30)
    cache.write(today, {"ACME": Bar(today, D("10"), D("10"), D("10"), D("10"), D("999999"))})
    now = datetime(2026, 11, 30, 18, tzinfo=UTC)
    assert cached_adv(tmp_path, clock=lambda: now)("ACME") == D("10000")


def test_cash_by_currency_falls_back_to_totals_in_base_currency(ib: FakeIB) -> None:
    ib.accountValues = lambda account="": [  # type: ignore[method-assign]
        NS(account="DU1", tag="TotalCashValue", currency="EUR", value="1000.00"),
        NS(account="DU1", tag="NetLiquidation", currency="EUR", value="1000.00"),
    ]
    ib.items = []
    broker = IbkrBroker(ib, clock=lambda: NOW)
    assert broker.cash_by_currency() == {"EUR": D("1000.00")}
    assert broker.account().equity == D("0")  # euros are not dollars: nothing to buy US stocks with


def test_paper_cash_in_other_currencies_is_valued_in_usd(ib: FakeIB) -> None:
    ib.items = []
    ib.accountValues = lambda account="": [  # type: ignore[method-assign]
        NS(account="DU1", tag="TotalCashValue", currency="EUR", value="1000.00")
    ]
    live = IbkrBroker(ib, clock=lambda: NOW)
    assert live.account().equity == D("0")  # never on a non-paper session
    paper = IbkrBroker(ib, clock=lambda: NOW)
    paper.paper_usd_per = lambda c: D("1.16") if c == "EUR" else None
    acct = paper.account()
    assert acct.settled_cash == D("1160.00") and acct.unsettled_cash == D("0")
    ib.accountValues = lambda account="": [  # type: ignore[method-assign]
        NS(account="DU1", tag="CashBalance", currency="EUR", value="1000"),
        NS(account="DU1", tag="CashBalance", currency="USD", value="-100"),
        NS(account="DU1", tag="CashBalance", currency="BASE", value="913.79"),
    ]
    assert paper.account().settled_cash == D("1060.00")  # bought USD stock: negative USD offsets
    paper.paper_usd_per = lambda c: None  # no rate: the currency is not counted
    assert paper.account().settled_cash == D("0")


def test_ecb_usd_per_uses_cached_reference_rates(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from datetime import date

    from trader.data.fx import EcbClient, FxError
    from trader.db import Database, FxRateRow
    from trader.runtime import ecb_usd_per

    db = Database(f"sqlite:///{tmp_path / 'fx.sqlite'}")
    day = date(2026, 11, 30)
    with db.session() as s:
        s.add(FxRateRow(currency="USD", day=day, rate=D("1.16")))
        s.add(FxRateRow(currency="GBP", day=day, rate=D("0.85")))

    def offline(self: EcbClient, currency: str, start: date, end: date) -> dict[date, D]:
        raise FxError("offline")

    monkeypatch.setattr(EcbClient, "fetch", offline)
    usd_per = ecb_usd_per(db, clock=lambda: datetime(2026, 11, 30, 15, tzinfo=UTC))
    assert usd_per("EUR") == D("1.16")
    assert usd_per("GBP") == D("1.16") / D("0.85")
    assert usd_per("CHF") is None


def test_paper_valuation_never_raises_and_never_overstates(ib: FakeIB) -> None:
    ib.items = []
    paper = IbkrBroker(ib, clock=lambda: NOW)

    def down(currency: str) -> D | None:
        raise RuntimeError("ECB unreachable")

    ib.accountValues = lambda account="": [  # type: ignore[method-assign]
        NS(account="DU1", tag="CashBalance", currency="EUR", value="1000")
    ]
    paper.paper_usd_per = down
    assert paper.account().settled_cash == D("0")  # no exception: exits keep running
    ib.accountValues = lambda account="": [  # type: ignore[method-assign]
        NS(account="DU1", tag="CashBalance", currency="USD", value="1000"),
        NS(account="DU1", tag="CashBalance", currency="EUR", value="-800"),
    ]
    paper.paper_usd_per = lambda c: None
    assert paper.account().settled_cash == D("0")  # a debt without a rate is never ignored


def test_paper_settled_cash_follows_settled_base_cash(ib: FakeIB) -> None:
    ib.items = []
    ib.accountValues = lambda account="": [  # type: ignore[method-assign]
        NS(account="DU1", tag="CashBalance", currency="EUR", value="1000"),
        NS(account="DU1", tag="SettledCash", currency="EUR", value="500"),
        NS(account="DU1", tag="NetLiquidation", currency="EUR", value="1000"),
    ]
    paper = IbkrBroker(ib, clock=lambda: NOW)
    paper.paper_usd_per = lambda c: D("1.16") if c == "EUR" else None
    acct = paper.account()
    assert acct.settled_cash == D("580.00") and acct.unsettled_cash == D("580.00")


def test_ecb_lookup_survives_network_errors_and_retries_later(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from datetime import date

    import httpx

    from trader.data.fx import EcbClient
    from trader.db import Database
    from trader.runtime import ECB_RETRY, ecb_usd_per

    calls: list[str] = []

    def unreachable(self: EcbClient, currency: str, start: date, end: date) -> dict[date, D]:
        calls.append(currency)
        raise httpx.ConnectError("no route")

    monkeypatch.setattr(EcbClient, "fetch", unreachable)
    db = Database(f"sqlite:///{tmp_path / 'fx2.sqlite'}")
    clock = [0.0]
    usd_per = ecb_usd_per(db, clock=lambda: NOW, monotonic=lambda: clock[0])
    assert usd_per("EUR") is None and len(calls) == 1
    assert usd_per("EUR") is None and len(calls) == 1  # not retried right away
    clock[0] = ECB_RETRY + 1
    assert usd_per("EUR") is None and len(calls) == 2


def test_ecb_lookup_falls_back_to_the_last_cached_rate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from datetime import date

    import httpx

    from trader.data.fx import EcbClient
    from trader.db import Database, FxRateRow
    from trader.runtime import ecb_usd_per

    def unreachable(self: EcbClient, currency: str, start: date, end: date) -> dict[date, D]:
        raise httpx.ReadTimeout("slow")

    monkeypatch.setattr(EcbClient, "fetch", unreachable)
    db = Database(f"sqlite:///{tmp_path / 'fx3.sqlite'}")
    with db.session() as s:  # yesterday's rate only; today's is not published or not reachable
        s.add(FxRateRow(currency="USD", day=date(2026, 11, 23), rate=D("1.15")))
    usd_per = ecb_usd_per(db, clock=lambda: NOW)  # NOW is 24/11/2026, a weekday
    assert usd_per("EUR") == D("1.15")


def test_rejection_reason_comes_from_the_trade_log(ib: FakeIB) -> None:
    def rejecting(contract: Any, order: Any) -> Any:
        order.permId, order.orderId = 778, 13
        trade = NS(
            contract=contract,
            order=order,
            fills=[],
            log=[
                NS(message="", errorCode=0),
                NS(message="Order rejected - reason: insufficient cash", errorCode=201),
                NS(message="", errorCode=0),
            ],
            orderStatus=NS(status="Inactive", filled=0, avgFillPrice=0.0),
        )
        ib._trades.append(trade)
        return trade

    ib.placeOrder = rejecting  # type: ignore[method-assign]
    res = IbkrBroker(ib, clock=lambda: NOW, settle_wait=0).place(
        OrderRequest(ticker="UVV", side=Side.BUY, qty=D("1"), limit_price=D("50"))
    )
    assert res.status is OrderStatus.REJECTED
    assert res.message == "Error 201: Order rejected - reason: insufficient cash"


def test_trade_message_handles_sparse_logs() -> None:
    from trader.broker.ibkr import _trade_message

    assert _trade_message(NS(log=None)) == ""
    assert _trade_message(NS(log=[])) == ""
    assert _trade_message(NS()) == ""
    assert _trade_message(NS(log=[NS(), NS(message="Submitted"), NS(message="")])) == "Submitted"

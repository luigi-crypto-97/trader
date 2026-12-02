from __future__ import annotations

from datetime import timedelta
from decimal import Decimal as D

import pytest

from trader.broker.commissions import IbkrTieredUS
from trader.config import RiskLimits, load_risk_limits
from trader.domain import OrderRequest, OrderType, Side, Signal
from trader.risk.engine import RiskEngine, RiskState
from trader.risk.sizing import EntryPlan, SizingRejection, plan_entry, round_price_down, round_price_up

CLEAN = RiskState(kill_switch=False, orders_today=0, start_of_day_equity=D("1000"), peak_equity=D("1000"))


def signal(**kw: object) -> Signal:
    base: dict[str, object] = {
        "source": "test",
        "ticker": "ACME",
        "horizon_days": 30,
        "conviction": D("0.8"),
        "stop_loss_pct": D("0.08"),
        "thesis": "t",
        "dedup_key": "k",
    }
    base.update(kw)
    return Signal.model_validate(base)


def engine(limits: RiskLimits) -> RiskEngine:
    return RiskEngine(limits, IbkrTieredUS())


def buy(qty: str = "2", limit: str = "50.15", ticker: str = "ACME") -> OrderRequest:
    return OrderRequest(ticker=ticker, side=Side.BUY, qty=D(qty), limit_price=D(limit))


def failed(decision: object) -> set[str]:
    return {c.name for c in decision.violations}  # type: ignore[attr-defined]


# ------------------------------------------------------------------ sizing


def test_price_rounding() -> None:
    assert round_price_up(D("50.0501")) == D("50.06")
    assert round_price_down(D("46.1399")) == D("46.13")
    assert round_price_up(D("0.50001")) == D("0.5001")


def test_plan_entry_respects_every_cap(limits, make_quote, make_account) -> None:  # type: ignore[no-untyped-def]
    plan = plan_entry(signal(), make_quote(), make_account(), limits, IbkrTieredUS())
    assert isinstance(plan, EntryPlan)
    assert plan.limit_price == D("50.16")  # ask 50.05 * 1.002 rounded up to the cent
    assert plan.stop_price < plan.limit_price
    assert plan.notional <= D("1000") * limits.max_position_pct
    assert plan.risk_amount <= D("1000") * limits.risk_per_trade_pct
    assert plan.qty == (plan.qty / limits.qty_step).to_integral_value() * limits.qty_step


def test_plan_entry_risk_budget_scales_with_conviction(limits, make_quote, make_account) -> None:  # type: ignore[no-untyped-def]
    wide_stop_low = plan_entry(
        signal(conviction=D("0.5"), stop_loss_pct=D("0.2")),
        make_quote(),
        make_account(cash="100000"),
        limits,
        IbkrTieredUS(),
    )
    wide_stop_high = plan_entry(
        signal(conviction=D("1"), stop_loss_pct=D("0.2")),
        make_quote(),
        make_account(cash="100000"),
        limits,
        IbkrTieredUS(),
    )
    assert isinstance(wide_stop_low, EntryPlan) and isinstance(wide_stop_high, EntryPlan)
    assert wide_stop_low.binding_constraint == "risk_budget"
    assert wide_stop_high.risk_amount > wide_stop_low.risk_amount


def test_plan_entry_rejects_low_conviction(limits, make_quote, make_account) -> None:  # type: ignore[no-untyped-def]
    result = plan_entry(signal(conviction=D("0.3")), make_quote(), make_account(), limits, IbkrTieredUS())
    assert isinstance(result, SizingRejection)


def test_plan_entry_whole_shares_when_fractional_disabled(make_quote, make_account) -> None:  # type: ignore[no-untyped-def]
    limits = RiskLimits(allow_fractional=False, qty_step=D("1"))
    result = plan_entry(signal(), make_quote(), make_account(), limits, IbkrTieredUS())
    assert isinstance(result, EntryPlan)
    assert result.qty == result.qty.to_integral_value()


def test_plan_entry_zero_when_no_cash(limits, make_quote, make_account) -> None:  # type: ignore[no-untyped-def]
    result = plan_entry(signal(), make_quote(), make_account(cash="5"), limits, IbkrTieredUS())
    assert isinstance(result, SizingRejection)


def test_sized_plan_passes_risk_engine(limits, make_quote, make_account, now) -> None:  # type: ignore[no-untyped-def]
    q = make_quote()
    acct = make_account()
    plan = plan_entry(signal(), q, acct, limits, IbkrTieredUS())
    assert isinstance(plan, EntryPlan)
    order = OrderRequest(ticker="ACME", side=Side.BUY, qty=plan.qty, limit_price=plan.limit_price)
    decision = engine(limits).evaluate(order, quote=q, account=acct, state=CLEAN, now=now)
    assert decision.approved, decision.summary()


# ----------------------------------------------------------------- entries


def test_clean_entry_approved(limits, make_quote, make_account, now) -> None:  # type: ignore[no-untyped-def]
    d = engine(limits).evaluate(buy(), quote=make_quote(), account=make_account(), state=CLEAN, now=now)
    assert d.approved, d.summary()
    assert not d.trip_kill_switch


@pytest.mark.parametrize(
    ("state", "expected"),
    [
        (RiskState(True, 0, D("1000"), D("1000")), "kill_switch_off"),
        (RiskState(False, 20, D("1000"), D("1000")), "orders_per_day"),
        (RiskState(False, 0, D("1040"), D("1040")), "daily_loss_limit"),
    ],
)
def test_state_based_blocks(limits, make_quote, make_account, now, state, expected) -> None:  # type: ignore[no-untyped-def]
    d = engine(limits).evaluate(buy(), quote=make_quote(), account=make_account(), state=state, now=now)
    assert not d.approved
    assert expected in failed(d)


def test_drawdown_trips_kill_switch(limits, make_quote, make_account, now) -> None:  # type: ignore[no-untyped-def]
    state = RiskState(False, 0, D("1000"), D("1200"))  # equity 1000 vs peak 1200 = -16.7%
    d = engine(limits).evaluate(buy(), quote=make_quote(), account=make_account(), state=state, now=now)
    assert not d.approved
    assert d.trip_kill_switch
    assert "max_drawdown" in failed(d)


def test_restricted_and_whitelist(make_quote, make_account, now) -> None:  # type: ignore[no-untyped-def]
    lim = RiskLimits(restricted=["acme"], whitelist=["MSFT"])
    d = engine(lim).evaluate(buy(), quote=make_quote(), account=make_account(), state=CLEAN, now=now)
    assert {"not_restricted", "in_universe"} <= failed(d)


@pytest.mark.parametrize(
    ("quote_kwargs", "expected"),
    [
        ({"ts_shift": 3600}, "quote_fresh"),
        ({"bid": "49.00", "ask": "51.10"}, "max_spread"),
        ({"bid": "3.99", "ask": "4.00", "last": "4.00"}, "min_price"),
        ({"adv": None}, "liquidity_adv"),
        ({"adv": "1000"}, "liquidity_adv"),
    ],
)
def test_market_data_checks(limits, make_quote, make_account, now, quote_kwargs, expected) -> None:  # type: ignore[no-untyped-def]
    shift = quote_kwargs.pop("ts_shift", 0)
    q = make_quote(ts=now - timedelta(seconds=shift), **quote_kwargs)
    price = str(q.ask) if q.ask else "50.15"
    d = engine(limits).evaluate(
        buy(qty="1", limit=price), quote=q, account=make_account(), state=CLEAN, now=now
    )
    assert not d.approved
    assert expected in failed(d)


def test_missing_quote_rejected(limits, make_account, now) -> None:  # type: ignore[no-untyped-def]
    d = engine(limits).evaluate(buy(), quote=None, account=make_account(), state=CLEAN, now=now)
    assert not d.approved and "quote_available" in failed(d)


def test_fat_finger_price(limits, make_quote, make_account, now) -> None:  # type: ignore[no-untyped-def]
    d = engine(limits).evaluate(
        buy(qty="1", limit="60"), quote=make_quote(), account=make_account(), state=CLEAN, now=now
    )
    assert "price_deviation" in failed(d)


def test_position_cash_and_count_caps(limits, make_quote, make_account, now) -> None:  # type: ignore[no-untyped-def]
    eng = engine(limits)
    too_big = eng.evaluate(buy(qty="3"), quote=make_quote(), account=make_account(), state=CLEAN, now=now)
    assert "max_position" in failed(too_big)

    no_cash = eng.evaluate(
        buy(qty="1"), quote=make_quote(), account=make_account(cash="40"), state=CLEAN, now=now
    )
    assert "settled_cash" in failed(no_cash)

    full = {f"T{i}": ("1", "10") for i in range(10)}
    crowded = eng.evaluate(
        buy(qty="1"),
        quote=make_quote(),
        account=make_account(cash="1000", positions=full),
        state=CLEAN,
        now=now,
    )
    assert "max_positions" in failed(crowded)


def test_market_orders_and_bad_steps_rejected_for_entries(limits, make_quote, make_account, now) -> None:  # type: ignore[no-untyped-def]
    mkt = OrderRequest(ticker="ACME", side=Side.BUY, qty=D("1"), order_type=OrderType.MARKET)
    d = engine(limits).evaluate(mkt, quote=make_quote(), account=make_account(), state=CLEAN, now=now)
    assert "limit_order_only" in failed(d)
    odd = engine(limits).evaluate(
        buy(qty="1.00005"), quote=make_quote(), account=make_account(), state=CLEAN, now=now
    )
    assert "qty_step" in failed(odd)


def test_tiny_order_blocked_by_commission_and_min_value(limits, make_quote, make_account, now) -> None:  # type: ignore[no-untyped-def]
    d = engine(limits).evaluate(
        buy(qty="0.1"), quote=make_quote(), account=make_account(), state=CLEAN, now=now
    )
    assert {"min_order_value"} <= failed(d)


def test_no_adding_to_open_position_unless_enabled(make_quote, make_account, now) -> None:  # type: ignore[no-untyped-def]
    acct = make_account(positions={"ACME": ("1", "50")})
    blocked = engine(RiskLimits()).evaluate(
        buy(qty="0.5"), quote=make_quote(), account=acct, state=CLEAN, now=now
    )
    assert "no_add_to_position" in failed(blocked)
    lim = RiskLimits(allow_add_to_position=True)
    allowed = engine(lim).evaluate(buy(qty="0.5"), quote=make_quote(), account=acct, state=CLEAN, now=now)
    assert "no_add_to_position" not in failed(allowed)


# ------------------------------------------------------------------- exits


def test_exit_allowed_under_kill_switch_and_restriction(make_quote, make_account, now) -> None:  # type: ignore[no-untyped-def]
    lim = RiskLimits(restricted=["ACME"])
    acct = make_account(positions={"ACME": ("2", "50")})
    sell = OrderRequest(ticker="ACME", side=Side.SELL, qty=D("2"), order_type=OrderType.MARKET)
    state = RiskState(True, 99, D("2000"), D("5000"))
    d = engine(lim).evaluate(sell, quote=None, account=acct, state=state, now=now)
    assert d.approved, d.summary()


def test_no_short_selling(limits, make_quote, make_account, now) -> None:  # type: ignore[no-untyped-def]
    acct = make_account(positions={"ACME": ("1", "50")})
    sell = OrderRequest(ticker="ACME", side=Side.SELL, qty=D("1.5"), limit_price=D("49.9"))
    d = engine(limits).evaluate(sell, quote=make_quote(), account=acct, state=CLEAN, now=now)
    assert "long_only_no_short" in failed(d)
    naked = OrderRequest(ticker="ZZZ", side=Side.SELL, qty=D("1"), limit_price=D("10"))
    assert not engine(limits).evaluate(naked, quote=None, account=acct, state=CLEAN, now=now).approved


def test_exit_fat_finger_limit(limits, make_quote, make_account, now) -> None:  # type: ignore[no-untyped-def]
    acct = make_account(positions={"ACME": ("1", "50")})
    sell = OrderRequest(ticker="ACME", side=Side.SELL, qty=D("1"), limit_price=D("5"))
    d = engine(limits).evaluate(sell, quote=make_quote(), account=acct, state=CLEAN, now=now)
    assert "exit_price_sanity" in failed(d)


# ------------------------------------------------------------------ config


def test_limits_validation_rejects_leverage_and_bad_fractions() -> None:
    with pytest.raises(ValueError):
        RiskLimits(max_gross_exposure_pct=D("1.5"))
    with pytest.raises(ValueError):
        RiskLimits(max_position_pct=D("2"))
    with pytest.raises(ValueError):
        RiskLimits(allow_fractional=False, qty_step=D("0.01"))


def test_load_risk_limits_with_restricted_file(tmp_path) -> None:  # type: ignore[no-untyped-def]
    cfg = tmp_path / "risk.yaml"
    cfg.write_text("max_position_pct: 0.1\nrestricted: [aaa]\n")
    rl = tmp_path / "restricted.txt"
    rl.write_text("# private\nbbb  # comment\n\nccc\n")
    limits = load_risk_limits(cfg, rl)
    assert limits.max_position_pct == D("0.1")
    assert limits.restricted == ("AAA", "BBB", "CCC")


def test_commission_model() -> None:
    m = IbkrTieredUS()
    assert m.estimate(D("1"), D("50")) == D("0.3530")  # min 0.35 + 0.003 third-party
    assert m.estimate(D("0.1"), D("50")) == D("0.0503")  # 1% cap (0.05) below the minimum
    assert m.estimate(D("1000"), D("50")) == D("6.5000")


def test_pending_buy_blocks_second_entry_and_check_reported(make_quote, make_account, now) -> None:  # type: ignore[no-untyped-def]
    eng = engine(RiskLimits())
    pending = RiskState(False, 0, D("1000"), D("1000"), pending_buys={"ACME": D("100")})
    d = eng.evaluate(buy(), quote=make_quote(), account=make_account(), state=pending, now=now)
    assert "no_add_to_position" in failed(d)
    fresh = eng.evaluate(buy(), quote=make_quote(), account=make_account(), state=CLEAN, now=now)
    check = next(c for c in fresh.checks if c.name == "no_add_to_position")
    assert check.passed and check.detail == "new position"


def test_restricted_list_normalizes_share_classes(make_quote, make_account, now) -> None:  # type: ignore[no-untyped-def]
    lim = RiskLimits(restricted=["BRK.B"])
    assert lim.is_restricted("BRK-B") and lim.is_restricted("brk/b") and lim.is_restricted("BRK B")
    assert RiskLimits(restricted=["BRK B"]).is_restricted("BRK-B")  # TWS format in the list
    d = engine(lim).evaluate(
        buy(ticker="BRK-B"), quote=make_quote(ticker="BRK-B"), account=make_account(), state=CLEAN, now=now
    )
    check = next(c for c in d.checks if c.name == "not_restricted")
    assert not check.passed and "BRK" not in check.detail  # the private list is never echoed


def test_pending_orders_consume_cash_exposure_and_slots(make_quote, make_account, now) -> None:  # type: ignore[no-untyped-def]
    lim = RiskLimits(max_positions=2)
    acct = make_account(cash="200", positions={"OLD": ("1", "50")})
    state = RiskState(False, 0, D("250"), D("250"), pending_buys={"OTHER": D("180")})
    d = engine(lim).evaluate(buy(qty="0.5"), quote=make_quote(), account=acct, state=state, now=now)
    assert {"settled_cash", "max_positions"} <= failed(d)  # 25.4 + 180 > 200 cash; OLD + OTHER + ACME > 2
    rich = make_account(cash="300", positions={"OLD": ("1", "50")})
    gross = RiskState(False, 0, D("350"), D("350"), pending_buys={"OTHER": D("290")})
    g = engine(RiskLimits()).evaluate(buy(qty="0.5"), quote=make_quote(), account=rich, state=gross, now=now)
    assert "max_gross_exposure" in failed(g)  # 50 held + 290 pending + 25 new > 350 equity


def test_summary_never_names_the_private_rule(make_quote, make_account, now) -> None:  # type: ignore[no-untyped-def]
    lim = RiskLimits(restricted=["ACME"])
    d = engine(lim).evaluate(buy(), quote=make_quote(), account=make_account(), state=CLEAN, now=now)
    assert not d.approved and "restricted" not in d.summary() and "private rule" in d.summary()


def test_capital_cap_sizes_like_the_planned_account(make_quote, make_account, now) -> None:  # type: ignore[no-untyped-def]
    capped = RiskLimits(capital_cap=D("1000"))
    big = make_account(cash="1000000")
    plan = plan_entry(signal(), make_quote(), big, capped, IbkrTieredUS())
    assert isinstance(plan, EntryPlan)
    assert plan.notional <= D("1000") * capped.max_position_pct
    uncapped = plan_entry(signal(), make_quote(), big, RiskLimits(), IbkrTieredUS())
    assert isinstance(uncapped, EntryPlan) and uncapped.notional > D("10000")
    # Position and exposure limits are measured against the cap, not the paper account's equity.
    order = buy(qty="4", limit="50.15")  # ~200 USD: 20% of the cap, 0.02% of the equity
    d = engine(capped).evaluate(order, quote=make_quote(), account=big, state=CLEAN, now=now)
    assert "max_position" in failed(d)
    assert any("capital cap" in c.detail for c in d.checks if c.name == "max_position")
    ok = engine(RiskLimits()).evaluate(order, quote=make_quote(), account=big, state=CLEAN, now=now)
    assert "max_position" not in failed(ok)
    with pytest.raises(ValueError):
        RiskLimits(capital_cap=D("0"))


def test_repository_risk_config_supports_the_wide_stop() -> None:
    from trader.config import Settings

    limits = load_risk_limits(Settings(_env_file=None).risk_config_path)  # type: ignore[call-arg]
    assert limits.capital_cap == D("1000") and limits.max_stop_loss_pct >= D("0.25")
    # A 25% stop on a 1,000 USD account still produces an order above the minimum order value.
    assert D("1000") * limits.risk_per_trade_pct * D("0.5") / D("0.25") >= limits.min_order_value


def test_delayed_quotes_block_entries_but_never_exits(limits, make_quote, make_account, now) -> None:  # type: ignore[no-untyped-def]
    delayed = make_quote().model_copy(update={"delayed": True})
    d = engine(limits).evaluate(buy(), quote=delayed, account=make_account(), state=CLEAN, now=now)
    assert not d.approved and failed(d) == {"realtime_quote"}
    sell = OrderRequest(ticker="ACME", side=Side.SELL, qty=D("2"), order_type=OrderType.MARKET)
    held = make_account(positions={"ACME": ("2", "50")})
    assert engine(limits).evaluate(sell, quote=delayed, account=held, state=CLEAN, now=now).approved


def test_capital_cap_above_equity_changes_nothing(make_quote, make_account, now) -> None:  # type: ignore[no-untyped-def]
    small = make_account(cash="1000")
    a = plan_entry(signal(), make_quote(), small, RiskLimits(capital_cap=D("5000")), IbkrTieredUS())
    b = plan_entry(signal(), make_quote(), small, RiskLimits(), IbkrTieredUS())
    assert a == b


def test_restricted_list_is_never_printed() -> None:
    limits = RiskLimits(restricted=["PRIVX"])
    assert "PRIVX" not in repr(limits) and "PRIVX" not in str(limits)
    assert limits.is_restricted("PRIVX")


def test_delayed_quotes_accepted_only_with_the_paper_flag(make_quote, make_account, now) -> None:  # type: ignore[no-untyped-def]
    from datetime import timedelta as td

    delayed = make_quote(ts=now - td(minutes=15, seconds=30)).model_copy(update={"delayed": True})
    strict = engine(RiskLimits()).evaluate(buy(), quote=delayed, account=make_account(), state=CLEAN, now=now)
    assert {"realtime_quote", "quote_fresh"} <= failed(strict)
    paper = RiskLimits(accept_delayed_quotes=True)
    ok = engine(paper).evaluate(buy(), quote=delayed, account=make_account(), state=CLEAN, now=now)
    assert ok.approved
    stale = make_quote(ts=now - td(minutes=35)).model_copy(update={"delayed": True})
    old = engine(paper).evaluate(buy(), quote=stale, account=make_account(), state=CLEAN, now=now)
    assert failed(old) == {"quote_fresh"}  # the lag allowance is 15 minutes, not unlimited
    live_stale = make_quote(ts=now - td(minutes=16))  # a stale real-time quote gets no allowance
    assert "quote_fresh" in failed(
        engine(paper).evaluate(buy(), quote=live_stale, account=make_account(), state=CLEAN, now=now)
    )


def test_delayed_quote_settings_cannot_come_from_a_file(tmp_path) -> None:  # type: ignore[no-untyped-def]
    cfg = tmp_path / "risk.yaml"
    cfg.write_text("accept_delayed_quotes: true\n")
    with pytest.raises(ValueError, match="cannot be set in a file"):
        load_risk_limits(cfg)
    cfg.write_text("delayed_quote_lag_seconds: 86400\n")
    with pytest.raises(ValueError):
        load_risk_limits(cfg)
    with pytest.raises(ValueError):
        RiskLimits(delayed_quote_lag_seconds=86400)


def test_repository_config_sends_whole_shares_only() -> None:
    from trader.config import Settings

    limits = load_risk_limits(Settings(_env_file=None).risk_config_path)  # type: ignore[call-arg]
    assert limits.allow_fractional is False and limits.qty_step == D("1")  # IBKR API error 10243


def test_whole_shares_sizing_rounds_down_and_rejects_when_one_share_is_too_risky(
    make_quote, make_account
) -> None:  # type: ignore[no-untyped-def]
    whole = RiskLimits(
        allow_fractional=False,
        qty_step=D("1"),
        capital_cap=D("1000"),
        risk_per_trade_pct=D("0.02"),
        max_stop_loss_pct=D("0.25"),
    )
    cheap = plan_entry(
        signal(stop_loss_pct=D("0.25")),
        make_quote(bid="7.99", ask="8.01", last="8"),
        make_account(),
        whole,
        IbkrTieredUS(),
    )
    assert isinstance(cheap, EntryPlan) and cheap.qty == cheap.qty.to_integral_value() and cheap.qty >= 1
    pricey = plan_entry(
        signal(stop_loss_pct=D("0.25")),
        make_quote(bid="179.9", ask="180.1", last="180"),
        make_account(),
        whole,
        IbkrTieredUS(),
    )
    assert isinstance(pricey, SizingRejection) and "rounds to zero" in pricey.reason


def test_selling_a_fractional_holding_is_allowed_with_whole_share_entries(
    make_quote, make_account, now
) -> None:  # type: ignore[no-untyped-def]
    whole = RiskLimits(allow_fractional=False, qty_step=D("1"))
    held = make_account(positions={"ACME": ("0.4567", "50")})
    sell = OrderRequest(ticker="ACME", side=Side.SELL, qty=D("0.4567"), order_type=OrderType.MARKET)
    killed = RiskState(kill_switch=True, orders_today=0, start_of_day_equity=D("1000"), peak_equity=D("1000"))
    assert engine(whole).evaluate(sell, quote=make_quote(), account=held, state=killed, now=now).approved

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal as D

import pytest

from trader.backtest.engine import Bar, PriceData, TimedSignal
from trader.broker.base import NEW_YORK
from trader.domain import Signal
from trader.research.forward import ForwardConfig, evaluate_forward, render_forward_markdown, verdict


def bdays(start: date, n: int) -> list[date]:
    out, d = [], start
    while len(out) < n:
        if d.weekday() < 5:
            out.append(d)
        d += timedelta(days=1)
    return out


DAYS = bdays(date(2026, 11, 30), 260)


def at_close(d: date) -> datetime:
    return datetime(d.year, d.month, d.day, 16, tzinfo=NEW_YORK).astimezone(UTC)


def sig(ticker: str) -> Signal:
    return Signal(
        source="insider_cluster",
        ticker=ticker,
        horizon_days=87,
        conviction=D("0.7"),
        stop_loss_pct=D("0.25"),
        thesis="t",
        dedup_key=ticker,
    )


def flat(price: float) -> dict[date, Bar]:
    p = D(str(price))
    return {d: Bar(d, p, p, p, p, D("1000000")) for d in DAYS}


def rising(start: float, step: float) -> dict[date, Bar]:
    out = {}
    for i, d in enumerate(DAYS):
        p = D(str(round(start + step * i, 4)))
        out[d] = Bar(d, p, p, p, p, D("1000000"))
    return out


def test_forward_uses_only_new_data_and_reports_pending() -> None:
    with pytest.raises(ValueError):  # signals produced before the definition was completed
        evaluate_forward([], {"IWM": flat(200)}, ForwardConfig(start=date(2026, 11, 26), end=DAYS[-1]))
    prices: PriceData = {"IWM": flat(200), "WIN": rising(20, 0.05)}
    timed = [TimedSignal(sig("WIN"), at_close(DAYS[25]))]
    result = evaluate_forward(timed, prices, ForwardConfig(start=date(2026, 11, 30), end=DAYS[-1]))
    assert result["events"] == 1 and result["verdict"] == "pending"
    assert result["event_list"][0]["entry_day"] == DAYS[26].isoformat()
    assert result["event_list"][0]["excess_60"] > 0
    md = render_forward_markdown(result)
    assert "in corso" in md and "60 sedute" in md


def test_verdict_needs_six_months_and_t_two() -> None:
    assert verdict({"h60": {"months_n": 5, "months_mean": 0.05, "months_t_stat": 4.0}}, 60)[0] == "pending"
    assert verdict({"h60": {"months_n": 6, "months_mean": 0.02, "months_t_stat": 2.1}}, 60)[0] == "passed"
    assert verdict({"h60": {"months_n": 8, "months_mean": 0.02, "months_t_stat": 1.2}}, 60)[0] == "failed"
    assert verdict({"h60": {"months_n": 8, "months_mean": -0.02, "months_t_stat": 3.0}}, 60)[0] == "failed"


def test_forward_end_to_end_passes_with_persistent_winners() -> None:
    prices: PriceData = {"IWM": flat(200)}
    timed = []
    # One winner per month for nine months, each beating a flat benchmark by a different amount.
    for m in range(9):
        t = f"W{m}"
        prices[t] = rising(20, 0.02 + 0.01 * m)
        timed.append(TimedSignal(sig(t), at_close(DAYS[5 + 21 * m])))
    result = evaluate_forward(timed, prices, ForwardConfig(start=date(2026, 11, 30), end=DAYS[-1]))
    assert result["stats"]["h60"]["months_n"] >= 6
    assert result["verdict"] == "passed"


def test_signals_before_the_start_are_not_counted() -> None:
    prices: PriceData = {"IWM": flat(200), "OLD": rising(20, 0.05), "NEW": rising(20, 0.05)}
    timed = [
        TimedSignal(sig("OLD"), datetime(2026, 11, 27, 21, tzinfo=UTC)),
        TimedSignal(sig("NEW"), at_close(DAYS[30])),  # after 20 sessions of volume history
    ]
    result = evaluate_forward(timed, prices, ForwardConfig(start=date(2026, 11, 30), end=DAYS[-1]))
    assert result["signals"] == 1 and [e["ticker"] for e in result["event_list"]] == ["NEW"]

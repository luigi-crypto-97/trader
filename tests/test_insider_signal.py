from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal as D
from pathlib import Path

from trader.db import Database, InsiderTransactionRow
from trader.signals.insider import InsiderClusterParams, find_insider_clusters

NOW = datetime(2026, 11, 24, 15, tzinfo=UTC)


def add_tx(
    db: Database,
    *,
    acc: str,
    ticker: str,
    owner: int,
    shares: str,
    price: str,
    accepted: datetime,
    code: str = "P",
    officer: bool = True,
    title: str = "CFO",
    plan: bool = False,
    director: bool = False,
) -> None:
    with db.session() as s:
        s.add(
            InsiderTransactionRow(
                accession=acc,
                seq=0,
                issuer_cik=1,
                ticker=ticker,
                owner_cik=owner,
                owner_name=f"Owner {owner}",
                is_director=director,
                is_officer=officer,
                is_ten_pct_owner=False,
                officer_title=title,
                transaction_date=accepted.date() - timedelta(days=1),
                code=code,
                acquired_disposed="A",
                shares=D(shares),
                price=D(price),
                shares_owned_after=None,
                direct=True,
                is_10b5_1=plan,
                accepted_at=accepted,
                ingested_at=accepted,
                footnotes_parsed=True,
            )
        )


def db_at(tmp_path: Path) -> Database:
    return Database(f"sqlite:///{tmp_path / 'i.sqlite'}")


def test_cluster_detected_with_evidence(tmp_path: Path) -> None:
    db = db_at(tmp_path)
    add_tx(
        db,
        acc="a1",
        ticker="ACME",
        owner=1,
        shares="2000",
        price="30",
        accepted=NOW - timedelta(days=3),
        title="Chief Executive Officer",
    )
    add_tx(db, acc="a2", ticker="ACME", owner=2, shares="1500", price="31", accepted=NOW - timedelta(days=2))
    (sig,) = find_insider_clusters(db, NOW)
    assert sig.ticker == "ACME" and sig.source == "insider_cluster"
    assert D("0.55") <= sig.conviction <= D("0.95")
    assert len(sig.evidence) == 2 and sig.evidence[0]["accession"] == "a1"
    assert "2 insider" in sig.thesis
    assert sig.dedup_key.startswith("insider_cluster:ACME:2026-W")


def test_single_insider_or_small_value_ignored(tmp_path: Path) -> None:
    db = db_at(tmp_path)
    add_tx(db, acc="b1", ticker="ONE", owner=1, shares="10000", price="50", accepted=NOW - timedelta(days=1))
    add_tx(db, acc="c1", ticker="TINY", owner=1, shares="100", price="20", accepted=NOW - timedelta(days=1))
    add_tx(db, acc="c2", ticker="TINY", owner=2, shares="100", price="20", accepted=NOW - timedelta(days=1))
    assert find_insider_clusters(db, NOW) == []


def test_filters_plans_sales_penny_and_non_insiders(tmp_path: Path) -> None:
    db = db_at(tmp_path)
    for i, kw in enumerate(
        [
            {"plan": True},
            {"code": "S"},
            {"price": "2"},
            {"officer": False, "title": ""},
        ]
    ):
        base = {
            "acc": f"x{i}",
            "ticker": "FILT",
            "owner": 10 + i,
            "shares": "10000",
            "price": "40",
            "accepted": NOW - timedelta(days=1),
        }
        base.update(kw)
        add_tx(db, **base)  # type: ignore[arg-type]
    add_tx(
        db, acc="ok", ticker="FILT", owner=99, shares="10000", price="40", accepted=NOW - timedelta(days=1)
    )
    assert find_insider_clusters(db, NOW) == []
    loose = InsiderClusterParams(exclude_10b5_1=False)
    assert [s.ticker for s in find_insider_clusters(db, NOW, loose)] == ["FILT"]


def test_point_in_time_and_lookback(tmp_path: Path) -> None:
    db = db_at(tmp_path)
    add_tx(db, acc="f1", ticker="FUT", owner=1, shares="5000", price="30", accepted=NOW - timedelta(days=1))
    add_tx(
        db, acc="f2", ticker="FUT", owner=2, shares="5000", price="30", accepted=NOW + timedelta(minutes=1)
    )
    add_tx(db, acc="o1", ticker="OLD", owner=1, shares="5000", price="30", accepted=NOW - timedelta(days=40))
    add_tx(db, acc="o2", ticker="OLD", owner=2, shares="5000", price="30", accepted=NOW - timedelta(days=1))
    assert find_insider_clusters(db, NOW) == []
    later = NOW + timedelta(minutes=2)
    assert [s.ticker for s in find_insider_clusters(db, later)] == ["FUT"]
    assert date(2026, 1, 1) < later.date()


def test_dataset_timestamp_visible_only_from_next_session(tmp_path: Path) -> None:
    from trader.broker.base import NEW_YORK
    from trader.data.edgar.datasets import end_of_filing_day

    db = db_at(tmp_path)
    filed = date(2026, 11, 23)
    for owner in (1, 2):
        add_tx(
            db,
            acc=f"d{owner}",
            ticker="DSET",
            owner=owner,
            shares="5000",
            price="30",
            accepted=end_of_filing_day(filed),
        )
    same_day_close = datetime(2026, 11, 23, 16, tzinfo=NEW_YORK).astimezone(UTC)
    next_close = datetime(2026, 11, 24, 16, tzinfo=NEW_YORK).astimezone(UTC)
    assert find_insider_clusters(db, same_day_close) == []
    assert [s.ticker for s in find_insider_clusters(db, next_close)] == ["DSET"]


# ------------------------------------------------- data quality, freshness, cooldown


def _flag(db: Database, acc: str, **flags: bool) -> None:
    from sqlalchemy import update

    with db.session() as s:
        s.execute(update(InsiderTransactionRow).where(InsiderTransactionRow.accession == acc).values(**flags))


def _pair(db: Database, ticker: str, newest: datetime) -> None:
    add_tx(
        db,
        acc=f"{ticker}-1",
        ticker=ticker,
        owner=1,
        shares="4000",
        price="30",
        accepted=newest - timedelta(days=1),
    )
    add_tx(db, acc=f"{ticker}-2", ticker=ticker, owner=2, shares="4000", price="30", accepted=newest)


def test_plan_offering_and_converted_purchases_do_not_form_clusters(tmp_path: Path) -> None:
    db = db_at(tmp_path)
    for ticker, flag in (("ESPP", "plan_purchase"), ("IPO", "offering_purchase"), ("ADR", "converted_price")):
        _pair(db, ticker, NOW - timedelta(hours=3))
        _flag(db, f"{ticker}-2", **{flag: True})
    _pair(db, "REAL", NOW - timedelta(hours=3))
    assert [s.ticker for s in find_insider_clusters(db, NOW)] == ["REAL"]
    loose = InsiderClusterParams(
        exclude_plan_purchases=False, exclude_offering_purchases=False, exclude_converted_prices=False
    )
    assert [s.ticker for s in find_insider_clusters(db, NOW, loose)] == ["ADR", "ESPP", "IPO", "REAL"]


def test_only_fresh_clusters_are_proposed(tmp_path: Path) -> None:
    db = db_at(tmp_path)
    now = datetime(2026, 11, 30, 14, 0, tzinfo=UTC)  # Monday 09:00 New York, before the open
    _pair(db, "FRI", datetime(2026, 11, 27, 21, 0, tzinfo=UTC))  # Friday 16:00 NY, after the early close
    _pair(db, "THU", datetime(2026, 11, 25, 15, 0, tzinfo=UTC))  # Wednesday morning: 2 sessions closed since
    assert [s.ticker for s in find_insider_clusters(db, now)] == ["FRI"]
    assert {
        s.ticker for s in find_insider_clusters(db, now, InsiderClusterParams(max_stale_sessions=None))
    } == {
        "FRI",
        "THU",
    }


def test_ticker_not_proposed_again_within_cooldown(tmp_path: Path) -> None:
    from trader.db import SignalRow

    db = db_at(tmp_path)
    _pair(db, "ACME", NOW - timedelta(hours=2))
    (first,) = find_insider_clusters(db, NOW)
    with db.session() as s:
        s.add(
            SignalRow(
                id="x1",
                created_at=NOW - timedelta(days=10),
                updated_at=NOW - timedelta(days=10),
                source="insider_cluster",
                ticker="ACME",
                side="BUY",
                horizon_days=60,
                conviction=D("0.6"),
                stop_loss_pct=D("0.1"),
                thesis="t",
                evidence="[]",
                dedup_key="insider_cluster:ACME:old",
                status="REJECTED",
            )
        )
    assert find_insider_clusters(db, NOW) == []
    assert find_insider_clusters(db, NOW + timedelta(days=21), InsiderClusterParams(max_stale_sessions=None))
    assert first.ticker == "ACME"


def test_horizon_in_sessions_skips_holidays(tmp_path: Path) -> None:
    db = db_at(tmp_path)
    now = datetime(2026, 11, 25, 22, 0, tzinfo=UTC)  # Wednesday after the close
    _pair(db, "ACME", now - timedelta(hours=1))
    (sig,) = find_insider_clusters(db, now, InsiderClusterParams(horizon_sessions=3))
    # Entry Friday 27/11 (Thanksgiving closed); 3rd session is Tuesday 1/12 -> 4 calendar days.
    assert sig.horizon_days == 4


def test_load_params_from_yaml(tmp_path: Path) -> None:
    import pytest

    from trader.signals.insider import load_params

    path = tmp_path / "signals.yaml"
    assert load_params(path) == InsiderClusterParams()  # missing file: defaults
    path.write_text(
        "insider_cluster:\n  min_total_value: 500000\n  stop_loss_pct: 0.25\n  horizon_sessions: 60\n"
    )
    p = load_params(path)
    assert p.min_total_value == D("500000") and p.stop_loss_pct == D("0.25") and p.horizon_sessions == 60
    assert isinstance(p.stop_loss_pct, D)
    path.write_text("insider_cluster:\n  min_totl_value: 1\n")
    with pytest.raises(ValueError, match="unknown"):
        load_params(path)
    path.write_text("insider_cluster:\n  stop_loss_pct: 1.5\n")
    with pytest.raises(ValueError, match="stop_loss_pct"):
        load_params(path)


def test_repository_signal_config_is_the_preregistered_hypothesis() -> None:
    from trader.config import Settings, load_risk_limits
    from trader.signals.insider import load_params

    s = Settings(_env_file=None)  # type: ignore[call-arg]
    p = load_params(s.signals_config_path)
    assert (p.min_insiders, p.min_total_value, p.horizon_sessions, p.stop_loss_pct) == (
        2,
        D("500000"),
        60,
        D("0.25"),
    )
    limits = load_risk_limits(s.risk_config_path)  # without the private restricted list
    assert limits.min_stop_loss_pct <= p.stop_loss_pct <= limits.max_stop_loss_pct  # not clamped by sizing


def test_rows_with_unread_footnotes_are_not_trusted(tmp_path: Path) -> None:
    db = db_at(tmp_path)
    _pair(db, "ACME", NOW - timedelta(hours=3))
    _flag(db, "ACME-2", footnotes_parsed=False)
    assert find_insider_clusters(db, NOW) == []
    assert find_insider_clusters(db, NOW, InsiderClusterParams(require_parsed_footnotes=False))


def test_cooldown_ignores_signals_from_the_future(tmp_path: Path) -> None:
    from trader.db import SignalRow

    db = db_at(tmp_path)
    _pair(db, "ACME", NOW - timedelta(hours=2))
    with db.session() as s:
        s.add(
            SignalRow(
                id="later",
                created_at=NOW + timedelta(days=1),
                updated_at=NOW + timedelta(days=1),
                source="insider_cluster",
                ticker="ACME",
                side="BUY",
                horizon_days=60,
                conviction=D("0.6"),
                stop_loss_pct=D("0.1"),
                thesis="t",
                evidence="[]",
                dedup_key="insider_cluster:ACME:later",
                status="PROPOSED",
            )
        )
    assert [s.ticker for s in find_insider_clusters(db, NOW)] == ["ACME"]


def test_default_variants_pin_original_parameters(tmp_path: Path) -> None:
    from trader.research.insider_study import default_variants

    db = db_at(tmp_path)
    # A cluster that is weeks old and partly bought in an offering: the original study counted it,
    # the filtered re-run must not.
    _pair(db, "OLD", NOW - timedelta(days=10))
    _flag(db, "OLD-2", offering_purchase=True)
    original = {v.name: v for v in default_variants(db)}
    filtered = {v.name: v for v in default_variants(db, filtered=True)}
    assert [s.ticker for s in original["A"].generator(NOW)] == ["OLD"]
    assert filtered["A"].generator(NOW) == []

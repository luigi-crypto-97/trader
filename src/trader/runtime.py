"""Wiring: build every component from ``Settings``."""

from __future__ import annotations

import logging
import os
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

from trader.approval.telegram import TelegramBot
from trader.audit import AuditLog
from trader.broker.base import NEW_YORK, Broker
from trader.broker.commissions import IbkrTieredUS
from trader.broker.simulated import SimulatedBroker
from trader.config import MAX_DELAYED_LAG_SECONDS, RiskLimits, Settings
from trader.db import Database
from trader.domain import Signal
from trader.pipeline import TradingSystem
from trader.signals.llm import AnalysisOutcome

log = logging.getLogger(__name__)

SIM_STATE_KEY = "sim_broker"
DAILY_INGEST_KEY = "edgar_daily_ingest_done"
BACKFILL_KEY = "edgar_backfill_days_done"
BACKFILL_DAYS = 35  # covers the 30-day insider lookback with margin


@dataclass
class Runtime:
    settings: Settings
    db: Database
    audit: AuditLog
    limits: RiskLimits
    broker: Broker
    system: TradingSystem
    telegram: TelegramBot | None = None
    clock: Callable[[], datetime] = field(default=lambda: datetime.now(UTC))

    def save(self) -> None:
        if isinstance(self.broker, SimulatedBroker):
            self.db.kv_set(SIM_STATE_KEY, self.broker.to_state())

    def close(self) -> None:
        self.save()
        close = getattr(self.broker, "close", None)
        if callable(close):
            close()

    # ------------------------------------------------------------- data
    def edgar(self) -> object:
        from trader.data.edgar.client import EdgarClient
        from trader.data.edgar.ingest import EdgarIngestor

        if not self.settings.sec_user_agent:
            raise RuntimeError("Set TRADER_SEC_USER_AGENT (e.g. 'Nome Cognome contatto@dominio') in .env")
        return EdgarIngestor(EdgarClient(self.settings.sec_user_agent), self.db, clock=self.clock)

    def ingest(
        self, *, latest: bool = True, day: date | None = None, deadline: float | None = None
    ) -> dict[str, object]:
        from trader.data.edgar.ingest import EdgarIngestor

        ing = self.edgar()
        assert isinstance(ing, EdgarIngestor)
        if day:
            report = ing.ingest_day(day, deadline=deadline)
        elif latest:
            report = ing.ingest_latest(deadline=deadline)
        else:
            return {}
        self.audit.record(
            "ingest",
            {"day": str(day), "latest": latest, "stored": report.stored, "errors": len(report.errors)},
            ts=self.clock(),
        )
        return report.__dict__

    def ingest_previous_day_once(self, deadline: float | None = None) -> dict[str, object] | None:
        """Complete yesterday's filings from the master index once per day (catches what the
        intraday feed missed)."""
        today = self.clock().date()
        if self.db.kv_get(DAILY_INGEST_KEY) == today.isoformat():
            return None
        prev = today - timedelta(days=1)
        while prev.weekday() >= 5:
            prev -= timedelta(days=1)
        result = self.ingest(day=prev, deadline=deadline)
        # An empty or missing index (EDGAR answers 403 for files it does not have) is retried on the
        # next cycle instead of silently marking the day as complete.
        # Filings that failed to download are retried; parse errors are permanent and do not block.
        found = (
            int(str(result.get("candidates", 0) or 0)) > 0
            or int(str(result.get("already_stored", 0) or 0)) > 0
        )
        if found and not result.get("download_errors") and not result.get("deferred"):
            self.db.kv_set(DAILY_INGEST_KEY, today.isoformat())
        return result

    def backfill_lookback_once(
        self, *, days: int = BACKFILL_DAYS, deadline: float | None = None
    ) -> dict[str, object] | None:
        """Fill the insider lookback window one EDGAR day at a time (Form 4 only).

        On a fresh installation the database is empty and clusters, which need several purchases
        over 30 days, would stay invisible for weeks. Each call ingests the newest missing day
        within ``deadline`` and remembers completed days; yesterday is left to
        ``ingest_previous_day_once``. Returns None when the window is complete."""
        from trader.data.edgar.client import EdgarClient
        from trader.data.edgar.ingest import EdgarIngestor

        if not self.settings.sec_user_agent:
            return None
        today = self.clock().date()
        window = [today - timedelta(days=i) for i in range(2, days + 1)]
        keep = {d.isoformat() for d in window}
        done = {d for d in (self.db.kv_get(BACKFILL_KEY) or []) if d in keep}
        todo = [d for d in window if d.weekday() < 5 and d.isoformat() not in done]
        if not todo:
            return None
        day = todo[0]
        ing = EdgarIngestor(EdgarClient(self.settings.sec_user_agent), self.db, clock=self.clock, workers=4)
        report = ing.ingest_day(day, forms={"4"}, deadline=deadline)
        # A missing index (EDGAR closed that day) counts as complete: nothing will ever appear.
        if not report.download_errors and not report.deferred:
            done.add(day.isoformat())
        self.db.kv_set(BACKFILL_KEY, sorted(done))
        self.audit.record(
            "ingest.backfill",
            {
                "day": day.isoformat(),
                "stored": report.stored,
                "deferred": report.deferred,
                "left": len(todo) - 1,
            },
            ts=self.clock(),
        )
        return {
            "day": day.isoformat(),
            "stored": report.stored,
            "deferred": report.deferred,
            "left": len(todo),
        }

    def update_prices_once(
        self, *, days: int = 35, deadline: float | None = None
    ) -> dict[str, object] | None:
        """Keep the Massive daily price cache current (ADV fallback, forward test): fetch missing
        weekdays up to yesterday, newest first, while time is left (free plan: 5 calls/minute)."""
        if not os.environ.get("TRADER_MASSIVE_API_KEY"):
            return None
        from trader.data.prices import MassiveClient, PriceCache, PriceDataError

        cache = PriceCache(self.settings.massive_cache_dir)
        today = self.clock().astimezone(NEW_YORK).date()
        todo = [
            d
            for d in (today - timedelta(days=i) for i in range(1, days + 1))
            if d.weekday() < 5 and not cache.has(d)
        ]
        if not todo:
            return None
        client = MassiveClient()
        fetched: list[str] = []
        for d in todo:
            if deadline is not None and time.monotonic() + 20 > deadline:
                break
            try:
                cache.write(d, client.grouped_daily(d))
            except PriceDataError as exc:  # e.g. the latest day is not served yet on the free plan
                log.info("prices for %s not available yet: %s", d, exc)
                continue
            fetched.append(d.isoformat())
        return {"fetched": fetched, "left": len(todo) - len(fetched)}

    # ---------------------------------------------------------- signals
    def _record_llm_outcome(self, outcome: AnalysisOutcome) -> None:
        self.audit.record(
            "llm.analysis",
            {
                "accession": outcome.accession,
                "stage": outcome.stage,
                "note": outcome.note[:2000],
                "usage": outcome.usage,
            },
            ts=self.clock(),
        )

    def generate_signals(
        self, *, use_llm: bool | None = None, deadline: float | None = None
    ) -> list[tuple[Signal, bool]]:
        from trader.signals.insider import find_insider_clusters, load_params

        now = self.clock()
        params = load_params(self.settings.signals_config_path)
        produced: list[Signal] = list(find_insider_clusters(self.db, now, params))
        llm = self.settings.llm_enabled if use_llm is None else use_llm
        if llm:
            from trader.signals.llm import AnthropicJsonCaller, FilingAnalyzer, analyze_recent_8k

            analyzer = FilingAnalyzer(
                AnthropicJsonCaller(),
                triage_model=self.settings.llm_triage_model,
                analysis_model=self.settings.llm_analysis_model,
                analysis_effort=self.settings.llm_analysis_effort,
                max_chars=self.settings.llm_max_filing_chars,
                min_conviction=float(self.limits.min_conviction),
            )
            produced += analyze_recent_8k(
                self.db,
                analyzer,
                now,
                on_outcome=self._record_llm_outcome,
                is_excluded=self.limits.is_restricted,  # private list: never sent to the model
                budget_seconds=120.0 if deadline is None else max(0.0, deadline - time.monotonic()),
            )
        tradable = [s for s in produced if not self.limits.is_restricted(s.ticker)]  # private list
        return [(s, self.system.submit_signal(s)) for s in tradable]


ADV_SESSIONS = 20


ADV_MAX_AGE_DAYS = 7  # the newest cached session must be this recent (calendar days)


def cached_adv(
    cache_dir: Path,
    sessions: int = ADV_SESSIONS,
    *,
    clock: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> Callable[[str], Decimal | None]:
    """Average dollar volume over the last ``sessions`` cached Massive sessions; None with fewer
    than half of them or when the cache is stale (newest session older than ADV_MAX_AGE_DAYS).
    Used when the broker serves no daily history. Only closed sessions are ever cached."""
    from trader.data.prices import PriceCache

    def adv(ticker: str) -> Decimal | None:
        cache = PriceCache(cache_dir)
        today = clock().astimezone(NEW_YORK).date()
        days = [d for d in cache.days() if d < today]
        if not days or (today - days[-1]).days > ADV_MAX_AGE_DAYS:
            return None
        values: list[Decimal] = []
        for day in reversed(days[-(sessions + 10) :]):
            bar = cache.read(day, {ticker}).get(ticker)
            if bar is not None and bar.volume and bar.close:
                values.append(bar.close * bar.volume)
            if len(values) == sessions:
                break
        if len(values) < sessions // 2:
            return None
        return sum(values, Decimal("0")) / len(values)

    return adv


ECB_TIMEOUT = 5.0  # seconds per ECB request from the trading loop
ECB_RETRY = 600.0  # seconds before retrying a failed rate lookup


def ecb_usd_per(
    db: Database,
    *,
    clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    monotonic: Callable[[], float] = time.monotonic,
) -> Callable[[str], Decimal | None]:
    """USD per one unit of ``currency`` at the ECB reference rate of the day (cached in the
    database); None when no rate can be obtained. Never raises; a failure is retried after
    ECB_RETRY seconds, so an unreachable ECB costs at most one short request per period."""
    import httpx

    from trader.data.fx import EcbClient, FxRates

    fx = FxRates(db, EcbClient(httpx.Client(timeout=ECB_TIMEOUT)))
    memo: dict[tuple[str, date], Decimal] = {}
    failed_at: dict[str, float] = {}

    def usd_per(currency: str) -> Decimal | None:
        cur = currency.upper()
        day = clock().date()
        if (cur, day) in memo:
            return memo[(cur, day)]
        if cur in failed_at and monotonic() - failed_at[cur] < ECB_RETRY:
            return None
        try:
            usd = fx.rate("USD", day)  # USD per 1 EUR
            memo[(cur, day)] = usd if cur == "EUR" else usd / fx.rate(cur, day)
        except Exception as exc:  # network, ECB format, missing rate: never break the account
            failed_at[cur] = monotonic()
            # The last rate already cached (up to 10 days) keeps equity stable while the ECB is down.
            usd_c, cur_c = fx.cached_rate("USD", day), fx.cached_rate(cur, day)
            if usd_c is not None and cur_c is not None:
                log.warning("ECB unreachable (%s): using the last cached %s rate", type(exc).__name__, cur)
                return usd_c / cur_c
            log.warning("no ECB rate for %s: %s", cur, type(exc).__name__)
            return None
        failed_at.pop(cur, None)
        return memo[(cur, day)]

    return usd_per


def build_runtime(settings: Settings | None = None) -> Runtime:
    settings = settings or Settings()
    db = Database(settings.db_url)
    audit = AuditLog(db)
    # Delayed quotes are never accepted unless the IBKR branch below verifies a paper-only session.
    limits = settings.risk_limits().model_copy(update={"accept_delayed_quotes": False})
    commissions = IbkrTieredUS()
    clock: Callable[[], datetime] = lambda: datetime.now(UTC)  # noqa: E731
    broker: Broker
    if settings.broker == "sim":
        state = db.kv_get(SIM_STATE_KEY)
        if state:
            broker = SimulatedBroker.from_state(
                state, clock=clock, commissions=commissions, slippage_bps=settings.sim_slippage_bps
            )
        else:
            broker = SimulatedBroker(
                settled_cash=settings.sim_initial_cash,
                clock=clock,
                commissions=commissions,
                slippage_bps=settings.sim_slippage_bps,
            )
    else:
        from trader.broker.ibkr import IbkrBroker

        ibkr = IbkrBroker.connect(
            settings.ibkr_host,
            settings.ibkr_port,
            settings.ibkr_client_id,
            settings.ibkr_account,
            settings.ibkr_market_data_type,
        )
        ibkr.adv_fallback = cached_adv(settings.massive_cache_dir, clock=clock)
        if ibkr.is_paper_only():
            # IBKR paper accounts cannot convert currencies: value EUR (or other) cash in USD.
            ibkr.paper_usd_per = ecb_usd_per(db, clock=clock)
        if settings.paper_accept_delayed_data:
            if ibkr.is_paper_only():
                ibkr.use_delayed_data()
                limits = limits.model_copy(
                    update={
                        "accept_delayed_quotes": True,
                        "delayed_quote_lag_seconds": MAX_DELAYED_LAG_SECONDS,
                    }
                )
                log.info("paper account %s: delayed quotes accepted for entries", ibkr.trading_account())
            else:
                log.warning(
                    "TRADER_PAPER_ACCEPT_DELAYED_DATA ignored: accounts %s are not all paper accounts",
                    ibkr.managed_accounts() or "(none)",
                )
        broker = ibkr
    telegram = None
    if settings.telegram_bot_token and settings.telegram_chat_id:
        telegram = TelegramBot(settings.telegram_bot_token.get_secret_value(), settings.telegram_chat_id, db)
    system = TradingSystem(
        db=db,
        broker=broker,
        limits=limits,
        commissions=commissions,
        audit=audit,
        approval_mode=settings.approval_mode,
        notifier=telegram,
        clock=clock,
    )
    if settings.llm_enabled and not os.environ.get("ANTHROPIC_API_KEY"):
        log.warning("LLM enabled but ANTHROPIC_API_KEY not set; the SDK will try other credential sources")
    return Runtime(
        settings=settings,
        db=db,
        audit=audit,
        limits=limits,
        broker=broker,
        system=system,
        telegram=telegram,
        clock=clock,
    )

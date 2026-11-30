"""Forward test of the hypothesis declared on 25/11/2026 (docs/research/fase2-holdout.md).

The events are the signals the production system actually proposed, timed at their ``created_at``
(when they were queued), so the test only uses data that did not exist when the hypothesis was
written. Entry at the next session open, exit at the close of the ``horizon``-th session, excess
return against a same-size benchmark (IWM). Criterion fixed in advance: positive mean excess with
a month-clustered t-statistic >= 2 after at least 6 months of new data.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from typing import Any

from trader.backtest.engine import PriceData, TimedSignal
from trader.marketdata import SplitMap
from trader.research.insider_study import EventBuilder, StudyConfig, report_block

DECLARED_ON = date(2026, 11, 25)
# Operational definition completed on 30/11 (footnote filter, freshness, cooldown) before any event:
# only signals proposed from that day on belong to the forward test.
DEFINED_ON = date(2026, 11, 30)
MIN_MONTHS = 6
MIN_T = 2.0


@dataclass(frozen=True)
class ForwardConfig:
    start: date
    end: date
    horizon: int = 60
    benchmark: str = "IWM"
    min_gap_days: int = 30

    def study(self) -> StudyConfig:
        horizons = tuple(sorted({5, 20, self.horizon}))
        return StudyConfig(
            start=self.start,
            end=self.end,
            split=self.start,  # everything is out of sample
            horizons=horizons,
            primary_horizon=self.horizon,
            min_gap_days=self.min_gap_days,
            benchmark=self.benchmark,
        )


def verdict(block: dict[str, Any], horizon: int) -> tuple[str, str]:
    """('passed' | 'failed' | 'pending', explanation) for the pre-registered criterion."""
    h = block.get(f"h{horizon}", {})
    months = int(h.get("months_n", 0) or 0)
    mean = h.get("months_mean")
    t = h.get("months_t_stat")
    if months < MIN_MONTHS:
        return (
            "pending",
            f"{months} mesi con eventi osservabili a {horizon} sedute (servono almeno {MIN_MONTHS})",
        )
    if mean is not None and t is not None and mean > 0 and t >= MIN_T:
        return "passed", f"media mensile {mean:+.2%}, t {t:.2f} su {months} mesi"
    shown_mean = f"{mean:+.2%}" if mean is not None else "n/d"
    shown_t = f"{t:.2f}" if t is not None else "n/d"
    return (
        "failed",
        f"media mensile {shown_mean}, t {shown_t} su {months} mesi (serve media > 0 e t >= {MIN_T})",
    )


def evaluate_forward(
    timed: Sequence[TimedSignal], prices: PriceData, cfg: ForwardConfig, splits: SplitMap | None = None
) -> dict[str, Any]:
    if cfg.start < DEFINED_ON:
        raise ValueError(f"the forward test only uses signals proposed from {DEFINED_ON.isoformat()} on")
    study = cfg.study()
    usable = [t for t in timed if study.start <= t.available_at.date() <= study.end]
    events, drops = EventBuilder(prices, study, splits).build(usable)
    block = report_block(events, study)
    status, why = verdict(block, cfg.horizon)
    return {
        "config": {k: str(v) for k, v in cfg.__dict__.items()},
        "signals": len(usable),
        "events": len(events),
        "dropped": drops,
        "stats": block,
        "verdict": status,
        "explanation": why,
        "event_list": [
            {
                "ticker": e.ticker,
                "available_at": e.available_at.isoformat(),
                "entry_day": e.entry_day.isoformat(),
                "entry_price": str(e.entry_price),
                **{f"excess_{h}": e.excess(h) for h in study.horizons},
            }
            for e in events
        ],
    }


def _pct(x: float | None) -> str:
    return "—" if x is None else f"{x:+.2%}".replace(".", ",")


def render_forward_markdown(result: dict[str, Any]) -> str:
    cfg = result["config"]
    h = int(cfg["horizon"])
    label = {"passed": "**SUPERATO**", "failed": "**NON SUPERATO**", "pending": "in corso"}[result["verdict"]]
    lines = [
        "# Forward test del segnale insider (ipotesi del 25/11/2026)",
        "",
        f"Periodo: {cfg['start']} → {cfg['end']} · benchmark: {cfg['benchmark']} · orizzonte: {h} sedute",
        "",
        f"Esito del criterio: {label}: {result['explanation']}.",
        "",
        f"Segnali proposti dal sistema: {result['signals']} · eventi: {result['events']} · "
        f"scartati: {result['dropped'] or 'nessuno'}",
        "",
        "| Orizzonte | Eventi osservabili | Media | Mediana | % positivi | Mesi | Media mensile "
        "| t mensile |",
        "|---|---|---|---|---|---|---|---|",
    ]
    for key, block in result["stats"].items():
        if not key.startswith("h"):
            continue
        ex = block["excess"]
        hit = ex.get("hit_rate")
        t_stat = block.get("months_t_stat")
        lines.append(
            "| "
            + " | ".join(
                [
                    f"{key[1:]} sedute",
                    str(int(ex.get("n", 0))),
                    _pct(ex.get("mean")),
                    _pct(ex.get("median")),
                    "—" if hit is None else f"{hit:.0%}",
                    str(int(block.get("months_n", 0) or 0)),
                    _pct(block.get("months_mean")),
                    "—" if t_stat is None else f"{t_stat:.2f}".replace(".", ","),
                ]
            )
            + " |"
        )
    lines += [
        "",
        "Gli eventi più recenti entrano nel calcolo solo quando la loro finestra è completa.",
        "Il criterio è stato fissato prima di raccogliere questi dati e non va modificato.",
        "",
    ]
    return "\n".join(lines)

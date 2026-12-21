"""Conditional verification of shock templates on historical event windows.

A shock scenario ("a large seller hits the book") is not a forecast that
a shock will happen this week, so scoring it against whatever the last
20 trading days were is a category error: a crash simulation should not
match a calm month. The right question is conditional:

    Given that an event of this class happened, does the shock template
    describe the following window better than the no-shock baseline?

``detect_events`` finds event windows per class from observed closes
with fixed, pre-declared rules (below). ``run_shock_backtest`` simulates
each scenario template from the close before the event and scores its
ensemble against the realized window, next to the no-shock baseline
simulator and climatology.

Selecting windows by their outcome is legitimate here because the claim
being tested is conditional on the event. It would be leakage for an
unconditional forecast, which is why these results never feed the
baseline trust decision.

Event rules. ``z`` is a daily log return divided by the standard
deviation of the 60 returns before the origin:

- sell_shock:        event-day z <= -4
- earn_gap_down:     event-day z <= -4, next 5 days sum to <= 0
- earn_gap_snapback: event-day z <= -4, next 5 days recover >= 50% of the drop
- sector_flash:      event-day z <= -4, next day recovers >= 25% of the drop
- macro_slide:       two consecutive days with z <= -2.5
- volatility_spike:  5-day realized vol >= 2.5x trailing, no day with z <= -4
- rate_shock:        10-day return <= -3 sigma * sqrt(10), no day with z <= -4

The thresholds were fixed on 2026-12-21 before any template was scored.
"""

from __future__ import annotations

import math
from concurrent.futures import ProcessPoolExecutor
from typing import Any, Sequence

import numpy as np
import yaml

from eve_miro.core.evaluation.market_backtest import (
    Climatology,
    GroundingRule,
    SimForecaster,
    evaluate_origin,
)
from eve_miro.core.evaluation.scoring import TARGETS, diebold_mariano, skill_score
from eve_miro.paths import REPO_ROOT
from marketsim.fastsim import Shock

EVENT_CLASSES: tuple[str, ...] = (
    "sell_shock",
    "volatility_spike",
    "rate_shock",
    "earn_gap_down",
    "earn_gap_snapback",
    "sector_flash",
    "macro_slide",
)

# Scenario file that carries the template for each class.
CLASS_SCENARIO: dict[str, str] = {
    "sell_shock": "sell_shock_001",
    "volatility_spike": "vol_spike_001",
    "rate_shock": "rate_shock_001",
    "earn_gap_down": "earn_gap_down_001",
    "earn_gap_snapback": "earn_gap_snapback_001",
    "sector_flash": "sector_flash_001",
    "macro_slide": "macro_slide_001",
}

Z_WINDOW = 60
MIN_HISTORY = 504
MIN_EVENT_DATES = 10
ALPHA = 0.05


def _classes_at(rets: np.ndarray, c: int) -> list[str]:
    """Event classes that fire with origin close index ``c``."""
    sd = float(np.std(rets[c - Z_WINDOW : c], ddof=1))
    if not (sd > 0):
        return []
    r1 = float(rets[c])
    z1 = r1 / sd
    out: list[str] = []
    if z1 <= -4.0:
        out.append("sell_shock")
        next5 = float(np.sum(rets[c + 1 : c + 6]))
        if next5 <= 0.0:
            out.append("earn_gap_down")
        if next5 >= 0.5 * abs(r1):
            out.append("earn_gap_snapback")
        if float(rets[c + 1]) >= 0.25 * abs(r1):
            out.append("sector_flash")
    if z1 <= -2.5 and float(rets[c + 1]) / sd <= -2.5:
        out.append("macro_slide")
    z5 = rets[c : c + 5] / sd
    if float(np.std(rets[c : c + 5], ddof=1)) >= 2.5 * sd and float(z5.min()) > -4.0:
        out.append("volatility_spike")
    z10 = rets[c : c + 10] / sd
    if float(np.sum(rets[c : c + 10])) <= -3.0 * sd * math.sqrt(10) and float(z10.min()) > -4.0:
        out.append("rate_shock")
    return out


def detect_events(
    closes: dict[str, Sequence[tuple[str, float]]],
    *,
    start: str,
    horizon: int = 20,
) -> list[dict[str, Any]]:
    """All (class, ticker, origin) events on or after ``start``.

    Within one ticker and class, events closer than ``horizon`` days to
    the previous one are dropped so windows do not overlap.
    """
    events: list[dict[str, Any]] = []
    for ticker, rows in sorted(closes.items()):
        rows = sorted((str(d)[:10], float(c)) for d, c in rows)
        dates = [d for d, _ in rows]
        rets = np.diff(np.log(np.array([c for _, c in rows], dtype=float)))
        last_by_class: dict[str, int] = {}
        for c in range(max(MIN_HISTORY, Z_WINDOW), len(rets) - horizon + 1):
            if dates[c] < start:
                continue
            for sclass in _classes_at(rets, c):
                if c - last_by_class.get(sclass, -10**9) < horizon:
                    continue
                last_by_class[sclass] = c
                events.append(
                    {
                        "scenario_class": sclass,
                        "ticker": ticker,
                        "origin_index": c,
                        "origin": dates[c],
                        "event_day": dates[c + 1],
                        "event_return": float(rets[c]),
                    }
                )
    return events


def template_shocks(scenario: str) -> tuple[Shock, ...]:
    """Shocks of a scenario template, primary symbol only."""
    path = REPO_ROOT / "experiments" / "market" / f"{scenario}.yaml"
    if not path.is_file():
        raise FileNotFoundError(f"missing scenario definition {path}")
    doc = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    symbols = [str(s) for s in ((doc.get("conditions") or {}).get("symbols") or [])]
    primary = symbols[0] if symbols else None
    shocks: list[Shock] = []
    for raw in doc.get("interventions") or []:
        extra = dict(raw.get("extra") or {})
        sym = extra.get("symbol")
        targets = [str(s) for s in (extra.get("symbols") or [])]
        if sym is not None and primary is not None and str(sym) != primary:
            continue
        if targets and primary is not None and primary not in targets:
            continue
        shock = Shock.from_intervention(raw)
        if shock is not None:
            shocks.append(shock)
    return tuple(shocks)


def _score_event(job: dict[str, Any]) -> list[dict[str, Any]]:
    rows = evaluate_origin(
        ticker=job["ticker"],
        ticker_index=job["ticker_index"],
        returns=job["returns"],
        origin_index=job["origin_index"],
        origin_date=job["origin"],
        horizon=job["horizon"],
        members=job["members"],
        forecasters=job["forecasters"],
    )
    for r in rows:
        r["scenario_class"] = job["scenario_class"]
    return rows


def _subsample(events: list[dict[str, Any]], k: int) -> list[dict[str, Any]]:
    """Deterministic, date-spread subsample of at most ``k`` events."""
    if len(events) <= k:
        return events
    events = sorted(events, key=lambda e: (e["origin"], e["ticker"]))
    idx = np.linspace(0, len(events) - 1, k).round().astype(int)
    return [events[i] for i in sorted(set(idx.tolist()))]


def _date_mean(rows: list[dict[str, Any]], model: str, target: str) -> dict[str, float]:
    acc: dict[str, list[float]] = {}
    for r in rows:
        if r["model"] == model and r["target"] == target:
            acc.setdefault(r["origin"], []).append(r["crps"])
    return {d: float(np.mean(v)) for d, v in acc.items()}


def summarize_class(rows: list[dict[str, Any]], *, holdout_start: str) -> dict[str, Any]:
    """Template vs no-shock baseline for one class, clustered by date."""
    n_events = len({(r["ticker"], r["origin"]) for r in rows})
    dates = sorted({r["origin"] for r in rows})
    targets: dict[str, Any] = {}
    for target in TARGETS:
        tm = _date_mean(rows, "template", target)
        bm = _date_mean(rows, "baseline_sim", target)
        cm = _date_mean(rows, "climatology", target)
        common = sorted(set(tm) & set(bm) & set(cm))
        if not common:
            continue
        a = [tm[d] for d in common]
        b = [bm[d] for d in common]
        c = [cm[d] for d in common]
        dm = diebold_mariano(a, b)
        sel = [r for r in rows if r["model"] == "template" and r["target"] == target]
        hold = [d for d in common if d >= holdout_start]
        targets[target] = {
            "n_dates": len(common),
            "template_mean_crps": float(np.mean(a)),
            "baseline_mean_crps": float(np.mean(b)),
            "climatology_mean_crps": float(np.mean(c)),
            "skill_vs_baseline": skill_score(a, b),
            "skill_vs_climatology": skill_score(a, c),
            "p_better_than_baseline": dm.p_a_better,
            "coverage80": float(np.mean([r["covered"] for r in sel])),
            "holdout_n_dates": len(hold),
            "holdout_skill_vs_baseline": (
                skill_score([tm[d] for d in hold], [bm[d] for d in hold]) if hold else None
            ),
        }
    dd = targets.get("max_drawdown") or {}
    p = dd.get("p_better_than_baseline")
    if len(dates) < MIN_EVENT_DATES or p is None:
        verdict = "INSUFFICIENT_EVENTS"
    elif p < ALPHA:
        verdict = "DESCRIBES_EVENTS"
    elif (1.0 - p) < ALPHA:
        verdict = "WORSE_THAN_NO_SHOCK"
    else:
        verdict = "NO_EVIDENCE"
    return {
        "n_events": n_events,
        "n_dates": len(dates),
        "first_event": dates[0] if dates else None,
        "last_event": dates[-1] if dates else None,
        "targets": targets,
        "verdict": verdict,
        "verdict_basis": (
            "max_drawdown CRPS of the shock template vs the no-shock baseline "
            f"simulator on event windows, Diebold-Mariano at {ALPHA}, "
            f"minimum {MIN_EVENT_DATES} event dates"
        ),
    }


def run_shock_backtest(
    closes: dict[str, Sequence[tuple[str, float]]],
    events: list[dict[str, Any]],
    *,
    params: dict[str, float],
    vol_response: Sequence[tuple[float, float]],
    grounding: GroundingRule,
    horizon: int = 20,
    members: int = 30,
    max_events_per_class: int = 40,
    workers: int = 1,
    holdout_start: str = "2024-01-01",
) -> dict[str, Any]:
    """Score every class template on its detected event windows."""
    series: dict[str, tuple[int, np.ndarray]] = {}
    for ti, (ticker, rows) in enumerate(sorted(closes.items())):
        rows = sorted((str(d)[:10], float(c)) for d, c in rows)
        series[ticker] = (ti, np.diff(np.log(np.array([c for _, c in rows], dtype=float))))

    baseline = SimForecaster(
        name="baseline_sim", params=params, grounding=grounding,
        vol_response=tuple(vol_response),
    )
    jobs: list[dict[str, Any]] = []
    counts: dict[str, int] = {}
    for sclass in EVENT_CLASSES:
        evs = [e for e in events if e["scenario_class"] == sclass]
        counts[sclass] = len(evs)
        template = SimForecaster(
            name="template", params=params, grounding=grounding,
            vol_response=tuple(vol_response),
            shocks=template_shocks(CLASS_SCENARIO[sclass]),
        )
        for e in _subsample(evs, max_events_per_class):
            ti, rets = series[e["ticker"]]
            jobs.append(
                {
                    "scenario_class": sclass,
                    "ticker": e["ticker"],
                    "ticker_index": ti,
                    "returns": rets,
                    "origin_index": e["origin_index"],
                    "origin": e["origin"],
                    "horizon": horizon,
                    "members": members,
                    "forecasters": [template, baseline, Climatology()],
                }
            )
    rows_all: list[dict[str, Any]] = []
    if workers > 1 and jobs:
        with ProcessPoolExecutor(max_workers=workers) as pool:
            for chunk in pool.map(_score_event, jobs, chunksize=1):
                rows_all.extend(chunk)
    else:
        for job in jobs:
            rows_all.extend(_score_event(job))

    classes: dict[str, Any] = {}
    for sclass in EVENT_CLASSES:
        rows = [r for r in rows_all if r["scenario_class"] == sclass]
        if not rows:
            classes[sclass] = {
                "n_events": 0, "n_dates": 0, "targets": {}, "verdict": "INSUFFICIENT_EVENTS",
                "events_detected": counts[sclass], "scenario": CLASS_SCENARIO[sclass],
            }
            continue
        block = summarize_class(rows, holdout_start=holdout_start)
        block["events_detected"] = counts[sclass]
        block["scenario"] = CLASS_SCENARIO[sclass]
        classes[sclass] = block
    return {
        "horizon": horizon,
        "members": members,
        "max_events_per_class": max_events_per_class,
        "grounding": grounding.to_dict(),
        "classes": classes,
        "note": (
            "Conditional verification: windows were selected because an event of "
            "the class occurred. Results say whether a template describes such "
            "windows, never how likely the event is."
        ),
    }

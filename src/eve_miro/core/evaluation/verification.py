"""Domain-agnostic forecast verification harness.

Every simulated domain in this project earns trust the same way: it
issues an ensemble for a quantity that is later observed, and that
ensemble is scored against the outcome and against naive references
with a proper scoring rule. This module is the shared part.

A domain supplies:

- cases: ``(series, origin, history, truth)`` where ``history`` is
  everything observed up to the origin and ``truth`` maps a target name
  to the value observed afterwards;
- forecasters: objects with a ``name`` and
  ``forecast(history, seed) -> {target: ensemble}``.

``score_case`` enforces the one rule that makes a backtest honest: a
forecaster receives ``history`` and nothing else. Scored rows have the
same shape as the market backtest's, so ``market_backtest.summarize``
and ``skill_trust`` work on any domain.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Protocol, Sequence

import numpy as np

from eve_miro.core.evaluation.scoring import central_interval, crps_ensemble, pit_value

COVERAGE_LEVEL = 0.8


class EnsembleForecaster(Protocol):
    name: str

    def forecast(self, history: Any, seed: int) -> dict[str, np.ndarray]: ...


@dataclass(frozen=True)
class Case:
    """One forecast occasion. ``history`` must hold nothing after ``origin``."""

    series: str
    origin: str
    history: Any
    truth: dict[str, float]


def score_case(
    case: Case,
    forecasters: Sequence[EnsembleForecaster],
    *,
    seed: int,
    level: float = COVERAGE_LEVEL,
) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for fi, fc in enumerate(forecasters):
        ens_by_target = fc.forecast(case.history, seed + fi * 101)
        for target, obs in case.truth.items():
            if target not in ens_by_target:
                raise ValueError(f"{fc.name} issued no ensemble for target {target!r}")
            ens = np.asarray(ens_by_target[target], dtype=float)
            lo, hi = central_interval(ens, level)
            rows.append(
                {
                    "series": case.series,
                    "origin": case.origin,
                    "model": fc.name,
                    "target": target,
                    "observed": float(obs),
                    "ens_median": float(np.median(ens)),
                    "ens_lo": lo,
                    "ens_hi": hi,
                    "crps": crps_ensemble(ens, obs),
                    "pit": pit_value(ens, obs),
                    "covered": bool(lo <= float(obs) <= hi),
                }
            )
    return rows


def score_cases(
    cases: Sequence[Case],
    forecasters: Sequence[EnsembleForecaster],
    *,
    base_seed: int = 20261221,
) -> list[dict[str, Any]]:
    """Score every case. Seeds depend on the case position, so reruns match."""
    if not cases:
        raise ValueError("no cases to score")
    rows: list[dict[str, Any]] = []
    for i, case in enumerate(cases):
        rows.extend(score_case(case, forecasters, seed=base_seed + i * 10_007))
    return rows

"""Build the MSM fit targets from daily closes, fit period only.

The version 1 calibration read its targets from a research directory
outside this repository, so nobody else could rerun it. This module
computes the same moment definitions (``moments.compute_moments``) from
raw closes and writes ``storage/market/targets_fit.json``.

Holdout guard: closes dated after ``fit_end`` are dropped before any
statistic is computed, and the output carries no holdout statistics, so
it passes ``targets.load_fit_targets``.
"""

from __future__ import annotations

from typing import Any, Sequence

import numpy as np

from eve_miro.core.calibration.moments import compute_moments

FIT_START = "2019-01-01"
FIT_END = "2023-12-31"


def _nest(flat: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in flat.items():
        node = out
        parts = key.split(".")
        for part in parts[:-1]:
            node = node.setdefault(part, {})
        node[parts[-1]] = value
    return out


def rolling_max_drawdown(closes: np.ndarray, window: int = 252) -> dict[str, float]:
    """Distribution of max drawdown over rolling ``window``-day spans."""
    c = np.asarray(closes, dtype=float)
    if len(c) < window:
        raise ValueError(f"need at least {window} closes, got {len(c)}")
    dds = []
    for i in range(0, len(c) - window + 1):
        seg = c[i : i + window]
        dds.append(float(np.min(seg / np.maximum.accumulate(seg) - 1.0)))
    arr = np.asarray(dds)
    return {
        "mean": float(arr.mean()),
        "p5": float(np.percentile(arr, 5)),
        "p95": float(np.percentile(arr, 95)),
    }


def fit_targets_for_ticker(
    dated_closes: Sequence[tuple[str, float]],
    *,
    fit_start: str = FIT_START,
    fit_end: str = FIT_END,
) -> dict[str, Any]:
    """Nested fit-period moments for one ticker from (YYYY-MM-DD, close) rows."""
    rows = sorted((str(d)[:10], float(c)) for d, c in dated_closes)
    fit = np.array([c for d, c in rows if fit_start <= d <= fit_end], dtype=float)
    if len(fit) < 300:
        raise ValueError(
            f"fit period {fit_start}..{fit_end} has only {len(fit)} closes; need 300+"
        )
    nested = _nest(compute_moments([fit]))
    # The objective reads the percentile grid directly off the rv node
    # (realized_vol_annualized.rv5.p5), next to mean and std.
    for node in nested["realized_vol_annualized"].values():
        node.update(node.pop("percentiles"))
    nested["max_drawdown_252d"] = rolling_max_drawdown(fit)
    nested["n_bars_fit"] = int(len(fit))
    return nested


def build_fit_targets(
    closes_by_ticker: dict[str, Sequence[tuple[str, float]]],
    *,
    fit_start: str = FIT_START,
    fit_end: str = FIT_END,
    source: str = "",
) -> dict[str, Any]:
    out: dict[str, Any] = {
        "meta": {
            "fit_period": f"{fit_start}..{fit_end}",
            "source": source,
            "note": "Fit period only. Closes after fit_end were dropped before any statistic.",
        }
    }
    for ticker, rows in closes_by_ticker.items():
        out[str(ticker)] = fit_targets_for_ticker(rows, fit_start=fit_start, fit_end=fit_end)
    return out

"""Probabilistic forecast verification: proper scores, skill, significance.

The reality check used to compare one simulated path with one observed
path using ad hoc distances. That cannot say whether a simulator is any
good, because it has no notion of "compared with what". This module
supplies the standard machinery from forecast verification:

- ``crps_ensemble``: the continuous ranked probability score of an
  ensemble against a scalar observation (Gneiting and Raftery 2007). It
  is a strictly proper scoring rule, so a forecaster cannot improve its
  expected score by reporting anything but its true belief, and it is
  in the units of the forecast quantity. The "fair" form (Ferro 2014)
  removes the bias from finite ensemble size, so ensembles of different
  sizes are comparable.
- ``skill_score``: 1 - mean(score) / mean(reference score). Positive
  means the forecaster beats the reference; 0 means a tie; negative
  means the reference is better (Murphy 1988).
- ``diebold_mariano``: tests whether the mean score difference between
  two forecasters is zero, with a Newey-West long-run variance for
  serially correlated differences and the Harvey-Leybourne-Newbold
  small-sample correction (Diebold and Mariano 1995; Harvey et al. 1997).
- ``pit_value`` and ``central_interval_covers``: calibration checks. A
  calibrated forecaster's 80% interval contains the outcome 80% of the
  time and its probability integral transform values are uniform.

Pure numpy/scipy. No simulator or provider imports.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Sequence

import numpy as np
from scipy import stats as scipy_stats

TRADING_DAYS = 252

# Window statistics a 20-day market forecast is scored on.
TARGETS: tuple[str, ...] = ("realized_vol", "max_drawdown", "terminal_return")


def _as_members(members: Sequence[float]) -> np.ndarray:
    x = np.asarray(members, dtype=float).ravel()
    if x.size < 2:
        raise ValueError(f"an ensemble needs at least 2 members, got {x.size}")
    if not np.all(np.isfinite(x)):
        raise ValueError("ensemble contains non-finite members")
    return x


def crps_ensemble(members: Sequence[float], observation: float, *, fair: bool = True) -> float:
    """CRPS of an ensemble forecast. Lower is better; 0 is perfect.

    CRPS = E|X - y| - 0.5 E|X - X'|. With ``fair=True`` the second term
    uses the unbiased 1 / (m (m - 1)) normalization.
    """
    x = np.sort(_as_members(members))
    y = float(observation)
    if not math.isfinite(y):
        raise ValueError("observation must be finite")
    m = x.size
    term1 = float(np.mean(np.abs(x - y)))
    # sum_{i<j} (x_j - x_i) for sorted x, in O(m).
    idx = np.arange(m)
    pair_sum = float(np.sum((2 * idx - m + 1) * x))
    denom = m * (m - 1) if fair else m * m
    return term1 - pair_sum / denom


def pit_value(members: Sequence[float], observation: float) -> float:
    """Probability integral transform: forecast CDF at the observation.

    Uses the mid-rank convention so ties do not pile up at 0 or 1.
    """
    x = _as_members(members)
    y = float(observation)
    below = float(np.sum(x < y))
    equal = float(np.sum(x == y))
    return (below + 0.5 * equal + 0.5) / (x.size + 1.0)


def central_interval(members: Sequence[float], level: float = 0.8) -> tuple[float, float]:
    if not (0.0 < level < 1.0):
        raise ValueError(f"level must be in (0, 1), got {level}")
    x = _as_members(members)
    lo, hi = np.quantile(x, [(1.0 - level) / 2.0, 1.0 - (1.0 - level) / 2.0])
    return float(lo), float(hi)


def central_interval_covers(members: Sequence[float], observation: float, level: float = 0.8) -> bool:
    lo, hi = central_interval(members, level)
    return lo <= float(observation) <= hi


def skill_score(scores: Sequence[float], reference_scores: Sequence[float]) -> float | None:
    """1 - mean(score) / mean(reference). None when the reference is perfect."""
    s = np.asarray(scores, dtype=float)
    r = np.asarray(reference_scores, dtype=float)
    if s.size == 0 or s.size != r.size:
        raise ValueError("skill_score needs equal-length, non-empty score lists")
    ref = float(np.mean(r))
    if ref <= 0.0:
        return None
    return 1.0 - float(np.mean(s)) / ref


@dataclass(frozen=True)
class DMResult:
    """Diebold-Mariano test of equal predictive accuracy.

    ``mean_diff`` is mean(score_a - score_b): negative means A is better.
    ``p_a_better`` is the one-sided p-value for "A has lower expected
    score than B"; ``p_two_sided`` tests any difference.
    """

    n: int
    mean_diff: float
    statistic: float | None
    p_two_sided: float | None
    p_a_better: float | None
    lag: int


def diebold_mariano(
    scores_a: Sequence[float],
    scores_b: Sequence[float],
    *,
    lag: int = 0,
) -> DMResult:
    """DM test on paired scores ordered in time.

    ``lag`` is the number of autocovariance lags in the long-run variance
    (h - 1 for h-step-ahead overlapping forecasts, 0 for non-overlapping
    windows). Returns None statistics when the test is undefined (fewer
    than 3 pairs, or zero variance).
    """
    a = np.asarray(scores_a, dtype=float)
    b = np.asarray(scores_b, dtype=float)
    if a.size != b.size:
        raise ValueError("diebold_mariano needs paired scores of equal length")
    if lag < 0:
        raise ValueError(f"lag must be >= 0, got {lag}")
    d = a - b
    n = int(d.size)
    mean = float(np.mean(d)) if n else 0.0
    if n < 3:
        return DMResult(n, mean, None, None, None, lag)
    lag = min(lag, n - 2)
    dc = d - mean
    lrv = float(np.dot(dc, dc)) / n
    for k in range(1, lag + 1):
        gamma = float(np.dot(dc[k:], dc[:-k])) / n
        lrv += 2.0 * (1.0 - k / (lag + 1.0)) * gamma  # Bartlett kernel
    if not (lrv > 0.0):
        return DMResult(n, mean, None, None, None, lag)
    stat = mean / math.sqrt(lrv / n)
    # Harvey-Leybourne-Newbold correction, Student-t reference.
    h = lag + 1
    corr = (n + 1 - 2 * h + h * (h - 1) / n) / n
    if corr > 0:
        stat *= math.sqrt(corr)
    df = n - 1
    p_two = float(2.0 * scipy_stats.t.sf(abs(stat), df))
    p_a_better = float(scipy_stats.t.cdf(stat, df))
    return DMResult(n, mean, float(stat), p_two, p_a_better, lag)


def window_statistics(log_returns: np.ndarray) -> dict[str, np.ndarray]:
    """Per-path window statistics from daily log returns, shape (m, H).

    realized_vol: annualized sample std of daily log returns.
    max_drawdown: most negative peak-to-trough move including the start
    price (0 = never below a previous high), as a fraction.
    terminal_return: log return over the whole window.
    """
    lr = np.asarray(log_returns, dtype=float)
    if lr.ndim == 1:
        lr = lr[None, :]
    if lr.ndim != 2 or lr.shape[1] < 2:
        raise ValueError(f"log_returns must be (m, H) with H >= 2, got {lr.shape}")
    if not np.all(np.isfinite(lr)):
        raise ValueError("log_returns contains non-finite values")
    vol = lr.std(axis=1, ddof=1) * math.sqrt(TRADING_DAYS)
    path = np.concatenate([np.zeros((lr.shape[0], 1)), np.cumsum(lr, axis=1)], axis=1)
    dd = (np.exp(path - np.maximum.accumulate(path, axis=1)) - 1.0).min(axis=1)
    return {"realized_vol": vol, "max_drawdown": dd, "terminal_return": path[:, -1]}

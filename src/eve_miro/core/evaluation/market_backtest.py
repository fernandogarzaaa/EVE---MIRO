"""Walk-forward backtest: does the market simulator beat naive references?

For every origin date t0 in a period and every ticker, each forecaster
is given the daily log returns observed up to and including t0 and must
produce an ensemble of ``horizon``-day return paths. The realized window
after t0 is then revealed and three window statistics (realized
volatility, max drawdown, terminal return) are scored with the CRPS.

Forecasters:

- ``climatology``: resampled ``horizon``-day windows from the trailing
  two years of the same ticker. "The next month looks like a random
  past month." This is the reference a simulator has to beat to be
  worth running.
- ``gbm_trailing``: zero-drift Gaussian random walk at the trailing
  20-day volatility. Volatility persistence, no structure.
- ``gbm_grounded``: the same random walk at the grounded volatility the
  simulator is given. Isolates what the agent mechanism adds beyond
  its grounding input.
- ``sim_v1``: the version 1 calibrated simulator (fixed fair value).
- ``sim_v2``: version 2 at its unconditional calibration.
- ``sim_v2_grounded``: version 2 with fundamental volatility scaled to
  the grounded volatility at t0. This is the product.

No future leakage is structural: ``evaluate_origin`` slices the return
array at the origin index before any forecaster sees it.
"""

from __future__ import annotations

import math
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass, field
from typing import Any, Sequence

import numpy as np

from eve_miro.core.calibration.params import CalibrationParams
from eve_miro.core.calibration.runner import simulate_daily_closes
from eve_miro.core.evaluation.scoring import (
    TARGETS,
    central_interval,
    crps_ensemble,
    diebold_mariano,
    pit_value,
    skill_score,
    window_statistics,
)
from marketsim.fastsim import Shock

REFERENCES: tuple[str, ...] = ("climatology", "gbm_trailing")
COVERAGE_LEVEL = 0.8


# -- grounding ---------------------------------------------------------------


@dataclass(frozen=True)
class GroundingRule:
    """Grounded daily volatility from returns observed up to the cutoff.

    sigma^2 = weight * var(trailing ``trail`` days)
            + (1 - weight) * var(trailing ``long`` days)

    weight=1 is pure persistence, weight=0 is the two-year level. The
    weight is selected on pre-holdout windows and then frozen.

    ``volvol_scale`` multiplies the simulator's volatility-of-volatility
    at forecast time. The calibration fits it to five years of daily
    returns that include March 2020; over a 20-day window that made the
    realized-volatility ranges too wide. It is selected on pre-holdout
    windows like the weight. Reference forecasters ignore it.
    """

    weight: float = 0.5
    trail: int = 20
    long: int = 504
    volvol_scale: float = 1.0

    def __post_init__(self) -> None:
        if not (0.0 <= self.weight <= 1.0):
            raise ValueError(f"grounding weight must be in [0, 1], got {self.weight}")
        if self.trail < 2 or self.long < self.trail:
            raise ValueError("need 2 <= trail <= long")
        if not (0.0 <= self.volvol_scale <= 4.0):
            raise ValueError(f"volvol_scale must be in [0, 4], got {self.volvol_scale}")

    def sigma_daily(self, hist: np.ndarray) -> float:
        h = np.asarray(hist, dtype=float)
        if h.size < self.trail:
            raise ValueError(f"grounding needs {self.trail} returns, got {h.size}")
        v_trail = float(np.var(h[-self.trail :], ddof=1))
        v_long = float(np.var(h[-self.long :], ddof=1))
        sigma = math.sqrt(self.weight * v_trail + (1.0 - self.weight) * v_long)
        if not (sigma > 0 and math.isfinite(sigma)):
            raise ValueError("grounded volatility is not positive (flat history?)")
        return sigma

    def to_dict(self) -> dict[str, Any]:
        return {
            "weight": self.weight, "trail": self.trail, "long": self.long,
            "volvol_scale": self.volvol_scale,
        }

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "GroundingRule":
        return cls(
            weight=float(d["weight"]), trail=int(d.get("trail", 20)), long=int(d.get("long", 504)),
            volvol_scale=float(d.get("volvol_scale", 1.0)),
        )


# -- volatility response -------------------------------------------------------

DEFAULT_RESPONSE_SCALES: tuple[float, ...] = (0.25, 0.5, 0.75, 1.0, 1.5, 2.0, 3.0, 4.5, 6.5, 9.0)


def measure_vol_response(
    params: dict[str, float],
    *,
    scales: Sequence[float] = DEFAULT_RESPONSE_SCALES,
    seeds: int = 24,
    days: int = 40,
    base_seed: int = 515151,
) -> list[tuple[float, float]]:
    """Simulated daily return std at each fundamental ``vol_scale``.

    The traded price is the fundamental plus microstructure noise, so the
    simulator's total volatility is not proportional to ``vol_scale``:
    order flow puts a floor under it. Grounding inverts this measured
    curve instead of assuming proportionality.
    """
    p = CalibrationParams.from_dict(params)
    out: list[tuple[float, float]] = []
    for scale in scales:
        rets: list[np.ndarray] = []
        for i in range(seeds):
            closes = simulate_daily_closes(
                p, days=days + 1, seed=base_seed + i, vol_scale=float(scale)
            )
            rets.append(np.diff(np.log(np.asarray(closes, dtype=float))))
        out.append((float(scale), float(np.std(np.concatenate(rets), ddof=1))))
    return out


def scale_for_sigma(response: Sequence[tuple[float, float]], sigma: float) -> float:
    """Invert the response curve: the ``vol_scale`` whose simulated std is ``sigma``.

    Log-log interpolation on the monotone envelope of the curve. A target
    below the simulator's noise floor or above the measured range is
    clamped to the nearest end: the simulator cannot represent it, and
    the scoring will show the cost.
    """
    pts = sorted((float(a), float(b)) for a, b in response)
    if len(pts) < 2 or any(a <= 0 or b <= 0 for a, b in pts):
        raise ValueError("vol response needs at least two positive (scale, std) points")
    scales = np.array([a for a, _ in pts])
    stds = np.maximum.accumulate(np.array([b for _, b in pts]))
    if sigma <= stds[0]:
        return float(scales[0])
    if sigma >= stds[-1]:
        return float(scales[-1])
    # np.interp needs strictly increasing x. On a flat run keep its last
    # point: volatility only starts rising from the largest such scale.
    keep = np.concatenate([np.diff(stds) > 0, [True]])
    return float(np.exp(np.interp(math.log(sigma), np.log(stds[keep]), np.log(scales[keep]))))


# -- forecasters -------------------------------------------------------------


@dataclass(frozen=True)
class Climatology:
    name: str = "climatology"
    lookback: int = 504

    def sample(self, hist: np.ndarray, horizon: int, members: int, seed: int) -> np.ndarray:
        h = np.asarray(hist, dtype=float)[-self.lookback :]
        if h.size < horizon + 1:
            raise ValueError(f"climatology needs {horizon + 1} returns, got {h.size}")
        rng = np.random.default_rng(seed)
        starts = rng.integers(0, h.size - horizon + 1, size=members)
        return np.stack([h[s : s + horizon] for s in starts])


@dataclass(frozen=True)
class GaussianWalk:
    """Zero-drift Gaussian random walk at a volatility read from history."""

    name: str = "gbm_trailing"
    grounding: GroundingRule = field(default_factory=lambda: GroundingRule(weight=1.0))

    def sample(self, hist: np.ndarray, horizon: int, members: int, seed: int) -> np.ndarray:
        sigma = self.grounding.sigma_daily(hist)
        rng = np.random.default_rng(seed)
        return rng.normal(0.0, sigma, size=(members, horizon))


@dataclass(frozen=True)
class SimForecaster:
    """The market simulator as an ensemble forecaster.

    ``params`` is a calibrated parameter dict. With ``grounding`` set
    (version 2 only), the fundamental volatility scale is chosen so the
    simulator's total daily volatility equals the grounded sigma, by
    inverting ``vol_response`` (see ``measure_vol_response``). Without a
    response curve it falls back to grounded sigma /
    ``sim_unconditional_std``. ``shocks`` adds scenario interventions.
    """

    name: str
    params: dict[str, float]
    grounding: GroundingRule | None = None
    sim_unconditional_std: float | None = None
    vol_response: tuple[tuple[float, float], ...] | None = None
    shocks: tuple[Shock, ...] = ()
    warmup_days: int = 2
    steps_per_day: int = 24

    def vol_scale(self, hist: np.ndarray) -> float:
        if self.grounding is None:
            return 1.0
        if self.vol_response:
            return scale_for_sigma(self.vol_response, self.grounding.sigma_daily(hist))
        if not self.sim_unconditional_std or self.sim_unconditional_std <= 0:
            raise ValueError(f"{self.name}: grounding needs sim_unconditional_std > 0")
        return self.grounding.sigma_daily(hist) / self.sim_unconditional_std

    def sample(self, hist: np.ndarray, horizon: int, members: int, seed: int) -> np.ndarray:
        raw = dict(self.params)
        if self.grounding is not None and self.grounding.volvol_scale != 1.0:
            raw["fund_volvol"] = float(raw.get("fund_volvol", 0.0)) * self.grounding.volvol_scale
        params = CalibrationParams.from_dict(raw)
        scale = self.vol_scale(hist)
        # Shocks are timed from the cutoff; the warmup precedes it.
        offset = self.warmup_days * self.steps_per_day
        shocks = tuple(
            Shock(s.kind, s.hour + offset + self.steps_per_day, s.quantity,
                  s.duration_hours, s.multiplier, s.fair_value_pct_change)
            for s in self.shocks
        )
        out = np.empty((members, horizon))
        for i in range(members):
            closes = simulate_daily_closes(
                params,
                days=horizon + 1,
                steps_per_day=self.steps_per_day,
                warmup_days=self.warmup_days,
                seed=seed + i,
                vol_scale=scale,
                shocks=shocks,
            )
            out[i] = np.diff(np.log(np.asarray(closes, dtype=float)))
        return out


# -- one origin --------------------------------------------------------------


def _seed_for(base_seed: int, origin_index: int, ticker_index: int) -> int:
    return base_seed + origin_index * 10_007 + ticker_index * 1_000_003


def evaluate_origin(
    *,
    ticker: str,
    ticker_index: int,
    returns: np.ndarray,
    origin_index: int,
    origin_date: str,
    horizon: int,
    members: int,
    forecasters: Sequence[Any],
    base_seed: int = 20261221,
) -> list[dict[str, Any]]:
    """Score every forecaster on one (ticker, origin). Returns flat rows.

    ``returns[i]`` is the log return from close i to close i + 1, so
    ``returns[:origin_index]`` is everything known at the close of the
    origin day and ``returns[origin_index : origin_index + horizon]`` is
    the realized window.
    """
    hist = returns[:origin_index]
    realized = returns[origin_index : origin_index + horizon]
    if realized.size != horizon:
        raise ValueError(f"{ticker}@{origin_date}: realized window is incomplete")
    obs = {k: float(v[0]) for k, v in window_statistics(realized[None, :]).items()}
    rows: list[dict[str, Any]] = []
    seed = _seed_for(base_seed, origin_index, ticker_index)
    for fi, fc in enumerate(forecasters):
        paths = fc.sample(hist, horizon, members, seed + fi * 101)
        stats = window_statistics(paths)
        for target in TARGETS:
            ens = stats[target]
            lo, hi = central_interval(ens, COVERAGE_LEVEL)
            rows.append(
                {
                    "ticker": ticker,
                    "origin": origin_date,
                    "model": fc.name,
                    "target": target,
                    "observed": obs[target],
                    "ens_median": float(np.median(ens)),
                    "ens_lo": lo,
                    "ens_hi": hi,
                    "crps": crps_ensemble(ens, obs[target]),
                    "pit": pit_value(ens, obs[target]),
                    "covered": bool(lo <= obs[target] <= hi),
                }
            )
    return rows


def _evaluate_origin_star(kwargs: dict[str, Any]) -> list[dict[str, Any]]:
    return evaluate_origin(**kwargs)


# -- the walk ----------------------------------------------------------------


def origin_indices(
    dates: Sequence[str],
    *,
    start: str,
    end: str,
    horizon: int,
    stride: int,
    min_history: int,
) -> list[int]:
    """Origin indices into ``dates`` (close dates) for a walk-forward run.

    An origin o is admissible when it has ``min_history`` returns behind
    it, its date is >= ``start``, and its whole realized window ends on
    or before ``end``. Index i in ``dates`` is the close that return
    i - 1 arrives at, so an origin at close index c uses returns[:c].
    """
    if stride <= 0 or horizon <= 0:
        raise ValueError("stride and horizon must be positive")
    out: list[int] = []
    c = None
    for i, d in enumerate(dates):
        if d >= start and i >= min_history:
            c = i
            break
    if c is None:
        return out
    while c + horizon < len(dates) and dates[c + horizon] <= end:
        out.append(c)
        c += stride
    return out


def run_backtest(
    closes: dict[str, Sequence[tuple[str, float]]],
    forecasters: Sequence[Any],
    *,
    start: str,
    end: str,
    horizon: int = 20,
    stride: int = 20,
    members: int = 50,
    min_history: int = 504,
    base_seed: int = 20261221,
    workers: int = 1,
) -> list[dict[str, Any]]:
    """Score all forecasters over all (ticker, origin) pairs in a period."""
    jobs: list[dict[str, Any]] = []
    for ti, (ticker, rows) in enumerate(sorted(closes.items())):
        rows = sorted((str(d)[:10], float(c)) for d, c in rows)
        dates = [d for d, _ in rows]
        px = np.array([c for _, c in rows], dtype=float)
        if np.any(px <= 0):
            raise ValueError(f"{ticker}: non-positive close in history")
        rets = np.diff(np.log(px))
        for o in origin_indices(
            dates, start=start, end=end, horizon=horizon, stride=stride, min_history=min_history
        ):
            jobs.append(
                {
                    "ticker": ticker,
                    "ticker_index": ti,
                    "returns": rets,
                    "origin_index": o,
                    "origin_date": dates[o],
                    "horizon": horizon,
                    "members": members,
                    "forecasters": list(forecasters),
                    "base_seed": base_seed,
                }
            )
    if not jobs:
        raise ValueError(f"no admissible origins between {start} and {end}")
    rows_out: list[dict[str, Any]] = []
    if workers > 1:
        with ProcessPoolExecutor(max_workers=workers) as pool:
            for chunk in pool.map(_evaluate_origin_star, jobs, chunksize=1):
                rows_out.extend(chunk)
    else:
        for job in jobs:
            rows_out.extend(evaluate_origin(**job))
    return rows_out


# -- summary -----------------------------------------------------------------


def _date_means(rows: list[dict[str, Any]], model: str, target: str) -> dict[str, float]:
    by_date: dict[str, list[float]] = {}
    for r in rows:
        if r["model"] == model and r["target"] == target:
            by_date.setdefault(r["origin"], []).append(float(r["crps"]))
    return {d: float(np.mean(v)) for d, v in by_date.items()}


def summarize(
    rows: list[dict[str, Any]],
    *,
    references: Sequence[str] = REFERENCES,
    horizon: int = 20,
    stride: int = 20,
    targets: Sequence[str] | None = None,
) -> dict[str, Any]:
    """Per (model, target): mean CRPS, coverage, skill and DM test vs references.

    Domain-agnostic: rows only need model, target, origin, crps, covered
    and pit. ``targets`` defaults to the market window statistics.

    Significance clusters by origin date: tickers in the same window are
    strongly correlated, so the test runs on the per-date mean score and
    its sample size is the number of dates, not dates times tickers.
    """
    models = sorted({r["model"] for r in rows})
    dm_lag = max(math.ceil(horizon / stride) - 1, 0)
    out: dict[str, Any] = {}
    for target in (targets or TARGETS):
        ref_means = {ref: _date_means(rows, ref, target) for ref in references if ref in models}
        ref_overall = {ref: float(np.mean(list(m.values()))) for ref, m in ref_means.items() if m}
        best_ref = min(ref_overall, key=ref_overall.get) if ref_overall else None
        block: dict[str, Any] = {}
        for model in models:
            sel = [r for r in rows if r["model"] == model and r["target"] == target]
            if not sel:
                continue
            means = _date_means(rows, model, target)
            dates = sorted(means)
            entry: dict[str, Any] = {
                "n_windows": len(sel),
                "n_dates": len(dates),
                "mean_crps": float(np.mean([r["crps"] for r in sel])),
                "coverage80": float(np.mean([r["covered"] for r in sel])),
                "mean_pit": float(np.mean([r["pit"] for r in sel])),
                "vs": {},
            }
            for ref, rm in ref_means.items():
                if ref == model:
                    continue
                common = [d for d in dates if d in rm]
                if not common:
                    continue
                a = [means[d] for d in common]
                b = [rm[d] for d in common]
                dm = diebold_mariano(a, b, lag=dm_lag)
                entry["vs"][ref] = {
                    "skill": skill_score(a, b),
                    "dm_statistic": dm.statistic,
                    "p_better": dm.p_a_better,
                    "p_two_sided": dm.p_two_sided,
                    "n_dates": dm.n,
                }
            block[model] = entry
        out[target] = {"best_reference": best_ref, "models": block}
    return out

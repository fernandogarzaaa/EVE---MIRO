"""Seismicity domain: how many earthquakes next week, and how large?

Nobody can say when and where the next large earthquake will strike.
What can be forecast, and checked, is the *rate*: how many events at or
above a magnitude threshold a region will see over the next days, and
the distribution of the largest one. Earthquakes cluster in time
(aftershocks), so a simulator that models triggering should beat one
that assumes a steady rate.

Simulator: temporal ETAS, the epidemic-type aftershock sequence model
(Ogata 1988), the standard null in statistical seismology and the model
behind most operational aftershock forecasts:

    lambda(t) = mu + sum_{t_i < t} K * 10^(alpha (m_i - Mc)) * (t - t_i + c)^(-p)

Every event raises the rate of later events, larger events more so, and
the effect decays as a power law (Omori-Utsu). Magnitudes follow
Gutenberg-Richter with b-value from the Aki maximum-likelihood
estimator. The five parameters are fitted by maximum likelihood and
refitted at the start of every calendar year on events before that date
only (walk-forward), as operational aftershock forecasts are; forward
simulation is by branching (each event spawns a Poisson number of
children, recursively).

References:

- ``climatology``: resampled counts from past windows of the same
  length in the trailing five years. Steady, over-dispersed rate.
- ``recent``: resampled counts from the trailing twelve windows.
  "Next week looks like the last few weeks."

Data: USGS FDSN event catalogue (OBSERVED, public). Targets:
``count`` (events >= Mc in the window) and ``max_magnitude`` (largest
event, or Mc when none).
"""

from __future__ import annotations

import csv
import io
import math
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Sequence

import numpy as np
from scipy.optimize import minimize

from eve_miro.core.evaluation.verification import Case
from eve_miro.domains._fetch import cached_get

USGS_QUERY = "https://earthquake.usgs.gov/fdsnws/event/1/query"
TARGETS: tuple[str, ...] = ("count", "max_magnitude")
REFERENCES: tuple[str, ...] = ("climatology", "recent")
DECIDING_TARGETS: tuple[str, ...] = ("count",)
M_MAX = 9.5

TRAIN_START = "2000-01-01"
HOLDOUT_START = "2018-01-01"  # first forecast origin; fits only ever see earlier events


@dataclass(frozen=True)
class Region:
    name: str
    min_lat: float
    max_lat: float
    min_lon: float
    max_lon: float
    mc: float = 4.5  # completeness magnitude of the global catalogue


REGIONS: tuple[Region, ...] = (
    Region("philippines", 4.2, 21.2, 116.5, 127.0),
    Region("japan", 30.0, 46.0, 129.0, 146.0),
    Region("chile", -45.0, -17.0, -76.0, -66.0),
    Region("indonesia_sumatra_java", -11.0, 6.0, 94.0, 116.0),
    Region("new_zealand", -48.0, -34.0, 165.0, 180.0),
    Region("california", 32.0, 42.0, -125.0, -114.0, mc=3.5),
)


# -- catalogue ---------------------------------------------------------------


def _epoch_days(ts: str) -> float:
    dt = datetime.fromisoformat(ts.replace("Z", "+00:00")).astimezone(timezone.utc)
    return dt.timestamp() / 86400.0


def fetch_catalog(region: Region, *, start: str, end: str) -> np.ndarray:
    """Events as an (n, 2) array of [time in days since epoch, magnitude], time-sorted.

    Queried in two-year chunks (the service caps a response at 20000
    events). Closed chunks are cached forever; the open one for a day.
    """
    rows: list[tuple[float, float]] = []
    y0, y1 = int(start[:4]), int(end[:4])
    today = datetime.now(timezone.utc).date().isoformat()
    for y in range(y0, y1 + 1, 2):
        c_start = max(start, f"{y}-01-01")
        c_end = min(end, f"{y + 1}-12-31")
        text = cached_get(
            USGS_QUERY,
            {
                "format": "csv", "starttime": c_start, "endtime": f"{c_end}T23:59:59",
                "minmagnitude": region.mc, "minlatitude": region.min_lat,
                "maxlatitude": region.max_lat, "minlongitude": region.min_lon,
                "maxlongitude": region.max_lon, "eventtype": "earthquake",
                "orderby": "time-asc",
            },
            as_json=False,
            max_age_hours=None if c_end < today else 24.0,
            timeout=120.0,
        )
        for rec in csv.DictReader(io.StringIO(text)):
            try:
                rows.append((_epoch_days(rec["time"]), float(rec["mag"])))
            except (KeyError, ValueError):
                continue
    if not rows:
        raise ValueError(f"{region.name}: empty catalogue for {start}..{end}")
    arr = np.array(sorted(rows), dtype=float)
    return arr[arr[:, 1] >= region.mc]


# -- ETAS --------------------------------------------------------------------


@dataclass(frozen=True)
class EtasParams:
    mu: float  # background events per day
    k: float  # productivity at Mc
    alpha: float  # magnitude scaling of productivity (base 10)
    c: float  # Omori time offset, days
    p: float  # Omori decay exponent
    b: float  # Gutenberg-Richter b-value
    mc: float

    def to_dict(self) -> dict[str, float]:
        return {k: float(getattr(self, k)) for k in ("mu", "k", "alpha", "c", "p", "b", "mc")}

    def branching_ratio(self) -> float:
        """Expected direct children per event; must be < 1 for stability."""
        beta = self.b * math.log(10.0)
        a = self.alpha * math.log(10.0)
        span = M_MAX - self.mc
        if abs(beta - a) < 1e-9:
            mean_prod = beta * span / (1.0 - math.exp(-beta * span))
        else:
            mean_prod = (beta / (beta - a)) * (1.0 - math.exp(-(beta - a) * span)) / (
                1.0 - math.exp(-beta * span)
            )
        return self.k * mean_prod * _omori_integral(self.c, self.p, 0.0, 1e6)


def _omori_integral(c: float, p: float, a: np.ndarray | float, b: np.ndarray | float) -> Any:
    """Integral of (s + c)^(-p) ds from a to b."""
    if abs(p - 1.0) < 1e-9:
        return np.log((np.asarray(b) + c) / (np.asarray(a) + c))
    return ((np.asarray(b) + c) ** (1.0 - p) - (np.asarray(a) + c) ** (1.0 - p)) / (1.0 - p)


def aki_b_value(mags: np.ndarray, mc: float, bin_width: float = 0.1) -> float:
    """Maximum-likelihood b-value (Aki 1965, Utsu's binning correction)."""
    m = np.asarray(mags, dtype=float)
    m = m[m >= mc]
    if m.size < 30:
        raise ValueError(f"b-value needs at least 30 events, got {m.size}")
    return float(math.log10(math.e) / (m.mean() - (mc - bin_width / 2.0)))


def etas_log_likelihood(theta: np.ndarray, t: np.ndarray, m: np.ndarray, mc: float, t_end: float) -> float:
    """Log-likelihood of the temporal ETAS model on [t[0], t_end]."""
    mu, k, alpha, c, p = (math.exp(theta[0]), math.exp(theta[1]), theta[2], math.exp(theta[3]), theta[4])
    prod = k * 10.0 ** (alpha * (m - mc))
    dt = t[:, None] - t[None, :]
    kern = np.zeros_like(dt)
    mask = dt > 0
    kern[mask] = (dt[mask] + c) ** (-p)
    lam = mu + kern @ prod
    if np.any(lam <= 0) or not np.all(np.isfinite(lam)):
        return -np.inf
    compensator = mu * (t_end - t[0]) + float(np.sum(prod * _omori_integral(c, p, 0.0, t_end - t)))
    return float(np.sum(np.log(lam)) - compensator)


STABLE_BRANCHING = 0.95


def fit_etas(catalog: np.ndarray, mc: float, *, max_events: int = 2000) -> EtasParams:
    """Maximum-likelihood ETAS fit. Uses the most recent ``max_events`` of the
    training catalogue (the likelihood is quadratic in the event count).

    A fit whose branching ratio reaches 1 describes a sequence that never
    dies out, which is not a usable forecast model. Such a fit has its
    productivity scaled down to a branching ratio of ``STABLE_BRANCHING``.
    """
    cat = catalog[-max_events:]
    if len(cat) < 200:
        raise ValueError(f"ETAS fit needs at least 200 events, got {len(cat)}")
    t, m = cat[:, 0], cat[:, 1]
    t_end = float(t[-1])
    rate = len(t) / max(t_end - t[0], 1.0)
    x0 = np.array([math.log(0.5 * rate), math.log(0.02), 0.8, math.log(0.02), 1.1])
    bounds = [(math.log(1e-4), math.log(50.0)), (math.log(1e-5), math.log(5.0)),
              (0.1, 2.0), (math.log(1e-4), math.log(2.0)), (0.8, 2.0)]

    def nll(theta: np.ndarray) -> float:
        ll = etas_log_likelihood(theta, t, m, mc, t_end)
        return 1e12 if not math.isfinite(ll) else -ll

    res = minimize(nll, x0, method="L-BFGS-B", bounds=bounds)
    th = res.x
    params = EtasParams(
        mu=math.exp(th[0]), k=math.exp(th[1]), alpha=float(th[2]),
        c=math.exp(th[3]), p=float(th[4]), b=aki_b_value(cat[:, 1], mc), mc=mc,
    )
    n = params.branching_ratio()
    if n > STABLE_BRANCHING:
        params = EtasParams(
            mu=params.mu, k=params.k * STABLE_BRANCHING / n, alpha=params.alpha,
            c=params.c, p=params.p, b=params.b, mc=mc,
        )
    return params


def _sample_gr(rng: np.random.Generator, n: int, b: float, mc: float) -> np.ndarray:
    """Gutenberg-Richter magnitudes truncated to [mc, M_MAX]."""
    beta = b * math.log(10.0)
    u = rng.random(n)
    return mc - np.log(1.0 - u * (1.0 - math.exp(-beta * (M_MAX - mc)))) / beta


def _sample_omori(rng: np.random.Generator, n: int, c: float, p: float, a: float, b: float) -> np.ndarray:
    """Delays in [a, b] with density proportional to (s + c)^(-p)."""
    u = rng.random(n)
    if abs(p - 1.0) < 1e-9:
        return (a + c) * ((b + c) / (a + c)) ** u - c
    lo, hi = (a + c) ** (1.0 - p), (b + c) ** (1.0 - p)
    return (lo + u * (hi - lo)) ** (1.0 / (1.0 - p)) - c


def simulate_window(
    params: EtasParams,
    hist_t: np.ndarray,
    hist_m: np.ndarray,
    *,
    t0: float,
    days: float,
    rng: np.random.Generator,
    max_events: int = 5000,
) -> np.ndarray:
    """Magnitudes of simulated events in (t0, t0 + days]. Branching simulation.

    Generation 0 is background events plus direct aftershocks of the
    observed history; each simulated event then spawns its own children
    inside the window.
    """
    out_t: list[np.ndarray] = []
    out_m: list[np.ndarray] = []
    n_bg = rng.poisson(params.mu * days)
    gen_t = t0 + rng.random(n_bg) * days
    gen_m = _sample_gr(rng, n_bg, params.b, params.mc)
    if hist_t.size:
        age = t0 - hist_t
        prod = params.k * 10.0 ** (params.alpha * (hist_m - params.mc))
        expect = prod * _omori_integral(params.c, params.p, age, age + days)
        n_child = rng.poisson(np.maximum(expect, 0.0))
        for i in np.nonzero(n_child)[0]:
            delays = _sample_omori(rng, int(n_child[i]), params.c, params.p, float(age[i]), float(age[i] + days))
            gen_t = np.concatenate([gen_t, hist_t[i] + delays])
            gen_m = np.concatenate([gen_m, _sample_gr(rng, int(n_child[i]), params.b, params.mc)])
    total = 0
    t_end = t0 + days
    while gen_t.size and total < max_events:
        out_t.append(gen_t)
        out_m.append(gen_m)
        total += gen_t.size
        remaining = t_end - gen_t
        prod = params.k * 10.0 ** (params.alpha * (gen_m - params.mc))
        n_child = rng.poisson(prod * _omori_integral(params.c, params.p, 0.0, remaining))
        nxt_t: list[np.ndarray] = []
        nxt_m: list[np.ndarray] = []
        for i in np.nonzero(n_child)[0]:
            delays = _sample_omori(rng, int(n_child[i]), params.c, params.p, 0.0, float(remaining[i]))
            nxt_t.append(gen_t[i] + delays)
            nxt_m.append(_sample_gr(rng, int(n_child[i]), params.b, params.mc))
        gen_t = np.concatenate(nxt_t) if nxt_t else np.empty(0)
        gen_m = np.concatenate(nxt_m) if nxt_m else np.empty(0)
    return np.concatenate(out_m) if out_m else np.empty(0)


# -- forecasters -------------------------------------------------------------


@dataclass(frozen=True)
class History:
    """What is known at the origin: events strictly before ``t0``."""

    t: np.ndarray
    m: np.ndarray
    t0: float
    days: float
    mc: float


def _window_stats(mags_per_member: Sequence[np.ndarray], mc: float) -> dict[str, np.ndarray]:
    return {
        "count": np.array([float(len(x)) for x in mags_per_member]),
        "max_magnitude": np.array([float(x.max()) if len(x) else mc for x in mags_per_member]),
    }


@dataclass(frozen=True)
class EtasForecaster:
    params: EtasParams
    members: int = 200
    lookback_days: float = 3650.0
    name: str = "etas"

    def forecast(self, history: History, seed: int) -> dict[str, np.ndarray]:
        rng = np.random.default_rng(seed)
        recent = history.t >= history.t0 - self.lookback_days
        ht, hm = history.t[recent], history.m[recent]
        sims = [
            simulate_window(self.params, ht, hm, t0=history.t0, days=history.days, rng=rng)
            for _ in range(self.members)
        ]
        return _window_stats(sims, history.mc)


@dataclass(frozen=True)
class WindowClimatology:
    """Resample whole past windows: counts and maxima from observed history."""

    n_windows: int
    name: str
    members: int = 200

    def forecast(self, history: History, seed: int) -> dict[str, np.ndarray]:
        rng = np.random.default_rng(seed)
        edges = history.t0 - history.days * np.arange(self.n_windows + 1)[::-1]
        if edges[0] < history.t[0]:
            edges = edges[edges >= history.t[0]]
        if len(edges) < 3:
            raise ValueError(f"{self.name}: not enough history for past windows")
        idx = np.searchsorted(history.t, edges)
        pool = [history.m[a:b] for a, b in zip(idx[:-1], idx[1:])]
        picks = rng.integers(0, len(pool), size=self.members)
        return _window_stats([pool[i] for i in picks], history.mc)


# -- cases -------------------------------------------------------------------


def build_cases(
    region: Region,
    catalog: np.ndarray,
    *,
    start: str,
    end: str,
    window_days: float = 7.0,
) -> list[Case]:
    """Non-overlapping forecast windows between ``start`` and ``end``."""
    t, m = catalog[:, 0], catalog[:, 1]
    t0 = _epoch_days(f"{start}T00:00:00+00:00")
    t_stop = _epoch_days(f"{end}T00:00:00+00:00")
    cases: list[Case] = []
    while t0 + window_days <= t_stop:
        i0 = int(np.searchsorted(t, t0))
        i1 = int(np.searchsorted(t, t0 + window_days))
        window = m[i0:i1]
        origin = (datetime(1970, 1, 1, tzinfo=timezone.utc) + timedelta(days=t0)).date().isoformat()
        cases.append(
            Case(
                series=region.name,
                origin=origin,
                history=History(t=t[:i0], m=m[:i0], t0=t0, days=window_days, mc=region.mc),
                truth={
                    "count": float(len(window)),
                    "max_magnitude": float(window.max()) if len(window) else region.mc,
                },
            )
        )
        t0 += window_days
    return cases


def forecasters_for(params: EtasParams, *, window_days: float = 7.0, members: int = 200) -> list[Any]:
    per_5y = int(round(5 * 365.25 / window_days))
    return [
        WindowClimatology(n_windows=per_5y, name="climatology", members=members),
        WindowClimatology(n_windows=12, name="recent", members=members),
        EtasForecaster(params=params, members=members),
    ]

"""Epidemic domain: influenza-like illness one to four weeks ahead.

Quantity: weighted percent of outpatient visits for influenza-like
illness (wILI), weekly, for the United States and its ten HHS regions,
from CDC ILINet via the Delphi Epidata API (OBSERVED, public).

Simulator: a stochastic SIR model fitted to the recent trajectory by
importance sampling. Thousands of particles draw a transmission rate, a
susceptible fraction and a reporting scale; each is weighted by how well
it reproduces the last weeks of data, and the weighted ensemble is run
forward with process noise. This is the mechanistic core of the models
used in the CDC FluSight challenges, kept deliberately small:

    new[t]  = beta * s[t] * i[t] * noise
    s[t+1]  = s[t] - new[t]
    i[t+1]  = new[t]                       (generation time ~ one week)
    wILI[t] = baseline + i[t]

Transmission is seasonally forced: ``beta`` at week w is multiplied by
the typical week-over-week growth seen at that calendar week in earlier
seasons (history only), relative to the current week. Without this the
model cannot know that January turns over and October takes off.

References:

- ``persistence``: the latest value moved by a resampled historical
  k-week log change. "Next week looks like this week, give or take what
  a week usually does." Hard to beat at one week.
- ``climatology``: values of the same calendar week (plus or minus two)
  in earlier seasons. "This time of year usually looks like this."

Honest limit: history uses finally revised values, not the first
reports available on the day. Early reports are revised by a few tenths
of a point, so real-time skill is somewhat lower for every forecaster.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import numpy as np

from eve_miro.core.evaluation.verification import Case
from eve_miro.domains._fetch import cached_get

FLUVIEW_URL = "https://api.delphi.cmu.edu/epidata/fluview/"
REGIONS: tuple[str, ...] = ("nat",) + tuple(f"hhs{i}" for i in range(1, 11))
HORIZONS: tuple[int, ...] = (1, 2, 4)
TARGETS: tuple[str, ...] = tuple(f"wili_{h}wk" for h in HORIZONS)
REFERENCES: tuple[str, ...] = ("persistence", "climatology")
DECIDING_TARGETS: tuple[str, ...] = ("wili_1wk", "wili_4wk")

FIRST_EPIWEEK = 200340
HOLDOUT_START = 201040  # origins from the 2010/11 season on; earlier weeks are history only


def fetch_wili(regions: tuple[str, ...] = REGIONS, *, last_epiweek: int = 203052) -> dict[str, list[tuple[int, float]]]:
    """Weekly (epiweek, wILI) per region, time-sorted. Fail closed."""
    out: dict[str, list[tuple[int, float]]] = {}
    for region in regions:
        doc = cached_get(
            FLUVIEW_URL,
            {"regions": region, "epiweeks": f"{FIRST_EPIWEEK}-{last_epiweek}"},
            max_age_hours=24.0,
        )
        if doc.get("result") != 1 or not doc.get("epidata"):
            raise ValueError(f"fluview returned no data for {region}: {doc.get('message')}")
        rows = sorted(
            (int(r["epiweek"]), float(r["wili"]))
            for r in doc["epidata"]
            if r.get("wili") is not None
        )
        if len(rows) < 300:
            raise ValueError(f"{region}: only {len(rows)} weeks of wILI")
        out[region] = rows
    return out


@dataclass(frozen=True)
class History:
    """wILI up to and including the origin week, and that week's number."""

    values: np.ndarray
    weeks: np.ndarray  # week-of-year for each value (1..53)


def _floor(x: np.ndarray, eps: float = 0.05) -> np.ndarray:
    return np.maximum(x, eps)


def seasonal_growth(values: np.ndarray, weeks: np.ndarray, half_width: int = 2) -> np.ndarray:
    """Typical log growth into each calendar week 1..52, from past seasons.

    Index w - 1 holds the median of log(y[t] / y[t-1]) over all t whose
    week-of-year is within ``half_width`` of w. Zeros when history is short.
    """
    y = np.log(_floor(np.asarray(values, dtype=float)))
    g = y[1:] - y[:-1]
    wk = np.asarray(weeks)[1:]
    out = np.zeros(52)
    if g.size < 104:
        return out
    for w in range(1, 53):
        dist = np.abs(((wk - w + 26) % 52) - 26)
        sel = g[dist <= half_width]
        if sel.size:
            out[w - 1] = float(np.median(sel))
    return out


@dataclass(frozen=True)
class SirForecaster:
    """Importance-sampled stochastic SIR. All settings are fixed a priori."""

    particles: int = 4000
    members: int = 200
    fit_weeks: int = 6
    obs_sigma: float = 0.12  # log-scale observation noise
    process_sigma: float = 0.15  # log-scale weekly transmission noise
    seasonal: bool = True
    # Upper bound on susceptible depletion per wILI point of incidence. A
    # season accumulates roughly 30 to 60 points; depleting more than about
    # half of the susceptible pool over that sets the scale.
    max_deplete: float = 0.015
    name: str = "sir"

    def forecast(self, history: History, seed: int) -> dict[str, np.ndarray]:
        rng = np.random.default_rng(seed)
        y = _floor(history.values)
        n = self.particles
        fit = y[-self.fit_weeks :]
        # History before the fit window only, so the forcing is not fitted twice.
        season = (
            seasonal_growth(history.values[: -self.fit_weeks], history.weeks[: -self.fit_weeks])
            if self.seasonal
            else np.zeros(52)
        )
        wk_now = int(history.weeks[-1])

        def forcing(offset: int) -> float:
            """Seasonal multiplier on beta for the step into week now + offset."""
            w = (wk_now - 1 + offset) % 52
            return float(np.exp(season[w] - season[(wk_now - 1) % 52]))
        # Baseline: non-influenza ILI level, from the quiet part of the last year.
        base = float(np.quantile(y[-52:], 0.1)) * rng.uniform(0.6, 1.0, n)
        beta = rng.uniform(0.6, 2.6, n)
        s = rng.uniform(0.2, 1.0, n)
        # i is measured in wILI points above baseline; depletion per point:
        deplete = rng.uniform(0.0, self.max_deplete, n)
        i = np.maximum(fit[0] - base, 0.02) * np.exp(rng.normal(0, 0.2, n))
        logw = np.zeros(n)
        for k, obs in enumerate(fit[1:]):
            f = forcing(k + 2 - self.fit_weeks)
            new = beta * f * s * i * np.exp(rng.normal(0, self.process_sigma, n))
            s = np.clip(s - deplete * new, 0.01, 1.0)
            i = np.maximum(new, 1e-4)
            pred = base + i
            logw += -0.5 * ((np.log(obs) - np.log(pred)) / self.obs_sigma) ** 2
        w = np.exp(logw - logw.max())
        w /= w.sum()
        pick = rng.choice(n, size=self.members, p=w)
        beta, s, i, base, deplete = beta[pick], s[pick], i[pick], base[pick], deplete[pick]
        # Anchor each member to the latest observation (the filter step).
        i = np.maximum(y[-1] - base, 1e-3)
        out: dict[str, np.ndarray] = {}
        for h in range(1, max(HORIZONS) + 1):
            new = beta * forcing(h) * s * i * np.exp(rng.normal(0, self.process_sigma, self.members))
            s = np.clip(s - deplete * new, 0.01, 1.0)
            i = np.maximum(new, 1e-4)
            if h in HORIZONS:
                out[f"wili_{h}wk"] = (base + i) * np.exp(rng.normal(0, self.obs_sigma, self.members))
        return out


@dataclass(frozen=True)
class Persistence:
    members: int = 200
    name: str = "persistence"

    def forecast(self, history: History, seed: int) -> dict[str, np.ndarray]:
        rng = np.random.default_rng(seed)
        logy = np.log(_floor(history.values))
        out: dict[str, np.ndarray] = {}
        for h in HORIZONS:
            changes = logy[h:] - logy[:-h]
            out[f"wili_{h}wk"] = np.exp(logy[-1] + rng.choice(changes, size=self.members))
        return out


@dataclass(frozen=True)
class SeasonalClimatology:
    members: int = 200
    half_width: int = 2
    name: str = "climatology"

    def forecast(self, history: History, seed: int) -> dict[str, np.ndarray]:
        rng = np.random.default_rng(seed)
        y, wk = _floor(history.values), history.weeks
        out: dict[str, np.ndarray] = {}
        for h in HORIZONS:
            target_week = (int(wk[-1]) - 1 + h) % 52 + 1
            dist = np.abs(((wk[:-52] - target_week + 26) % 52) - 26)
            pool = y[:-52][dist <= self.half_width]
            if pool.size < 5:
                raise ValueError("climatology: not enough earlier seasons")
            out[f"wili_{h}wk"] = rng.choice(pool, size=self.members)
        return out


def build_cases(
    series: dict[str, list[tuple[int, float]]],
    *,
    start_epiweek: int = HOLDOUT_START,
    stride: int = 2,
    min_history: int = 156,
) -> list[Case]:
    """One case every ``stride`` weeks per region, with all horizons observed."""
    cases: list[Case] = []
    hmax = max(HORIZONS)
    for region, rows in sorted(series.items()):
        ew = np.array([e for e, _ in rows])
        y = np.array([v for _, v in rows], dtype=float)
        wk = ew % 100
        first = max(min_history, int(np.searchsorted(ew, start_epiweek)))
        for o in range(first, len(y) - hmax, stride):
            cases.append(
                Case(
                    series=region,
                    origin=str(int(ew[o])),
                    history=History(values=y[: o + 1], weeks=wk[: o + 1]),
                    truth={f"wili_{h}wk": float(y[o + h]) for h in HORIZONS},
                )
            )
    return cases


def forecasters(members: int = 200) -> list[Any]:
    return [Persistence(members=members), SeasonalClimatology(members=members), SirForecaster(members=members)]

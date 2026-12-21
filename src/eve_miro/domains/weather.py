"""Weather domain: daily peak wind and rainfall one and three days ahead.

Typhoon risk in the Philippines is mostly a wind and rain question, and
those are quantities with issued forecasts and next-day observations, so
they can be verified every day.

This domain does not run its own atmosphere. Numerical weather
prediction already does that far better than anything here could. The
simulator is an *ensemble built on the issued forecast*: the
deterministic forecast for the target day, plus errors resampled from
that forecast's own recent track record at the same lead time ("error
dressing", Roulston and Smith 2003). That turns a single number into a
calibrated range and removes the forecast's local bias. Whether it
beats naive references is exactly what is measured.

Provenance: issued forecasts are FORECAST (Open-Meteo previous-runs
archive, value issued N days before each hour); truth is OBSERVED
(Open-Meteo archive, ERA5 reanalysis). The two never mix: errors are
computed only for days already observed at the origin.

References:

- ``persistence``: today's observed value plus a resampled historical
  k-day change. "Tomorrow is like today."
- ``climatology``: observed values within fifteen calendar days of the
  target date in earlier years. "This time of year is usually like this."

Targets: ``wind_max_1d``, ``wind_max_3d`` (km/h, daily maximum of hourly
10 m wind) and ``precip_1d``, ``precip_3d`` (mm, daily total).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Any

import numpy as np

from eve_miro.core.evaluation.verification import Case
from eve_miro.domains._fetch import cached_get

ARCHIVE_URL = "https://archive-api.open-meteo.com/v1/archive"
PREVIOUS_RUNS_URL = "https://previous-runs-api.open-meteo.com/v1/forecast"
LEADS: tuple[int, ...] = (1, 3)
TARGETS: tuple[str, ...] = ("wind_max_1d", "wind_max_3d", "precip_1d", "precip_3d")
REFERENCES: tuple[str, ...] = ("persistence", "climatology")
DECIDING_TARGETS: tuple[str, ...] = ("wind_max_1d", "wind_max_3d")

OBS_START = "2015-01-01"  # climatology history
FORECAST_START = "2024-02-01"  # first dates with issued-forecast history
VERIFY_START = "2024-06-01"  # leaves four months of errors to dress with
ARCHIVE_LAG_DAYS = 7  # reanalysis arrives about five days late


@dataclass(frozen=True)
class Location:
    name: str
    lat: float
    lon: float


LOCATIONS: tuple[Location, ...] = (
    Location("manila", 14.60, 121.00),
    Location("tuguegarao", 17.61, 121.73),
    Location("tacloban", 11.24, 125.00),
    Location("cebu", 10.32, 123.90),
    Location("davao", 7.07, 125.60),
    Location("naha", 26.21, 127.68),
)


def _daterange(start: str, end: str) -> list[str]:
    d0, d1 = date.fromisoformat(start), date.fromisoformat(end)
    return [(d0 + timedelta(days=i)).isoformat() for i in range((d1 - d0).days + 1)]


def _month_chunks(start: str, end: str) -> list[tuple[str, str]]:
    d0, d1 = date.fromisoformat(start), date.fromisoformat(end)
    out: list[tuple[str, str]] = []
    cur = d0
    while cur <= d1:
        nxt = date(cur.year + (cur.month == 12), cur.month % 12 + 1, 1)
        out.append((cur.isoformat(), min(nxt - timedelta(days=1), d1).isoformat()))
        cur = nxt
    return out


def default_end() -> str:
    return (datetime.now(timezone.utc).date() - timedelta(days=ARCHIVE_LAG_DAYS)).isoformat()


def fetch_observed(loc: Location, *, start: str = OBS_START, end: str) -> dict[str, np.ndarray]:
    """Daily observed peak wind and total precipitation. OBSERVED."""
    doc = cached_get(
        ARCHIVE_URL,
        {"latitude": loc.lat, "longitude": loc.lon, "start_date": start, "end_date": end,
         "daily": "wind_speed_10m_max,precipitation_sum", "timezone": "UTC"},
        max_age_hours=24.0, timeout=120.0,
    )
    daily = doc.get("daily") or {}
    days = daily.get("time") or []
    if len(days) < 400:
        raise ValueError(f"{loc.name}: archive returned {len(days)} days")
    return {
        "dates": np.array(days),
        "wind": np.array([np.nan if v is None else v for v in daily["wind_speed_10m_max"]], dtype=float),
        "precip": np.array([np.nan if v is None else v for v in daily["precipitation_sum"]], dtype=float),
    }


def fetch_issued(loc: Location, *, start: str = FORECAST_START, end: str) -> dict[str, np.ndarray]:
    """Daily values of forecasts issued 1 and 3 days ahead. FORECAST.

    Hour h of day D at lead N is the value issued N days before that
    hour, so every hour of a target day was issued by the end of the
    origin day. A day with any missing hour is NaN (never interpolated).
    """
    hourly = ",".join(
        f"{var}_previous_day{n}" for n in LEADS for var in ("wind_speed_10m", "precipitation")
    )
    dates: list[str] = []
    cols: dict[str, list[float]] = {f"{k}_{n}d": [] for n in LEADS for k in ("wind", "precip")}
    today = datetime.now(timezone.utc).date().isoformat()
    # One request per calendar month: the provider weighs a request by
    # variables times days, and a year of hourly data in one call both
    # stalls and burns the free daily quota. Closed months never change,
    # so they are cached for good.
    for c_start, c_end in _month_chunks(start, end):
        doc = cached_get(
            PREVIOUS_RUNS_URL,
            {"latitude": loc.lat, "longitude": loc.lon, "start_date": c_start, "end_date": c_end,
             "hourly": hourly, "timezone": "UTC"},
            max_age_hours=None if c_end < today else 24.0, timeout=60.0,
        )
        h = doc.get("hourly") or {}
        times = h.get("time") or []
        if len(times) % 24:
            raise ValueError(f"{loc.name}: issued-forecast hours are not whole days")
        n_days = len(times) // 24
        dates.extend(t[:10] for t in times[::24])
        for n in LEADS:
            w = np.array([np.nan if v is None else v for v in h[f"wind_speed_10m_previous_day{n}"]], dtype=float)
            p = np.array([np.nan if v is None else v for v in h[f"precipitation_previous_day{n}"]], dtype=float)
            cols[f"wind_{n}d"].extend(w.reshape(n_days, 24).max(axis=1))  # NaN if any hour missing
            cols[f"precip_{n}d"].extend(p.reshape(n_days, 24).sum(axis=1))
    out: dict[str, np.ndarray] = {"dates": np.array(dates)}
    out.update({k: np.array(v, dtype=float) for k, v in cols.items()})
    return out


# -- forecasters -------------------------------------------------------------


@dataclass(frozen=True)
class History:
    """Everything known at the end of the origin day.

    ``obs_*`` run from the archive start to the origin day. ``day_of_year``
    matches them. ``issued`` maps a target to (forecast for the target
    day, past forecasts at that lead, the observations they were for),
    where every past pair is for a day on or before the origin.
    """

    obs: dict[str, np.ndarray]
    day_of_year: np.ndarray
    issued: dict[str, tuple[float, np.ndarray, np.ndarray]]


def _var(target: str) -> str:
    return "wind" if target.startswith("wind") else "precip"


def _lead(target: str) -> int:
    return int(target.rsplit("_", 1)[1][:-1])


@dataclass(frozen=True)
class DressedForecast:
    """Issued forecast plus resampled errors from its own recent record."""

    members: int = 200
    window: int = 60
    name: str = "nwp_dressed"

    def forecast(self, history: History, seed: int) -> dict[str, np.ndarray]:
        rng = np.random.default_rng(seed)
        out: dict[str, np.ndarray] = {}
        for target, (fc, past_fc, past_obs) in history.issued.items():
            ok = np.isfinite(past_fc) & np.isfinite(past_obs)
            err = (past_obs - past_fc)[ok][-self.window :]
            if err.size < 20 or not np.isfinite(fc):
                raise ValueError(f"{self.name}: too little forecast history for {target}")
            out[target] = np.maximum(fc + rng.choice(err, size=self.members), 0.0)
        return out


@dataclass(frozen=True)
class Persistence:
    members: int = 200
    lookback: int = 365
    name: str = "persistence"

    def forecast(self, history: History, seed: int) -> dict[str, np.ndarray]:
        rng = np.random.default_rng(seed)
        out: dict[str, np.ndarray] = {}
        for target in history.issued:
            y = history.obs[_var(target)][-self.lookback :]
            k = _lead(target)
            changes = y[k:] - y[:-k]
            changes = changes[np.isfinite(changes)]
            out[target] = np.maximum(y[-1] + rng.choice(changes, size=self.members), 0.0)
        return out


@dataclass(frozen=True)
class Climatology:
    members: int = 200
    half_width: int = 15
    name: str = "climatology"

    def forecast(self, history: History, seed: int) -> dict[str, np.ndarray]:
        rng = np.random.default_rng(seed)
        out: dict[str, np.ndarray] = {}
        doy = history.day_of_year
        for target in history.issued:
            y = history.obs[_var(target)]
            target_doy = (int(doy[-1]) - 1 + _lead(target)) % 365 + 1
            dist = np.abs(((doy[:-300] - target_doy + 182) % 365) - 182)
            pool = y[:-300][(dist <= self.half_width) & np.isfinite(y[:-300])]
            if pool.size < 30:
                raise ValueError("climatology: not enough earlier years")
            out[target] = rng.choice(pool, size=self.members)
        return out


# -- cases -------------------------------------------------------------------


def build_cases(
    loc: Location,
    observed: dict[str, np.ndarray],
    issued: dict[str, np.ndarray],
    *,
    start: str = VERIFY_START,
    stride: int = 3,
) -> list[Case]:
    """One case every ``stride`` days from ``start`` where all targets verify."""
    od = [str(d) for d in observed["dates"]]
    obs_index = {d: i for i, d in enumerate(od)}
    fd = [str(d) for d in issued["dates"]]
    fc_index = {d: i for i, d in enumerate(fd)}
    doy_all = np.array([date.fromisoformat(d).timetuple().tm_yday for d in od])
    # obs aligned to the issued-forecast calendar, for error histories
    obs_on_fc = {
        v: np.array([observed[v][obs_index[d]] if d in obs_index else np.nan for d in fd])
        for v in ("wind", "precip")
    }
    cases: list[Case] = []
    max_lead = max(LEADS)
    for d in _daterange(start, od[-1])[::stride]:
        if d not in obs_index or d not in fc_index:
            continue
        o, f = obs_index[d], fc_index[d]
        if o + max_lead >= len(od) or f + max_lead >= len(fd):
            break
        truth: dict[str, float] = {}
        issued_now: dict[str, tuple[float, np.ndarray, np.ndarray]] = {}
        for lead in LEADS:
            for var, prefix in (("wind", "wind_max"), ("precip", "precip")):
                target = f"{prefix}_{lead}d"
                truth[target] = float(observed[var][o + lead])
                col = issued[f"{var}_{lead}d"]
                # past pairs: target days up to and including the origin day
                issued_now[target] = (float(col[f + lead]), col[: f + 1], obs_on_fc[var][: f + 1])
        if not all(np.isfinite(v) for v in truth.values()):
            continue
        if not all(np.isfinite(v[0]) for v in issued_now.values()):
            continue
        cases.append(
            Case(
                series=loc.name,
                origin=d,
                history=History(
                    obs={v: observed[v][: o + 1] for v in ("wind", "precip")},
                    day_of_year=doy_all[: o + 1],
                    issued=issued_now,
                ),
                truth=truth,
            )
        )
    return cases


def forecasters(members: int = 200) -> list[Any]:
    return [Persistence(members=members), Climatology(members=members), DressedForecast(members=members)]

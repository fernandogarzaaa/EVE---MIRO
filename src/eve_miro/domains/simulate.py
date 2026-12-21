"""Ask a domain simulator for its range right now, with its track record.

``simulate(domain, ...)`` pulls the latest public observations, runs the
domain's simulator and its naive references forward from now, and
returns ranges (10th, 50th, 90th percentile) per target. Every answer
carries the domain's trust label from the last verification run, and the
reference ranges next to the simulator's, so a reader can see what a
naive guess says and whether the simulator has earned the right to
differ from it.

A ``what_if`` makes the run conditional (a hypothetical mainshock, a
market shock template). Conditional runs describe "if this happens",
never how likely it is, and are labelled as such.

Nothing here predicts a specific event. Output is SIMULATED.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import numpy as np

from eve_miro.domains.registry import MARKET_DIR, VERIFICATION_DIR

SIM_DISCLAIMER = (
    "SIMULATED. A range of plausible outcomes under stated assumptions, with "
    "the simulator's measured track record attached. Not a prediction of a "
    "specific event and not advice."
)


def _ranges(ens: dict[str, np.ndarray]) -> dict[str, dict[str, float]]:
    out: dict[str, dict[str, float]] = {}
    for target, x in ens.items():
        x = np.asarray(x, dtype=float)
        p10, p50, p90 = np.quantile(x, [0.1, 0.5, 0.9])
        out[target] = {"p10": float(p10), "p50": float(p50), "p90": float(p90), "mean": float(x.mean())}
    return out


def _trust(domain: str, verification_dir: Path, market_dir: Path) -> dict[str, Any]:
    path = (market_dir / "backtest_holdout.json") if domain == "market" else (verification_dir / f"{domain}.json")
    if not path.is_file():
        return {
            "recommendation": "DO_NOT_USE",
            "reason": "this domain has not been verified on this installation; run the verification first",
            "targets": {},
        }
    t = json.loads(path.read_text(encoding="utf-8")).get("trust") or {}
    return {
        "recommendation": t.get("recommendation", "DO_NOT_USE"),
        "reason": t.get("reason", ""),
        "evidence": t.get("evidence", ""),
        "targets": {
            k: {
                "recommendation": v.get("recommendation"),
                "skill_vs_best_reference": v.get("skill_vs_best_reference"),
                "best_reference": v.get("best_reference"),
                "coverage80": v.get("coverage80"),
            }
            for k, v in (t.get("targets") or {}).items()
        },
    }


def _answer(
    *,
    domain: str,
    series: str,
    horizon: str,
    simulator: str,
    ensembles: dict[str, dict[str, np.ndarray]],
    what_if: dict[str, Any] | None,
    context: dict[str, Any],
    probabilities: dict[str, float] | None,
    verification_dir: Path,
    market_dir: Path,
) -> dict[str, Any]:
    trust = _trust(domain, verification_dir, market_dir)
    if what_if:
        note = (
            "Conditional run: ranges assume the stated event happens. They say nothing "
            "about how likely it is. The trust label is for the unconditional simulator."
        )
    elif trust["recommendation"] == "USE":
        note = "The simulator has beaten the naive references on past data for the deciding targets."
    elif trust["recommendation"] == "CAUTION":
        note = "The simulator has not been distinguishable from a naive reference; read both ranges."
    else:
        note = "The simulator has not earned trust on past data; prefer the reference ranges."
    return {
        "domain": domain,
        "series": series,
        "issued_at": datetime.now(timezone.utc).isoformat(),
        "horizon": horizon,
        "provenance": "SIMULATED",
        "what_if": what_if,
        "simulator": simulator,
        "ranges": _ranges(ensembles[simulator]),
        "reference_ranges": {k: _ranges(v) for k, v in ensembles.items() if k != simulator},
        "probabilities": probabilities or {},
        "trust": trust,
        "how_to_read": note,
        "context": context,
        "disclaimer": SIM_DISCLAIMER,
    }


# -- domains -----------------------------------------------------------------


def simulate_seismic(
    *,
    region: str = "philippines",
    days: float = 7.0,
    members: int = 500,
    mainshock: float | None = None,
    verification_dir: Path = VERIFICATION_DIR,
    market_dir: Path = MARKET_DIR,
    seed: int | None = None,
) -> dict[str, Any]:
    from eve_miro.domains import seismic as sm

    reg = next((r for r in sm.REGIONS if r.name == region), None)
    if reg is None:
        raise ValueError(f"unknown region {region!r} (have: {', '.join(r.name for r in sm.REGIONS)})")
    doc_path = verification_dir / "seismic.json"
    if not doc_path.is_file():
        raise FileNotFoundError("no fitted seismic parameters; run `eve-miro verify seismic` first")
    fitted = (json.loads(doc_path.read_text(encoding="utf-8")).get("fitted") or {}).get(region) or {}
    if "latest" not in fitted:
        raise FileNotFoundError(f"no fitted parameters for {region}; run `eve-miro verify seismic`")
    params = sm.EtasParams(**fitted["latest"])
    now = datetime.now(timezone.utc)
    catalog = sm.fetch_catalog(reg, start=sm.TRAIN_START, end=now.date().isoformat())
    t0 = now.timestamp() / 86400.0
    t, m = catalog[:, 0], catalog[:, 1]
    what_if = None
    if mainshock is not None:
        if not (reg.mc <= mainshock <= sm.M_MAX):
            raise ValueError(f"mainshock magnitude must be in [{reg.mc}, {sm.M_MAX}]")
        t = np.append(t, t0 - 1e-3)
        m = np.append(m, float(mainshock))
        what_if = {"hypothetical_mainshock_magnitude": float(mainshock), "when": "just before now"}
    hist = sm.History(t=t, m=m, t0=t0, days=days, mc=reg.mc)
    seed = int(seed if seed is not None else t0 * 1000) % (2**31)
    ens = {fc.name: fc.forecast(hist, seed + i) for i, fc in enumerate(sm.forecasters_for(params, window_days=days, members=members))}
    mx = ens["etas"]["max_magnitude"]
    recent = t >= t0 - 30.0
    return _answer(
        domain="seismic", series=region, horizon=f"{days:g} days", simulator="etas",
        ensembles=ens, what_if=what_if,
        context={
            "magnitude_threshold": reg.mc,
            "events_last_30_days": int(recent.sum()) - (1 if mainshock is not None else 0),
            "largest_last_30_days": float(m[recent].max()) if recent.any() else None,
            "catalogue": "USGS FDSN (OBSERVED)",
        },
        probabilities={
            f"at_least_one_m{x:g}_or_larger": float(np.mean(mx >= x)) for x in (5.0, 6.0, 7.0) if x > reg.mc
        },
        verification_dir=verification_dir, market_dir=market_dir,
    )


def simulate_epidemic(
    *,
    region: str = "nat",
    members: int = 500,
    verification_dir: Path = VERIFICATION_DIR,
    market_dir: Path = MARKET_DIR,
    seed: int | None = None,
) -> dict[str, Any]:
    from eve_miro.domains import epidemic as ep

    if region not in ep.REGIONS:
        raise ValueError(f"unknown region {region!r} (have: {', '.join(ep.REGIONS)})")
    rows = ep.fetch_wili((region,))[region]
    ew = np.array([e for e, _ in rows])
    y = np.array([v for _, v in rows], dtype=float)
    hist = ep.History(values=y, weeks=ew % 100)
    seed = int(seed if seed is not None else ew[-1])
    ens = {fc.name: fc.forecast(hist, seed + i) for i, fc in enumerate(ep.forecasters(members))}
    return _answer(
        domain="epidemic", series=region, horizon="1, 2 and 4 weeks", simulator="sir",
        ensembles=ens, what_if=None,
        context={
            "latest_epiweek": int(ew[-1]),
            "latest_wili_percent": float(y[-1]),
            "source": "CDC ILINet wILI via Delphi Epidata (OBSERVED)",
        },
        probabilities=None, verification_dir=verification_dir, market_dir=market_dir,
    )


def simulate_weather(
    *,
    location: str = "manila",
    members: int = 500,
    verification_dir: Path = VERIFICATION_DIR,
    market_dir: Path = MARKET_DIR,
    seed: int | None = None,
) -> dict[str, Any]:
    from eve_miro.domains import weather as wx
    from eve_miro.domains._fetch import cached_get

    loc = next((x for x in wx.LOCATIONS if x.name == location), None)
    if loc is None:
        raise ValueError(f"unknown location {location!r} (have: {', '.join(x.name for x in wx.LOCATIONS)})")
    end = wx.default_end()
    observed = wx.fetch_observed(loc, end=end)
    issued = wx.fetch_issued(loc, end=end)
    live = cached_get(
        "https://api.open-meteo.com/v1/forecast",
        {"latitude": loc.lat, "longitude": loc.lon, "daily": "wind_speed_10m_max,precipitation_sum",
         "forecast_days": 5, "timezone": "UTC"},
        max_age_hours=3.0,
    )["daily"]
    today = datetime.now(timezone.utc).date().isoformat()
    if today not in live["time"]:
        raise ValueError("live forecast does not include today")
    i0 = live["time"].index(today)
    fd = [str(d) for d in issued["dates"]]
    obs_index = {str(d): i for i, d in enumerate(observed["dates"])}
    obs_on_fc = {
        v: np.array([observed[v][obs_index[d]] if d in obs_index else np.nan for d in fd])
        for v in ("wind", "precip")
    }
    issued_now: dict[str, tuple[float, np.ndarray, np.ndarray]] = {}
    for lead in wx.LEADS:
        for var, prefix, key in (("wind", "wind_max", "wind_speed_10m_max"), ("precip", "precip", "precipitation_sum")):
            value = live[key][i0 + lead]
            if value is None:
                raise ValueError(f"live forecast has no {key} at lead {lead}")
            issued_now[f"{prefix}_{lead}d"] = (float(value), issued[f"{var}_{lead}d"], obs_on_fc[var])
    doy = np.array([datetime.fromisoformat(str(d)).timetuple().tm_yday for d in observed["dates"]])
    hist = wx.History(obs={v: observed[v] for v in ("wind", "precip")}, day_of_year=doy, issued=issued_now)
    seed = int(seed if seed is not None else datetime.now(timezone.utc).toordinal())
    ens = {fc.name: fc.forecast(hist, seed + i) for i, fc in enumerate(wx.forecasters(members))}
    return _answer(
        domain="weather", series=location, horizon="1 and 3 days", simulator="nwp_dressed",
        ensembles=ens, what_if=None,
        context={
            "issued_forecast": {k: v[0] for k, v in issued_now.items()},
            "units": {"wind_max": "km/h", "precip": "mm"},
            "observed_through": str(observed["dates"][-1]),
            "note": "Persistence and climatology are anchored on the last reanalysis day, about a week old.",
            "source": "Open-Meteo forecast (FORECAST) and ERA5 archive (OBSERVED)",
        },
        probabilities={
            f"wind_max_{lead}d_at_least_{thr}_kmh": float(np.mean(ens["nwp_dressed"][f"wind_max_{lead}d"] >= thr))
            for lead in wx.LEADS for thr in (40, 60, 90)
        },
        verification_dir=verification_dir, market_dir=market_dir,
    )


def simulate_market(
    *,
    ticker: str = "SPY",
    scenario: str | None = None,
    members: int = 200,
    horizon: int = 20,
    verification_dir: Path = VERIFICATION_DIR,
    market_dir: Path = MARKET_DIR,
    seed: int | None = None,
) -> dict[str, Any]:
    from eve_miro.cli import market_backtest as mb
    from eve_miro.core.evaluation.market_backtest import Climatology, GaussianWalk, SimForecaster
    from eve_miro.core.evaluation.market_events import template_shocks
    from eve_miro.core.evaluation.scoring import window_statistics

    grounding = mb.load_grounding()
    params, response = mb._load_calibration(mb.CALIBRATION_V2)
    rows = mb.load_closes((ticker.upper(),))[ticker.upper()]
    rets = np.diff(np.log(np.array([c for _, c in rows], dtype=float)))
    what_if = None
    shocks: tuple = ()
    if scenario:
        shocks = template_shocks(scenario)
        what_if = {"market_scenario": scenario, "interventions": len(shocks)}
    seed = int(seed if seed is not None else len(rets) * 7919)
    fcs = [
        Climatology(),
        GaussianWalk(),
        SimForecaster(name="sim_v2_grounded", params=params, grounding=grounding,
                      vol_response=response, shocks=shocks),
    ]
    ens = {fc.name: window_statistics(fc.sample(rets, horizon, members, seed + i)) for i, fc in enumerate(fcs)}
    dd = ens["sim_v2_grounded"]["max_drawdown"]
    return _answer(
        domain="market", series=ticker.upper(), horizon=f"{horizon} trading days",
        simulator="sim_v2_grounded", ensembles=ens, what_if=what_if,
        context={
            "last_close_date": rows[-1][0],
            "last_close": rows[-1][1],
            "grounded_daily_volatility": grounding.sigma_daily(rets),
            "units": {"realized_vol": "annualized", "max_drawdown": "fraction", "terminal_return": "log return"},
            "source": "yfinance daily closes (OBSERVED)",
        },
        probabilities={
            f"drawdown_worse_than_{int(x * 100)}pct": float(np.mean(dd <= -x)) for x in (0.05, 0.10, 0.20)
        },
        verification_dir=verification_dir, market_dir=market_dir,
    )


SIMULATORS = {
    "seismic": simulate_seismic,
    "epidemic": simulate_epidemic,
    "weather": simulate_weather,
    "market": simulate_market,
}

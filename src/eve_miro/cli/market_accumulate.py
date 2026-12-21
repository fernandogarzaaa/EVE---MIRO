"""eve-miro market-accumulate: weekly live forecast verification.

Every week the baseline simulator makes the forecast it would have made
20 trading days ago, using only bars up to that cutoff, and the realized
window since then is used to score it. One record per ISO week is
appended to the trust ledger (``storage/market/trust_ledger.jsonl``).

What is scored (ledger schema 2):

- An ensemble of simulated 20-day paths per ticker from the version 2
  simulator, its fundamental volatility grounded in observed trailing
  volatility at the cutoff.
- The same window statistics from naive references (climatology, a
  random walk at trailing volatility, a random walk at the grounded
  volatility).
- CRPS, 80% interval coverage and PIT per ticker, model and target.

Trust is skill against the best reference (``core/reality/skill_trust``),
taken from the walk-forward holdout backtest until the live ledger has
enough independent weeks to stand on its own.

Shock scenarios are not scored here. Comparing a crash template with
whatever the last month happened to be is a category error; they are
verified conditionally by ``eve-miro market-backtest shocks`` and their
verdicts are carried into the trust summary from that file.

Schema 1 records (weeks 2026-W41 to 2026-W52) stay in the ledger file
for the audit trail and are excluded from trust: they were produced by
the version 1 engine with the mid-fallback bug, a fixed seed, an
uncalibrated population, and the shock-versus-calm comparison.

Data: live yfinance daily bars (fail closed), live VIX, FRED macro and
GDELT news counts for context (soft skip). Nothing is fabricated.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Awaitable, Callable

import numpy as np

from eve_miro.cli.market_sim import (
    _run_scenario,
    summary_path,
)
from eve_miro.core.calibration.params import AGENTS_TOTAL, CalibrationParams
from eve_miro.core.evaluation.market_backtest import (
    REFERENCES,
    Climatology,
    GaussianWalk,
    GroundingRule,
    SimForecaster,
    evaluate_origin,
    scale_for_sigma,
    summarize,
)
from eve_miro.core.orchestration.market_alignment import SCENARIO_CLASSES
from eve_miro.core.reality.skill_trust import (
    MIN_DATES,
    SkillTrust,
    skill_trust_from_summary,
)
from eve_miro.core.reality.jev_scoring import (
    JEV_NOTE,
    build_market_state,
    jev_enabled,
    judge_alignment,
    render_market_state,
    score_scenario_relevance,
)
from eve_miro.errors import EngineNotConfigured, ProviderError
from eve_miro.paths import REPO_ROOT

TICKERS = ("SPY", "AAPL", "QQQ", "IWM")
HORIZON_DAYS = 20
ACCUM_HOURS = HORIZON_DAYS * 24  # simulated horizon of the dashboard run
ACCUM_MEMBERS = 50
STRIDE_DAYS = 5  # one record a week: consecutive windows overlap by 15 days
# Two years behind the cutoff for grounding and climatology, plus the window.
MIN_BARS_PER_TICKER = 504 + HORIZON_DAYS + 5
BARS_PERIOD = "5y"
EXPERIMENT_ID = "market-accumulate"
SCHEMA = 2
BASELINE_SCENARIO = "baseline_001"
BASELINE_CLASS = "baseline"
PRODUCT_MODEL = "sim_v2_grounded"
FRED_KEY_ENV = "FRED_API_KEY"

LEDGER_PATH = REPO_ROOT / "storage" / "market" / "trust_ledger.jsonl"
TRUST_SUMMARY_PATH = REPO_ROOT / "storage" / "market" / "trust_summary.json"
CALIBRATION_RESULT_PATH = (
    REPO_ROOT / "storage" / "market" / "calibration_result_v2.json"
)
GROUNDING_RESULT_PATH = REPO_ROOT / "storage" / "market" / "grounding_result.json"
BACKTEST_PATH = REPO_ROOT / "storage" / "market" / "backtest_holdout.json"
SHOCK_BACKTEST_PATH = REPO_ROOT / "storage" / "market" / "shock_backtest.json"

TRUST_DISCLAIMER = (
    "Trust is skill against naive references on realized windows: whether "
    "the simulator's distributions of volatility and drawdown were better "
    "calibrated than a guess from history. It is not a price forecast."
)
LEGACY_NOTE = (
    "Schema 1 records are kept for the audit trail and excluded from trust. "
    "They came from the version 1 engine (mid-fallback bug, fixed seed, "
    "uncalibrated population) and compared shock scenarios with calm weeks."
)


def fail(msg: str) -> int:
    print(f"error: {msg}", file=sys.stderr)
    return 1


def iso_week(dt: datetime) -> str:
    year, week, _ = dt.isocalendar()
    return f"{year}-W{week:02d}"


def week_seed(week: str) -> int:
    """Deterministic per-week seed base (stable within a week, distinct across weeks).

    The scenario YAMLs carry one fixed seed, so without this every weekly
    run replays the same seeded path and the ledger accumulates
    near-duplicate records. Deriving the seed from the ISO week keeps
    re-runs of one week reproducible while making each week's alignment
    an independent draw.
    """
    try:
        return int(week[:4]) * 100 + int(week[-2:])
    except ValueError:
        return 202411


# -- live data fetching -------------------------------------------------


async def fetch_live_bars(
    tickers: tuple[str, ...] = TICKERS,
) -> list[dict[str, Any]]:
    """Fetch live daily bars via yfinance. Fail closed on any problem.

    Returns fixture-shaped rows (ticker/close/date). Drops a trailing bar
    dated today (UTC) because it is an incomplete session, so the
    realized window always ends on the latest complete bar.
    """
    from eve_miro.providers.markets_bars import download_history

    async def one(ticker: str) -> list[dict[str, Any]]:
        payload = await asyncio.to_thread(
            download_history, ticker, period=BARS_PERIOD, interval="1d"
        )
        return payload.get("bars") or []

    rows: list[dict[str, Any]] = []
    today = datetime.now(timezone.utc).date()
    for ticker in tickers:
        try:
            bars = await one(ticker)
        except Exception as exc:
            raise ProviderError(
                f"live bars fetch failed for {ticker}: {exc}"
            ) from exc
        kept = 0
        for bar in bars:
            close = bar.get("close")
            date = bar.get("date")
            if not isinstance(close, (int, float)) or not date:
                continue
            try:
                bar_date = datetime.fromisoformat(
                    str(date).replace("Z", "+00:00")
                ).date()
            except ValueError:
                continue
            if bar_date >= today:
                continue  # incomplete session
            rows.append(
                {"ticker": ticker, "close": float(close), "date": str(date)}
            )
            kept += 1
        if kept < MIN_BARS_PER_TICKER:
            raise ProviderError(
                f"live bars for {ticker}: only {kept} complete bars, "
                f"need at least {MIN_BARS_PER_TICKER}"
            )
    if not rows:
        raise ProviderError("live bars fetch produced no usable rows")
    return rows


async def fetch_vix() -> float | None:
    """Latest live VIX close for ledger context. Soft-fail: None on error."""
    from eve_miro.providers.markets_bars import download_history

    try:
        payload = await asyncio.to_thread(
            download_history, "^VIX", period="1mo", interval="1d"
        )
        bars = [b for b in (payload.get("bars") or []) if b.get("close")]
        if not bars:
            return None
        return float(bars[-1]["close"])
    except Exception as exc:
        print(f"warn: VIX fetch failed ({exc}); continuing without it")
        return None


async def fetch_macro() -> dict[str, Any] | None:
    """FRED macro snapshot. Precedence: FRED_MACRO_JSON file, then FRED_API_KEY live.

    A corrupt file is a loud soft skip (warn + continue without macro); this is
    deliberate for the weekly run, where a stale macro file must never block the
    ledger. Neither set means a clean skip.
    """
    from eve_miro.providers import macro_fred

    file_path = (os.environ.get(macro_fred.FILE_ENV) or "").strip()
    try:
        if file_path:
            payload = macro_fred.read_file_payload(file_path)
        elif (os.environ.get(FRED_KEY_ENV) or "").strip():
            payload = await macro_fred._live_payload()
        else:
            print("note: FRED_API_KEY not set and FRED_MACRO_JSON not set; skipping macro snapshot")
            return None
    except Exception as exc:
        print(f"warn: FRED macro unavailable ({exc}); continuing without macro")
        return None
    out: dict[str, Any] = {}
    for series_id, series in (payload.get("series") or {}).items():
        obs = (series.get("observations") or [])
        if obs:
            out[series_id] = {
                "date": obs[0].get("date"),
                "value": obs[0].get("value"),
            }
    return out or None


async def fetch_news_counts() -> dict[str, Any] | None:
    """GDELT market-news article count for context. Soft skip on failure."""
    try:
        from eve_miro.providers.common import http_get_json
        from eve_miro.providers.news_markets import DOC_URL, QUERY

        payload = await http_get_json(
            DOC_URL,
            params={
                "query": QUERY,
                "mode": "ArtList",
                "maxrecords": 10,
                "format": "json",
            },
            timeout=20.0,
        )
        articles = (payload or {}).get("articles") or []
        return {"n_articles": len(articles), "query": QUERY}
    except Exception as exc:
        print(f"warn: GDELT fetch failed ({exc}); continuing without news")
        return None


# -- calibrated configuration ----------------------------------------------


def load_calibration(path: Path | None = None) -> dict[str, Any]:
    """Load the version 2 calibration. Fail closed when missing or malformed.

    Running uncalibrated while claiming calibration would be fabrication.
    """
    path = path or CALIBRATION_RESULT_PATH
    if not path.is_file():
        raise FileNotFoundError(
            f"calibration result missing at {path}; cannot run the "
            "accumulation job without fitted parameters"
        )
    doc = json.loads(path.read_text(encoding="utf-8"))
    params = CalibrationParams.from_dict(doc["best"]["params"])
    if params.model_version < 2:
        raise ValueError(
            f"{path} is a version 1 calibration (no fundamental process); "
            "the accumulation job needs version 2"
        )
    resp_path = path.with_name("vol_response.json")
    if not resp_path.is_file():
        raise FileNotFoundError(
            f"volatility response curve missing at {resp_path}; run "
            "`eve-miro market-backtest vol-response`"
        )
    response = tuple(
        (float(a), float(b))
        for a, b in json.loads(resp_path.read_text(encoding="utf-8"))["response"]
    )
    return {"params": params, "vol_response": response, "source": path.name}


def agent_config_from_params(
    params: CalibrationParams,
) -> tuple[dict[str, dict[str, Any]], dict[str, float]]:
    """Engine agent_kwargs and agent_mix at the calibrated operating point.

    The calibration was fitted at AGENTS_TOTAL agents; the mix reproduces
    its agent counts exactly.
    """
    kwargs = {
        "market_maker": params.market_maker_kwargs(),
        "momentum": params.momentum_kwargs(),
        "noise": params.noise_kwargs(),
        "fundamental": {"tolerance": params["fund_tolerance"]},
    }
    counts = params.agent_counts(AGENTS_TOTAL)
    total = sum(counts.values()) or 1
    mix = {k: counts[k] / total for k in ("market_maker", "momentum", "noise", "fundamental")}
    return kwargs, mix


def load_calibrated_agent_config(
    path: Path | None = None,
) -> tuple[dict[str, dict[str, Any]], dict[str, float]]:
    """Agent config from the committed calibration file. Fail closed."""
    return agent_config_from_params(load_calibration(path)["params"])


def load_grounding(path: Path | None = None) -> GroundingRule:
    path = path or GROUNDING_RESULT_PATH
    if not path.is_file():
        raise FileNotFoundError(
            f"grounding rule missing at {path}; run "
            "`eve-miro market-backtest select-grounding` first"
        )
    sel = json.loads(path.read_text(encoding="utf-8"))["selected"]
    return GroundingRule(weight=float(sel["weight"]), trail=int(sel["trail"]), long=int(sel["long"]))


# -- ledger ----------------------------------------------------------------


def read_ledger(path: Path = LEDGER_PATH) -> list[dict[str, Any]]:
    """Read the JSONL trust ledger. Fail closed on corrupt lines."""
    if not path.is_file():
        return []
    records: list[dict[str, Any]] = []
    for lineno, line in enumerate(
        path.read_text(encoding="utf-8").splitlines(), start=1
    ):
        if not line.strip():
            continue
        try:
            rec = json.loads(line)
        except json.JSONDecodeError as exc:
            raise ValueError(
                f"corrupt ledger line {lineno} in {path}: {exc}"
            ) from exc
        if not isinstance(rec, dict) or "week" not in rec:
            raise ValueError(
                f"corrupt ledger line {lineno} in {path}: not a record"
            )
        records.append(rec)
    return records


def append_ledger(records: list[dict[str, Any]], path: Path = LEDGER_PATH) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        for rec in records:
            fh.write(json.dumps(rec) + "\n")


def is_forecast_record(rec: dict[str, Any]) -> bool:
    return int(rec.get("schema") or 1) >= 2 and isinstance(rec.get("forecast"), dict)


def week_recorded(records: list[dict[str, Any]], week: str) -> bool:
    """True when the week already has a schema 2 forecast record."""
    return any(r.get("week") == week and is_forecast_record(r) for r in records)


# -- forecast scoring --------------------------------------------------------


def closes_from_bars(bars: list[dict[str, Any]]) -> dict[str, list[tuple[str, float]]]:
    """Group fixture-shaped bar rows into sorted (date, close) per ticker."""
    out: dict[str, list[tuple[str, float]]] = {}
    for r in bars:
        out.setdefault(str(r["ticker"]), []).append((str(r["date"])[:10], float(r["close"])))
    for rows in out.values():
        rows.sort()
    return out


def score_week(
    closes: dict[str, list[tuple[str, float]]],
    *,
    params: CalibrationParams,
    vol_response: tuple[tuple[float, float], ...],
    grounding: GroundingRule,
    seed: int,
    members: int = ACCUM_MEMBERS,
    horizon: int = HORIZON_DAYS,
) -> dict[str, Any]:
    """Score the forecast made ``horizon`` days ago against the realized window.

    The origin is the close ``horizon`` trading days before the latest
    complete bar; every forecaster sees only returns up to that close.
    """
    forecasters = [
        Climatology(),
        GaussianWalk(),
        GaussianWalk(name="gbm_grounded", grounding=grounding),
        SimForecaster(
            name=PRODUCT_MODEL, params=params.to_dict(), grounding=grounding,
            vol_response=vol_response,
        ),
    ]
    per_ticker: dict[str, Any] = {}
    origins: set[str] = set()
    ends: set[str] = set()
    for ti, (ticker, rows) in enumerate(sorted(closes.items())):
        px = np.array([c for _, c in rows], dtype=float)
        if len(px) < MIN_BARS_PER_TICKER or np.any(px <= 0):
            raise ProviderError(
                f"{ticker}: {len(px)} usable closes, need {MIN_BARS_PER_TICKER} positive ones"
            )
        rets = np.diff(np.log(px))
        o = len(rets) - horizon
        scored = evaluate_origin(
            ticker=ticker, ticker_index=ti, returns=rets, origin_index=o,
            origin_date=rows[o][0], horizon=horizon, members=members,
            forecasters=forecasters, base_seed=seed,
        )
        origins.add(rows[o][0])
        ends.add(rows[-1][0])
        block: dict[str, Any] = {
            "origin": rows[o][0],
            "window_end": rows[-1][0],
            "grounded_vol_daily": round(grounding.sigma_daily(rets[:o]), 6),
            "models": {},
        }
        for r in scored:
            block["models"].setdefault(r["model"], {})[r["target"]] = {
                "crps": round(r["crps"], 6),
                "covered": r["covered"],
                "pit": round(r["pit"], 4),
                "observed": round(r["observed"], 6),
                "ens_lo": round(r["ens_lo"], 6),
                "ens_median": round(r["ens_median"], 6),
                "ens_hi": round(r["ens_hi"], 6),
            }
        per_ticker[ticker] = block
    return {
        "origin": max(origins),
        "window_end": max(ends),
        "horizon": horizon,
        "members": members,
        "tickers": per_ticker,
    }


def forecast_rows(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Flatten schema 2 ledger records into backtest-shaped score rows."""
    rows: list[dict[str, Any]] = []
    for rec in records:
        if not is_forecast_record(rec):
            continue
        for ticker, block in (rec["forecast"].get("tickers") or {}).items():
            for model, targets in (block.get("models") or {}).items():
                for target, e in targets.items():
                    rows.append(
                        {
                            "ticker": ticker,
                            "origin": block.get("origin") or rec["forecast"].get("origin"),
                            "model": model,
                            "target": target,
                            "crps": float(e["crps"]),
                            "covered": bool(e["covered"]),
                            "pit": float(e["pit"]),
                        }
                    )
    return rows


# -- trust summary -------------------------------------------------------------


def _read_json(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ValueError(f"corrupt JSON in {path}: {exc}") from exc
    return doc if isinstance(doc, dict) else None


def _skill_score_for_table(trust: dict[str, Any]) -> float | None:
    """One number for the dashboard table: skill on the deciding target."""
    t = (trust.get("targets") or {}).get("max_drawdown") or {}
    return t.get("skill_vs_best_reference")


_SHOCK_VERDICT_TO_REC = {
    "DESCRIBES_EVENTS": "CAUTION",
    "NO_EVIDENCE": "DO_NOT_USE",
    "WORSE_THAN_NO_SHOCK": "DO_NOT_USE",
    "INSUFFICIENT_EVENTS": "DO_NOT_USE",
}


def recompute_trust_summary(
    records: list[dict[str, Any]],
    week: str,
    *,
    backtest_path: Path | None = None,
    shock_path: Path | None = None,
) -> dict[str, Any]:
    """Recompute trust from the full ledger and the committed backtests.

    Baseline: the live ledger decides once it holds MIN_DATES origin
    dates; until then the holdout backtest decides and the live block is
    reported next to it. Shock classes: the conditional event backtest;
    a template that describes its events is CAUTION at most, because it
    is a stress shape, not a forecast that the event will occur.
    """
    backtest_path = backtest_path or BACKTEST_PATH
    shock_path = shock_path or SHOCK_BACKTEST_PATH
    rows = forecast_rows(records)
    live: SkillTrust
    if rows:
        live = skill_trust_from_summary(
            summarize(rows, references=REFERENCES, horizon=HORIZON_DAYS, stride=STRIDE_DAYS),
            scenario_class=BASELINE_CLASS, model=PRODUCT_MODEL,
            evidence="live weekly ledger (overlapping windows, Newey-West lag 3)",
        )
    else:
        live = SkillTrust(
            scenario_class=BASELINE_CLASS, model=PRODUCT_MODEL,
            reason="no live forecast records yet", evidence="live weekly ledger",
        )
    live_dates = len({r["origin"] for r in rows})
    backtest_doc = _read_json(backtest_path)
    backtest_trust = (backtest_doc or {}).get("trust")
    if live_dates >= MIN_DATES or not backtest_trust:
        decided, basis = live.model_dump(), "live"
    else:
        decided, basis = dict(backtest_trust), "holdout_backtest"

    classes: dict[str, Any] = {}
    classes[BASELINE_CLASS] = {
        "scenario_class": BASELINE_CLASS,
        "recommendation": decided["recommendation"],
        "score": _skill_score_for_table(decided),
        "score_meaning": "CRPS skill on max drawdown vs the best naive reference (0 = tie)",
        "n_alignments": live_dates,
        "basis": basis,
        "describe": (
            f"{decided['reason']}. Basis: {decided.get('evidence') or basis}. "
            f"Live ledger: {live_dates} of {MIN_DATES} origin dates needed to decide alone."
        ),
        "notes": decided["reason"],
    }
    shock_doc = _read_json(shock_path) or {}
    for sclass in SCENARIO_CLASSES:
        if sclass == BASELINE_CLASS:
            continue
        block = (shock_doc.get("classes") or {}).get(sclass)
        if not block:
            classes[sclass] = {
                "scenario_class": sclass,
                "recommendation": "DO_NOT_USE",
                "score": None,
                "n_alignments": 0,
                "basis": "conditional_event_backtest",
                "describe": "no conditional event backtest on file; do not trust this template",
                "notes": "run `eve-miro market-backtest shocks`",
            }
            continue
        dd = (block.get("targets") or {}).get("max_drawdown") or {}
        skill = dd.get("skill_vs_baseline")
        classes[sclass] = {
            "scenario_class": sclass,
            "recommendation": _SHOCK_VERDICT_TO_REC.get(block.get("verdict"), "DO_NOT_USE"),
            "score": skill,
            "score_meaning": "CRPS skill on max drawdown vs the no-shock simulator, event windows only",
            "n_alignments": int(block.get("n_events") or 0),
            "basis": "conditional_event_backtest",
            "verdict": block.get("verdict"),
            "describe": (
                f"stress template, verified only on windows where such an event happened: "
                f"{block.get('verdict')} over {block.get('n_events', 0)} events"
                + (f" (drawdown skill vs no-shock simulator {skill:+.2f})" if isinstance(skill, (int, float)) else "")
                + ". Says nothing about how likely the event is."
            ),
            "notes": block.get("verdict_basis", ""),
        }
    n_legacy = sum(1 for r in records if not is_forecast_record(r))
    return {
        "schema": SCHEMA,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "week": week,
        "n_records": len(records),
        "n_forecast_records": len(records) - n_legacy,
        "classes": classes,
        "baseline": {
            "decided_by": basis,
            "live": live.model_dump(),
            "live_origin_dates": live_dates,
            "holdout_backtest": backtest_trust,
            "holdout_backtest_period": (backtest_doc or {}).get("period"),
        },
        "legacy": {"n_schema1_records": n_legacy, "note": LEGACY_NOTE},
        "disclaimer": TRUST_DISCLAIMER,
    }


def write_trust_summary(summary: dict[str, Any], path: Path = TRUST_SUMMARY_PATH) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(summary, indent=2), encoding="utf-8")
    return path


# -- accumulation ------------------------------------------------------------


FetchBars = Callable[[], Awaitable[list[dict[str, Any]]]]
RunScenario = Callable[..., Awaitable[dict[str, Any]]]


def render_forecast_summary(forecast: dict[str, Any]) -> str:
    """Render the scored baseline forecast as text for the Jev judge."""
    lines = [
        f"Baseline simulator forecast from {forecast['origin']} over "
        f"{forecast['horizon']} trading days, {forecast['members']} ensemble members."
    ]
    for ticker, block in forecast["tickers"].items():
        m = block["models"].get(PRODUCT_MODEL) or {}
        for target in ("realized_vol", "max_drawdown"):
            e = m.get(target)
            if not e:
                continue
            lines.append(
                f"{ticker} {target}: simulated 80% interval "
                f"[{e['ens_lo']:.4f}, {e['ens_hi']:.4f}], observed {e['observed']:.4f} "
                f"({'inside' if e['covered'] else 'outside'})"
            )
    return "\n".join(lines)


async def accumulate_week(
    *,
    week: str,
    fetch_bars: FetchBars,
    fetch_vix_fn: Callable[[], Awaitable[float | None]] = fetch_vix,
    fetch_macro_fn: Callable[[], Awaitable[dict[str, Any] | None]] = fetch_macro,
    fetch_news_fn: Callable[[], Awaitable[dict[str, Any] | None]] = fetch_news_counts,
    run_scenario: RunScenario | None = None,
    ledger_path: Path = LEDGER_PATH,
    trust_summary_path: Path = TRUST_SUMMARY_PATH,
    latest_run_path: Path | None = None,
    calibration: dict[str, Any] | None = None,
    grounding: GroundingRule | None = None,
    backtest_path: Path | None = None,
    shock_path: Path | None = None,
    members: int = ACCUM_MEMBERS,
    jev: bool | None = None,
    score_relevance_fn: Callable[[dict[str, Any]], dict[str, float | None] | None] | None = None,
    judge_fn: Callable[[str, str], float | None] | None = None,
) -> dict[str, Any]:
    """Run one accumulation week. Returns a result dict; raises fail-closed.

    fetch_bars raising is fatal (no bars, no ledger entry). The optional
    context fetchers soft-fail to None by contract. ``run_scenario`` runs
    the baseline scenario through the full engine for the dashboard; pass
    a stub in tests.
    """
    if week_recorded(read_ledger(ledger_path), week):
        return {"week": week, "status": "skipped", "reason": "week already recorded"}

    calibration = calibration or load_calibration()
    grounding = grounding or load_grounding()
    params: CalibrationParams = calibration["params"]

    bars = await fetch_bars()
    vix = await fetch_vix_fn()
    macro = await fetch_macro_fn()
    news = await fetch_news_fn()

    use_jev = jev_enabled() if jev is None else jev
    relevance_fn = score_relevance_fn or score_scenario_relevance
    judge = judge_fn or judge_alignment
    market_state = build_market_state(bars, vix)
    realized_text = render_market_state(market_state)
    relevance: dict[str, float | None] | None = None
    if use_jev:
        print("note: Jev scoring enabled (JEV_ENABLED=1); weak signal only")
        try:
            relevance = relevance_fn(market_state)
        except Exception as exc:
            print(f"note: Jev relevance scoring skipped ({exc})")
            relevance = None
    else:
        print("note: Jev scoring disabled; set JEV_ENABLED=1 to enable")

    seed = week_seed(week)
    closes = closes_from_bars(bars)
    forecast = await asyncio.to_thread(
        score_week, closes, params=params, vol_response=calibration["vol_response"],
        grounding=grounding, seed=seed, members=members,
    )

    judge_score: float | None = None
    if use_jev:
        try:
            judge_score = judge(render_forecast_summary(forecast), realized_text)
        except Exception as exc:
            print(f"note: Jev judge skipped ({exc})")

    run_at = datetime.now(timezone.utc).isoformat()
    record = {
        "schema": SCHEMA,
        "week": week,
        "run_at": run_at,
        "scenario": BASELINE_SCENARIO,
        "scenario_class": BASELINE_CLASS,
        "model": PRODUCT_MODEL,
        "seed": seed,
        "tickers": sorted(closes),
        "calibration": calibration.get("source"),
        "grounding": grounding.to_dict(),
        "vix": vix,
        "macro": macro,
        "news": news,
        # Jev fields are weak-signal annotations: never read by trust.
        "jev_relevance": relevance or None,
        "jev_judge_score": judge_score,
        "forecast": forecast,
        "data_source": "live",
    }
    append_ledger([record], ledger_path)
    all_records = read_ledger(ledger_path)
    trust_summary = recompute_trust_summary(
        all_records, week, backtest_path=backtest_path, shock_path=shock_path
    )
    write_trust_summary(trust_summary, trust_summary_path)

    # Dashboard run: the baseline scenario through the full engine on the
    # first ticker, grounded the same way. Diagnostic picture only; trust
    # comes from the scored ensemble above.
    run = run_scenario or _run_scenario
    agent_kwargs, agent_mix = agent_config_from_params(params)
    first = sorted(closes)[0]
    hist = np.diff(np.log(np.array([c for _, c in closes[first]], dtype=float)))[:-HORIZON_DAYS]
    fundamental = params.fundamental_spec(
        scale_for_sigma(calibration["vol_response"], grounding.sigma_daily(hist))
    ).to_dict()
    latest = await run(
        BASELINE_SCENARIO,
        ACCUM_HOURS,
        REPO_ROOT / "datasets" / "fixtures",
        bars=bars,
        agent_kwargs=agent_kwargs,
        agent_mix=agent_mix,
        experiment_id=EXPERIMENT_ID,
        random_seed=seed,
        population=AGENTS_TOTAL,
        fundamental=fundamental,
    )
    latest["trust"] = trust_summary["classes"]
    latest["skill"] = trust_summary["baseline"]
    latest["forecast"] = forecast
    latest["accumulation_week"] = week
    latest["jev_relevance"] = relevance or {}
    if use_jev:
        latest["jev_note"] = JEV_NOTE
    latest["disclaimer"] = (
        "SIMULATED. One baseline path next to the realized window, for the "
        "eye only. Trust comes from scored ensembles against naive "
        "references, not from this picture. Not a forecast of market prices."
    )
    out_path = latest_run_path or summary_path()
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(latest, indent=2), encoding="utf-8")

    return {
        "week": week,
        "status": "ran",
        "scenarios": [BASELINE_SCENARIO],
        "n_records": len(all_records),
        "origin": forecast["origin"],
        "window_end": forecast["window_end"],
        "jev_relevance": relevance or {},
        "trust": {
            sclass: {
                "recommendation": t["recommendation"],
                "score": t.get("score"),
                "n_alignments": t.get("n_alignments", 0),
                "basis": t.get("basis"),
                "describe": t.get("describe", ""),
            }
            for sclass, t in trust_summary["classes"].items()
        },
    }

def cmd_market_accumulate(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="eve-miro market-accumulate")
    parser.add_argument(
        "--week",
        default=None,
        help="ISO week override like 2026-W40 (default: current week). "
        "To re-run a week manually, pass an unrecorded label such as 2026-W40b.",
    )
    args = parser.parse_args(argv if argv is not None else [])

    week = args.week or iso_week(datetime.now(timezone.utc))

    async def _main() -> dict[str, Any]:
        return await accumulate_week(
            week=week, fetch_bars=lambda: fetch_live_bars(TICKERS)
        )

    try:
        result = asyncio.run(_main())
    except (ProviderError, EngineNotConfigured, FileNotFoundError, ValueError) as exc:
        return fail(str(exc))

    if result["status"] == "skipped":
        print(f"market-accumulate  week={week}: {result['reason']}; nothing to do")
        return 0

    print(
        f"market-accumulate  week={week}  forecast origin {result['origin']}  "
        f"window end {result['window_end']}"
    )
    print(f"ledger records total: {result['n_records']}")
    if result.get("jev_relevance"):
        print("Jev relevance (weak signal, not trust):")
        for sclass in sorted(result["jev_relevance"]):
            score = result["jev_relevance"][sclass]
            print(f"  {sclass}: {score:.2f}" if isinstance(score, float) else f"  {sclass}: n/a")
        print(JEV_NOTE)
    print("per-class trust:")
    for sclass in sorted(result["trust"]):
        t = result["trust"][sclass]
        score = t["score"]
        score_txt = f"skill={score:+.3f}" if isinstance(score, (int, float)) else "skill=n/a"
        print(f"  [{t['recommendation']}] {sclass}  {score_txt}  ({t['basis']})")
        print(f"      {t['describe']}")
    print(f"ledger: {LEDGER_PATH}")
    print(f"trust summary: {TRUST_SUMMARY_PATH}")
    print(TRUST_DISCLAIMER)
    return 0

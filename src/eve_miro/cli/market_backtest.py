"""eve-miro market-backtest: score the market simulator against references.

Three modes:

- ``select-grounding``: pick the grounding weight on pre-holdout windows
  only (the grid and rule are frozen in
  ``experiments/market/grounding_prereg.json``) and write
  ``storage/market/grounding_result.json``.
- ``run``: walk-forward backtest of every forecaster over a period
  (``--split dev`` or ``--split holdout``). Writes the scored summary,
  the skill-based trust decision and a Markdown report. The holdout run
  refuses to start until the grounding rule is frozen.
- ``shocks``: conditional verification of the shock templates on
  historical windows where a matching event happened.

Data is live daily closes (fail closed, cached under ``data/market_cache``
so reruns are reproducible and polite to the provider). Nothing here is
a price forecast: the output says how well calibrated the simulator's
distributions were, and whether they beat a naive guess.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import numpy as np

from eve_miro.core.evaluation.market_backtest import (
    REFERENCES,
    Climatology,
    GaussianWalk,
    GroundingRule,
    SimForecaster,
    measure_vol_response,
    run_backtest,
    summarize,
)
from eve_miro.core.evaluation.market_events import (
    EVENT_CLASSES,
    detect_events,
    run_shock_backtest,
)
from eve_miro.core.reality.skill_trust import skill_trust_from_summary
from eve_miro.paths import REPO_ROOT

MARKET_DIR = REPO_ROOT / "storage" / "market"
CACHE_DIR = REPO_ROOT / "data" / "market_cache"
GROUNDING_PREREG = REPO_ROOT / "experiments" / "market" / "grounding_prereg_v2.json"
GROUNDING_RESULT = MARKET_DIR / "grounding_result.json"
CALIBRATION_V1 = MARKET_DIR / "calibration_result.json"
CALIBRATION_V2 = MARKET_DIR / "calibration_result_v2.json"
VOL_RESPONSE = MARKET_DIR / "vol_response.json"

DEV_START, DEV_END = "2019-01-01", "2023-12-31"
HOLDOUT_START = "2024-01-01"
DEFAULT_TICKERS = ("SPY", "AAPL", "QQQ", "IWM")
EVENT_UNIVERSE = (
    "SPY", "QQQ", "IWM", "AAPL", "MSFT", "NVDA", "AMZN", "GOOGL", "META", "TSLA",
    "INTC", "PANW", "AVGO", "ORCL", "NFLX", "AMD", "CRM", "JPM", "XOM", "UNH",
    "BA", "DIS", "NKE", "PFE", "WMT",
)
PRODUCT_MODEL = "sim_v2_grounded"

DISCLAIMER = (
    "Backtest of simulated return distributions against realized windows. "
    "It measures calibration and skill relative to naive references; it is "
    "not a forecast of market prices and not investment advice."
)


def fail(msg: str) -> int:
    print(f"error: {msg}", file=sys.stderr)
    return 1


# -- data ----------------------------------------------------------------------


def load_closes(
    tickers: tuple[str, ...] | list[str],
    *,
    period: str = "10y",
    cache_dir: Path = CACHE_DIR,
    max_age_hours: float = 20.0,
) -> dict[str, list[tuple[str, float]]]:
    """Daily (date, close) rows per ticker. Live fetch, cached, fail closed.

    Drops a trailing bar dated today (UTC): it may be an incomplete session.
    """
    from eve_miro.providers.markets_bars import download_history

    cache_dir.mkdir(parents=True, exist_ok=True)
    today = datetime.now(timezone.utc).date().isoformat()
    out: dict[str, list[tuple[str, float]]] = {}
    for ticker in tickers:
        path = cache_dir / f"{ticker.replace('^', '_')}_{period}.json"
        rows: list[list[Any]] | None = None
        if path.is_file() and (time.time() - path.stat().st_mtime) < max_age_hours * 3600:
            rows = json.loads(path.read_text(encoding="utf-8"))
        if rows is None:
            try:
                payload = download_history(ticker, period=period, interval="1d")
            except Exception as exc:
                raise RuntimeError(f"bars fetch failed for {ticker}: {exc}") from exc
            rows = [
                [str(b["date"])[:10], float(b["close"])]
                for b in (payload.get("bars") or [])
                if isinstance(b.get("close"), (int, float)) and b.get("date") and b["close"] > 0
            ]
            if len(rows) < 600:
                raise RuntimeError(f"{ticker}: only {len(rows)} daily bars, need 600+")
            path.write_text(json.dumps(rows), encoding="utf-8")
        out[ticker] = [(d, c) for d, c in rows if d < today]
    return out


def load_vol_response(path: Path = VOL_RESPONSE) -> tuple[tuple[float, float], ...]:
    if not path.is_file():
        raise FileNotFoundError(
            f"volatility response curve missing ({path}); run "
            "`eve-miro market-backtest vol-response` after calibrating"
        )
    doc = json.loads(path.read_text(encoding="utf-8"))
    return tuple((float(a), float(b)) for a, b in doc["response"])


def _load_calibration(
    path: Path, *, with_response: bool = True
) -> tuple[dict[str, float], tuple[tuple[float, float], ...] | None]:
    if not path.is_file():
        raise FileNotFoundError(f"calibration result missing: {path}")
    doc = json.loads(path.read_text(encoding="utf-8"))
    return dict(doc["best"]["params"]), (load_vol_response() if with_response else None)


def load_grounding(path: Path = GROUNDING_RESULT) -> GroundingRule:
    if not path.is_file():
        raise FileNotFoundError(
            f"grounding rule not frozen yet ({path} missing); run "
            "`eve-miro market-backtest select-grounding` first"
        )
    doc = json.loads(path.read_text(encoding="utf-8"))
    sel = doc["selected"]
    return GroundingRule.from_dict(sel)


def build_forecasters(grounding: GroundingRule, *, include_v1: bool = True) -> list[Any]:
    p2, resp2 = _load_calibration(CALIBRATION_V2)
    fcs: list[Any] = [
        Climatology(),
        GaussianWalk(),
        GaussianWalk(name="gbm_grounded", grounding=grounding),
    ]
    if include_v1 and CALIBRATION_V1.is_file():
        p1, _ = _load_calibration(CALIBRATION_V1, with_response=False)
        fcs.append(SimForecaster(name="sim_v1", params=p1))
    fcs.append(SimForecaster(name="sim_v2", params=p2))
    fcs.append(
        SimForecaster(
            name=PRODUCT_MODEL, params=p2, grounding=grounding, vol_response=resp2
        )
    )
    return fcs


# -- vol-response ---------------------------------------------------------------


def cmd_vol_response(args: argparse.Namespace) -> int:
    try:
        p2, _ = _load_calibration(CALIBRATION_V2, with_response=False)
    except FileNotFoundError as exc:
        return fail(str(exc))
    response = measure_vol_response(p2, seeds=args.seeds, days=args.days)
    doc = {
        "calibration": CALIBRATION_V2.name,
        "response": [[a, b] for a, b in response],
        "columns": ["fundamental vol_scale", "simulated daily log-return std"],
        "seeds": args.seeds,
        "days": args.days,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "note": (
            "Measured, not assumed: order flow adds noise on top of the fundamental, "
            "so total volatility is not proportional to vol_scale. Grounding inverts this curve."
        ),
    }
    VOL_RESPONSE.write_text(json.dumps(doc, indent=2), encoding="utf-8")
    for a, b in response:
        print(f"vol_scale={a:5.2f}  daily std={b:.5f}  annualized={b * (252 ** 0.5):.3f}")
    print(f"written to {VOL_RESPONSE}")
    return 0


# -- select-grounding ---------------------------------------------------------


def cmd_select_grounding(args: argparse.Namespace) -> int:
    prereg_path = Path(args.prereg) if args.prereg else GROUNDING_PREREG
    if not prereg_path.is_file():
        return fail(f"grounding prereg missing: {prereg_path}")
    prereg = json.loads(prereg_path.read_text(encoding="utf-8"))
    if not prereg.get("frozen"):
        return fail("grounding prereg is not marked frozen; refusing to select")
    try:
        p2, resp2 = _load_calibration(CALIBRATION_V2)
        closes = load_closes(tuple(prereg["tickers"]))
    except (FileNotFoundError, RuntimeError) as exc:
        return fail(str(exc))
    target = prereg["selection_target"]
    # The grid is the cross product of the two lists; a fixed value is a
    # one-element list.
    grid = [
        (float(w), float(v))
        for w in prereg["weight_grid"]
        for v in prereg.get("volvol_scale_grid", [1.0])
    ]
    results: list[dict[str, Any]] = []
    for w, v in grid:
        rule = GroundingRule(
            weight=w, trail=int(prereg["trail"]), long=int(prereg["long"]), volvol_scale=v
        )
        fc = SimForecaster(name=PRODUCT_MODEL, params=p2, grounding=rule, vol_response=resp2)
        rows = run_backtest(
            closes,
            [fc],
            start=prereg["period"]["start"],
            end=prereg["period"]["end"],
            horizon=int(prereg["horizon"]),
            stride=int(prereg["stride"]),
            members=int(prereg["members"]),
            workers=args.workers,
        )
        by_target: dict[str, list[float]] = {}
        cover: dict[str, list[bool]] = {}
        for r in rows:
            by_target.setdefault(r["target"], []).append(r["crps"])
            cover.setdefault(r["target"], []).append(r["covered"])
        entry = {
            "weight": w,
            "volvol_scale": v,
            "n_windows": len(by_target[target]),
            "mean_crps": {k: float(np.mean(x)) for k, x in by_target.items()},
            "coverage80": {k: float(np.mean(x)) for k, x in cover.items()},
        }
        results.append(entry)
        print(f"weight={w:.2f} volvol_scale={v:.2f}  {target} mean CRPS={entry['mean_crps'][target]:.5f}  "
              f"coverage80={entry['coverage80'][target]:.2f}  n={entry['n_windows']}", flush=True)
    best = min(results, key=lambda e: e["mean_crps"][target])
    out = {
        "prereg": str(prereg_path.relative_to(REPO_ROOT)) if prereg_path.is_relative_to(REPO_ROOT) else str(prereg_path),
        "selected": {
            "weight": best["weight"], "trail": int(prereg["trail"]), "long": int(prereg["long"]),
            "volvol_scale": best["volvol_scale"],
        },
        "selection_target": target,
        "period": prereg["period"],
        "grid": results,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "note": "Selected on pre-holdout windows only. Frozen: the holdout backtest reads this file.",
    }
    GROUNDING_RESULT.write_text(json.dumps(out, indent=2), encoding="utf-8")
    print(f"selected weight {best['weight']:.2f}, volvol_scale {best['volvol_scale']:.2f}; "
          f"written to {GROUNDING_RESULT}")
    return 0


# -- run ----------------------------------------------------------------------


def _fmt(x: float | None, spec: str = ".4f") -> str:
    return "n/a" if x is None else format(x, spec)


def render_report(doc: dict[str, Any]) -> str:
    """Markdown report for one backtest result document."""
    lines = [
        f"# Market backtest: {doc['split']} ({doc['period']['start']} to {doc['period']['end']})",
        "",
        f"Generated {doc['generated_at'][:10]}. {doc['n_dates']} origin dates, "
        f"tickers {', '.join(doc['tickers'])}, {doc['horizon']}-day windows, "
        f"{doc['members']} ensemble members per forecast.",
        "",
        DISCLAIMER,
        "",
        "CRPS: lower is better. Skill: 1 - CRPS / reference CRPS, positive beats the "
        "reference. Coverage: share of outcomes inside the 80% interval (target 0.80). "
        "p: one-sided Diebold-Mariano p-value that the model beats the reference, "
        "clustered by origin date.",
        "",
    ]
    for target, block in doc["summary"].items():
        best_ref = block["best_reference"]
        lines += [f"## {target}", "", f"Best reference: `{best_ref}`.", ""]
        lines.append("| model | mean CRPS | coverage80 | skill vs best ref | p (better) |")
        lines.append("|---|---|---|---|---|")
        for model, e in sorted(block["models"].items(), key=lambda kv: kv[1]["mean_crps"]):
            vs = (e.get("vs") or {}).get(best_ref) or {}
            lines.append(
                f"| {model} | {e['mean_crps']:.5f} | {e['coverage80']:.2f} | "
                f"{_fmt(vs.get('skill'), '+.3f')} | {_fmt(vs.get('p_better'), '.3f')} |"
            )
        lines.append("")
    trust = doc.get("trust")
    if trust:
        lines += [
            "## Trust decision",
            "",
            f"**{trust['recommendation']}** for `{trust['model']}` "
            f"(class `{trust['scenario_class']}`): {trust['reason']}.",
            "",
        ]
        for t in trust["targets"].values():
            lines.append(f"- {t['target']}: {t['recommendation']}. {t['reason']}.")
        lines.append("")
    return "\n".join(lines)


def cmd_run(args: argparse.Namespace) -> int:
    split = args.split
    try:
        grounding = load_grounding()
        forecasters = build_forecasters(grounding, include_v1=not args.no_v1)
        closes = load_closes(tuple(args.tickers))
    except (FileNotFoundError, RuntimeError) as exc:
        return fail(str(exc))
    last_date = min(rows[-1][0] for rows in closes.values())
    start, end = (DEV_START, DEV_END) if split == "dev" else (HOLDOUT_START, last_date)
    t0 = time.time()
    rows = run_backtest(
        closes, forecasters, start=start, end=end,
        horizon=args.horizon, stride=args.stride, members=args.members, workers=args.workers,
    )
    summary = summarize(rows, references=REFERENCES, horizon=args.horizon, stride=args.stride)
    trust = skill_trust_from_summary(
        summary, scenario_class="baseline", model=PRODUCT_MODEL,
        evidence=f"walk-forward backtest, {split} split {start}..{end}",
    )
    doc = {
        "split": split,
        "period": {"start": start, "end": end},
        "tickers": sorted(closes),
        "horizon": args.horizon,
        "stride": args.stride,
        "members": args.members,
        "n_dates": len({r["origin"] for r in rows}),
        "grounding": grounding.to_dict(),
        "models": [f.name for f in forecasters],
        "references": list(REFERENCES),
        "summary": summary,
        "trust": trust.model_dump(),
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "runtime_seconds": round(time.time() - t0, 1),
        "data_source": "live daily closes (yfinance)",
        "disclaimer": DISCLAIMER,
    }
    out = Path(args.out) if args.out else MARKET_DIR / f"backtest_{split}.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(doc, indent=2), encoding="utf-8")
    report = out.with_suffix(".md")
    report.write_text(render_report(doc), encoding="utf-8")
    if args.rows_out:
        Path(args.rows_out).write_text(json.dumps(rows), encoding="utf-8")
    print(render_report(doc))
    print(f"result: {out}\nreport: {report}")
    return 0


# -- shocks -------------------------------------------------------------------


def cmd_shocks(args: argparse.Namespace) -> int:
    try:
        grounding = load_grounding()
        p2, resp2 = _load_calibration(CALIBRATION_V2)
        closes = load_closes(tuple(args.tickers))
    except (FileNotFoundError, RuntimeError) as exc:
        return fail(str(exc))
    events = detect_events(closes, start=DEV_START, horizon=args.horizon)
    t0 = time.time()
    doc = run_shock_backtest(
        closes,
        events,
        params=p2,
        vol_response=resp2,
        grounding=grounding,
        horizon=args.horizon,
        members=args.members,
        max_events_per_class=args.max_events,
        workers=args.workers,
        holdout_start=HOLDOUT_START,
    )
    doc.update(
        {
            "universe": sorted(closes),
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "runtime_seconds": round(time.time() - t0, 1),
            "disclaimer": DISCLAIMER,
        }
    )
    out = Path(args.out) if args.out else MARKET_DIR / "shock_backtest.json"
    out.write_text(json.dumps(doc, indent=2), encoding="utf-8")
    print(f"{'class':20s} {'events':>6s} {'target':16s} {'skill vs baseline sim':>22s} {'coverage80':>10s}  verdict")
    for sclass in EVENT_CLASSES:
        block = doc["classes"].get(sclass)
        if not block:
            continue
        for target, e in block["targets"].items():
            print(
                f"{sclass:20s} {block['n_events']:6d} {target:16s} "
                f"{_fmt(e.get('skill_vs_baseline'), '+.3f'):>22s} "
                f"{_fmt(e.get('coverage80'), '.2f'):>10s}  {block['verdict']}"
            )
    print(f"result: {out}")
    return 0


def cmd_market_backtest(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="eve-miro market-backtest")
    sub = parser.add_subparsers(dest="mode", required=True)

    p_vr = sub.add_parser("vol-response", help="measure simulated volatility vs fundamental scale")
    p_vr.add_argument("--seeds", type=int, default=24)
    p_vr.add_argument("--days", type=int, default=40)

    p_sel = sub.add_parser("select-grounding", help="pick the grounding weight on pre-holdout windows")
    p_sel.add_argument("--workers", type=int, default=1)
    p_sel.add_argument("--prereg", default=None, help="grounding prereg file (default: the current one)")

    p_run = sub.add_parser("run", help="walk-forward backtest against references")
    p_run.add_argument("--split", choices=("dev", "holdout"), default="holdout")
    p_run.add_argument("--tickers", nargs="+", default=list(DEFAULT_TICKERS))
    p_run.add_argument("--horizon", type=int, default=20)
    p_run.add_argument("--stride", type=int, default=20)
    p_run.add_argument("--members", type=int, default=50)
    p_run.add_argument("--workers", type=int, default=1)
    p_run.add_argument("--no-v1", action="store_true", help="skip the version 1 simulator")
    p_run.add_argument("--out", default=None)
    p_run.add_argument("--rows-out", default=None, help="also write per-window rows (large)")

    p_sh = sub.add_parser("shocks", help="conditional verification of shock templates on event windows")
    p_sh.add_argument("--tickers", nargs="+", default=list(EVENT_UNIVERSE))
    p_sh.add_argument("--horizon", type=int, default=20)
    p_sh.add_argument("--members", type=int, default=30)
    p_sh.add_argument("--max-events", type=int, default=40)
    p_sh.add_argument("--workers", type=int, default=1)
    p_sh.add_argument("--out", default=None)

    args = parser.parse_args(argv if argv is not None else [])
    if args.mode == "vol-response":
        return cmd_vol_response(args)
    if args.mode == "select-grounding":
        return cmd_select_grounding(args)
    if args.mode == "run":
        return cmd_run(args)
    return cmd_shocks(args)

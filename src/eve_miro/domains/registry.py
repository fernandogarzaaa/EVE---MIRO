"""Run a domain's holdout verification and build the trust board.

``verify_domain`` returns one self-describing document per domain:
what was forecast, over which period, against which references, the
scored summary, and the trust decision from ``skill_trust``. The board
collects every domain's decision in one place, next to the domains that
are simulated but cannot be verified, so that an unverified simulation
is never mistaken for a trusted one.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

import numpy as np

from eve_miro.core.evaluation.market_backtest import summarize
from eve_miro.core.evaluation.verification import score_cases
from eve_miro.core.reality.skill_trust import skill_trust_from_summary
from eve_miro.paths import REPO_ROOT

VERIFICATION_DIR = REPO_ROOT / "storage" / "verification"
MARKET_DIR = REPO_ROOT / "storage" / "market"

DISCLAIMER = (
    "Verification of simulated ranges against observed outcomes and naive "
    "references. A label describes the past track record of a simulator on a "
    "target; it is not a prediction and not advice."
)

# Simulated in this repository but with no observable outcome wired to a
# reference. They stay off the trusted list until that exists.
UNVERIFIED: tuple[dict[str, str], ...] = (
    {
        "domain": "typhoon_evacuation_swarm",
        "what": "MiroFish/OASIS agents reacting to a typhoon warning on simulated social platforms",
        "why_unverified": (
            "No public outcome series (evacuation counts, congestion) is ingested to score "
            "the swarm against, and no live end-to-end run has been recorded."
        ),
    },
    {
        "domain": "politics",
        "what": "election and public-opinion scenarios",
        "why_unverified": (
            "No free, reliable outcome feed is wired in. Without outcomes and a reference "
            "(for example a polling average) a political simulation cannot be scored."
        ),
    },
    {
        "domain": "funnel",
        "what": "funnelsim: customer-funnel scenarios for a post-job SMS loop and speed-to-lead",
        "why_unverified": (
            "Projection only. Its baseline figures come from a proposal, not from "
            "observed outcomes, so there is nothing yet to score it against. It becomes "
            "verifiable once real funnel results (reviews, opt-outs, bookings) are recorded."
        ),
    },
    {
        "domain": "eve_experience_validation",
        "what": "EVE's judgement of which simulated experiences are worth keeping",
        "why_unverified": "Heuristic selection with no observed ground truth in this loop.",
    },
)


def _per_series(rows: list[dict[str, Any]], *, references, targets, horizon, stride, model) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for series in sorted({r["series"] for r in rows}):
        sub = [r for r in rows if r["series"] == series]
        s = summarize(sub, references=references, horizon=horizon, stride=stride, targets=targets)
        out[series] = {}
        for target, block in s.items():
            e = block["models"].get(model) or {}
            vs = (e.get("vs") or {}).get(block["best_reference"]) or {}
            out[series][target] = {
                "n": e.get("n_dates"),
                "mean_crps": e.get("mean_crps"),
                "coverage80": e.get("coverage80"),
                "best_reference": block["best_reference"],
                "skill": vs.get("skill"),
                "p_better": vs.get("p_better"),
            }
    return out


def _document(
    *,
    domain: str,
    model: str,
    question: str,
    rows: list[dict[str, Any]],
    references: tuple[str, ...],
    targets: tuple[str, ...],
    deciding: tuple[str, ...],
    horizon: int,
    stride: int,
    period: dict[str, str],
    data_source: str,
    limits: list[str],
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    summary = summarize(rows, references=references, horizon=horizon, stride=stride, targets=targets)
    trust = skill_trust_from_summary(
        summary, scenario_class=domain, model=model, deciding_targets=deciding,
        evidence=f"holdout verification {period['start']}..{period['end']}",
    )
    doc = {
        "domain": domain,
        "question": question,
        "model": model,
        "references": list(references),
        "targets": list(targets),
        "deciding_targets": list(deciding),
        "period": period,
        "n_cases": len({(r["series"], r["origin"]) for r in rows}),
        "n_dates": len({r["origin"] for r in rows}),
        "series": sorted({r["series"] for r in rows}),
        "summary": summary,
        "trust": trust.model_dump(),
        "per_series": _per_series(
            rows, references=references, targets=targets, horizon=horizon, stride=stride, model=model
        ),
        "data_source": data_source,
        "limits": limits,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "disclaimer": DISCLAIMER,
    }
    doc.update(extra or {})
    return doc


# -- domains -----------------------------------------------------------------


def verify_seismic(*, members: int = 200, regions: tuple[str, ...] | None = None) -> dict[str, Any]:
    from eve_miro.domains import seismic as sm

    end = datetime.now(timezone.utc).date().isoformat()

    def days(iso: str) -> float:
        return float((np.datetime64(iso) - np.datetime64("1970-01-01")).astype(float))

    rows: list[dict[str, Any]] = []
    fitted: dict[str, Any] = {}
    first_year, last_year = int(sm.HOLDOUT_START[:4]), int(end[:4])
    for region in sm.REGIONS:
        if regions and region.name not in regions:
            continue
        catalog = sm.fetch_catalog(region, start=sm.TRAIN_START, end=end)
        cases = sm.build_cases(region, catalog, start=sm.HOLDOUT_START, end=end)
        fitted[region.name] = {"mc": region.mc, "by_year": {}}
        for year in range(first_year, last_year + 1):
            # Walk-forward: the fit for a year sees only events before 1 January.
            train = catalog[catalog[:, 0] < days(f"{year}-01-01")]
            params = sm.fit_etas(train, region.mc)
            fitted[region.name]["by_year"][str(year)] = {
                "params": params.to_dict(),
                "branching_ratio": params.branching_ratio(),
            }
            fitted[region.name]["latest"] = params.to_dict()
            in_year = [c for c in cases if c.origin[:4] == str(year)]
            if in_year:
                rows.extend(
                    score_cases(
                        in_year, sm.forecasters_for(params, members=members),
                        base_seed=20261221 + year * 1_000_003,
                    )
                )
    return _document(
        domain="seismic", model="etas",
        question="How many earthquakes at or above the completeness magnitude will a region see in the next 7 days, and how large is the biggest?",
        rows=rows, references=sm.REFERENCES, targets=sm.TARGETS, deciding=sm.DECIDING_TARGETS,
        horizon=7, stride=7, period={"start": sm.HOLDOUT_START, "end": end},
        data_source="USGS FDSN event catalogue (OBSERVED)",
        limits=[
            "Rates and sizes for a region and a week. Never the time, place or magnitude of a specific earthquake.",
            "Parameters are refitted each 1 January on earlier events only; no forecast ever sees later data.",
            "A first run with one fit frozen at 2017 tied the reference (pooled count skill -0.03) and produced an unstable fit for one region; yearly refitting with a stability cap was adopted after seeing that. Treat the result as a second look, not a pre-registered one.",
            "Temporal model: no spatial structure inside a region.",
        ],
        extra={"fitted": fitted, "catalog_start": sm.TRAIN_START},
    )


def verify_epidemic(*, members: int = 200) -> dict[str, Any]:
    from eve_miro.domains import epidemic as ep

    series = ep.fetch_wili()
    cases = ep.build_cases(series)
    rows = score_cases(cases, ep.forecasters(members))
    last = max(rows_[-1][0] for rows_ in series.values())
    return _document(
        domain="epidemic", model="sir",
        question="What share of outpatient visits will be for influenza-like illness 1, 2 and 4 weeks from now?",
        rows=rows, references=ep.REFERENCES, targets=ep.TARGETS, deciding=ep.DECIDING_TARGETS,
        horizon=max(ep.HORIZONS), stride=2,
        period={"start": str(ep.HOLDOUT_START), "end": str(last)},
        data_source="CDC ILINet wILI via Delphi Epidata (OBSERVED)",
        limits=[
            "History uses finally revised values; real-time skill is lower for every forecaster.",
            "Simulator settings were chosen on seasons before 2010/11.",
            "A first holdout run lost at every horizon (1-week skill -0.10). A live forecast then showed the cause: the prior let the susceptible pool deplete several times too fast, so every outbreak was forecast to peak at once. The prior was corrected on pre-2010 seasons and the holdout rerun; this is a second look, not a pre-registered result.",
            "Influenza-like illness in the United States only.",
        ],
    )


def verify_weather(*, members: int = 200, locations: tuple[str, ...] | None = None) -> dict[str, Any]:
    from eve_miro.domains import weather as wx

    end = wx.default_end()
    rows: list[dict[str, Any]] = []
    for loc in wx.LOCATIONS:
        if locations and loc.name not in locations:
            continue
        observed = wx.fetch_observed(loc, end=end)
        issued = wx.fetch_issued(loc, end=end)
        cases = wx.build_cases(loc, observed, issued)
        rows.extend(score_cases(cases, wx.forecasters(members)))
    return _document(
        domain="weather", model="nwp_dressed",
        question="What will the peak wind and total rainfall be tomorrow and in three days?",
        rows=rows, references=wx.REFERENCES, targets=wx.TARGETS, deciding=wx.DECIDING_TARGETS,
        horizon=max(wx.LEADS), stride=3, period={"start": wx.VERIFY_START, "end": end},
        data_source="Open-Meteo previous-runs archive (FORECAST) and ERA5 archive (OBSERVED)",
        limits=[
            "The atmosphere is not simulated here: the range is the issued forecast plus its own recent errors.",
            "Truth is a reanalysis grid cell, not a weather station.",
            "Nothing is fitted; the dressing window (60 days) was fixed in advance.",
        ],
    )


DOMAINS: dict[str, Callable[..., dict[str, Any]]] = {
    "seismic": verify_seismic,
    "epidemic": verify_epidemic,
    "weather": verify_weather,
}


# -- board -------------------------------------------------------------------


def _read(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    return json.loads(path.read_text(encoding="utf-8"))


def _entry_from_trust(domain: str, doc: dict[str, Any], trust: dict[str, Any]) -> dict[str, Any]:
    targets = {}
    for name, t in (trust.get("targets") or {}).items():
        targets[name] = {
            "recommendation": t.get("recommendation"),
            "skill_vs_best_reference": t.get("skill_vs_best_reference"),
            "best_reference": t.get("best_reference"),
            "coverage80": t.get("coverage80"),
            "n_dates": t.get("n_dates"),
            "reason": t.get("reason"),
        }
    return {
        "domain": domain,
        "question": doc.get("question"),
        "model": trust.get("model"),
        "recommendation": trust.get("recommendation"),
        "reason": trust.get("reason"),
        "period": doc.get("period"),
        "n_dates": doc.get("n_dates"),
        "targets": targets,
        "limits": doc.get("limits", []),
        "generated_at": doc.get("generated_at"),
    }


def build_board(
    verification_dir: Path | None = None, market_dir: Path | None = None
) -> dict[str, Any]:
    """Collect every domain's trust decision into one document."""
    verification_dir = verification_dir or VERIFICATION_DIR
    market_dir = market_dir or MARKET_DIR
    verified: list[dict[str, Any]] = []
    market = _read(market_dir / "backtest_holdout.json")
    if market and market.get("trust"):
        market = dict(market)
        market.setdefault(
            "question",
            "Over the next 20 trading days, how volatile will a stock index or large stock be and how deep is its worst drawdown?",
        )
        market.setdefault(
            "limits",
            [
                "Volatility and drawdown ranges only. No price direction: terminal return is reported and never decides.",
                "Calibrated on SPY 2019-2023; the holdout starts 2024-01-01.",
            ],
        )
        verified.append(_entry_from_trust("market", market, market["trust"]))
    for domain in DOMAINS:
        doc = _read(verification_dir / f"{domain}.json")
        if doc and doc.get("trust"):
            verified.append(_entry_from_trust(domain, doc, doc["trust"]))
    shocks = _read(market_dir / "shock_backtest.json") or {}
    stress = [
        {
            "scenario_class": sclass,
            "scenario": block.get("scenario"),
            "verdict": block.get("verdict"),
            "n_events": block.get("n_events"),
            "drawdown_skill_vs_no_shock": ((block.get("targets") or {}).get("max_drawdown") or {}).get(
                "skill_vs_baseline"
            ),
        }
        for sclass, block in (shocks.get("classes") or {}).items()
    ]
    return {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "verified": verified,
        "market_stress_templates": stress,
        "market_stress_note": shocks.get("note"),
        "unverified": list(UNVERIFIED),
        "rule": (
            "USE: significantly better than the best naive reference and calibrated. "
            "CAUTION: not distinguishable from it. DO_NOT_USE: significantly worse, "
            "miscalibrated, or too little evidence. See src/eve_miro/core/reality/skill_trust.py."
        ),
        "disclaimer": DISCLAIMER,
    }


def render_board(board: dict[str, Any]) -> str:
    def f(x: Any, spec: str) -> str:
        return "n/a" if x is None else format(x, spec)

    lines = [
        "# Trust board",
        "",
        f"Generated {board['generated_at'][:10]}. {board['disclaimer']}",
        "",
        board["rule"],
        "",
        "## Verified domains",
        "",
        "| domain | simulator | target | label | skill vs best reference | reference | 80% coverage | dates |",
        "|---|---|---|---|---|---|---|---|",
    ]
    for e in board["verified"]:
        for name, t in e["targets"].items():
            lines.append(
                f"| {e['domain']} | {e['model']} | {name} | {t['recommendation']} | "
                f"{f(t['skill_vs_best_reference'], '+.3f')} | {t['best_reference']} | "
                f"{f(t['coverage80'], '.2f')} | {t['n_dates']} |"
            )
    lines += ["", "Domain labels (worst deciding target):", ""]
    for e in board["verified"]:
        lines.append(f"- **{e['domain']}**: {e['recommendation']}. {e['reason']}.")
    if board["market_stress_templates"]:
        lines += [
            "",
            "## Market stress templates (conditional on the event happening)",
            "",
            "| class | events | verdict | drawdown skill vs no-shock simulator |",
            "|---|---|---|---|",
        ]
        for s in board["market_stress_templates"]:
            lines.append(
                f"| {s['scenario_class']} | {s['n_events']} | {s['verdict']} | "
                f"{f(s['drawdown_skill_vs_no_shock'], '+.3f')} |"
            )
    lines += ["", "## Simulated but not verified", ""]
    for u in board["unverified"]:
        lines.append(f"- **{u['domain']}** ({u['what']}): {u['why_unverified']}")
    lines.append("")
    return "\n".join(lines)


def write_board(verification_dir: Path | None = None, market_dir: Path | None = None) -> dict[str, Any]:
    verification_dir = verification_dir or VERIFICATION_DIR
    board = build_board(verification_dir, market_dir)
    verification_dir.mkdir(parents=True, exist_ok=True)
    (verification_dir / "board.json").write_text(json.dumps(board, indent=2), encoding="utf-8")
    (verification_dir / "board.md").write_text(render_board(board), encoding="utf-8")
    return board

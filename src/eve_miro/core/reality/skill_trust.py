"""Skill-based trust: a recommendation earned against a reference.

Version 1 trust asked whether a simulated drawdown landed within 2% of
one observed drawdown. That rule has no reference point: a shock
scenario compared with a calm month always fails, and a forecaster that
merely matched a naive guess would look the same as one that beat it.

Here a scenario class earns its label from a set of scored forecast
windows, per target statistic, with three questions:

1. Is there enough evidence? Fewer than ``MIN_DATES`` independent
   origin dates is DO_NOT_USE, labelled as insufficient evidence.
2. Is the forecast calibrated? The 80% interval should contain the
   outcome about 80% of the time.
3. Does it beat the best naive reference? Skill = 1 - CRPS / reference
   CRPS, with a Diebold-Mariano test on per-date score differences.

    USE         skill > 0, significantly better (p < 0.05), and
                coverage within [0.70, 0.90]
    DO_NOT_USE  significantly worse than the best reference (p < 0.05),
                or coverage outside [0.60, 0.95], or too little evidence
    CAUTION     everything else: not distinguishable from the reference

The thresholds below were fixed on 2026-12-21, before the version 2
simulator was evaluated on the holdout period. Do not tune them against
results; a change needs a dated note in docs/market-skill.md.
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel

Recommendation = Literal["USE", "CAUTION", "DO_NOT_USE"]

MIN_DATES = 20
ALPHA = 0.05
COVERAGE_USE = (0.70, 0.90)
COVERAGE_CAUTION = (0.60, 0.95)
# Targets that decide a class label. Terminal return is reported but
# never decides: no reference-beating return forecast is claimed.
DECIDING_TARGETS: tuple[str, ...] = ("realized_vol", "max_drawdown")

_ORDER = {"DO_NOT_USE": 0, "CAUTION": 1, "USE": 2}


class TargetTrust(BaseModel):
    target: str
    recommendation: Recommendation = "DO_NOT_USE"
    reason: str = ""
    n_dates: int = 0
    mean_crps: float | None = None
    coverage80: float | None = None
    best_reference: str | None = None
    skill_vs_best_reference: float | None = None
    p_better: float | None = None
    p_worse: float | None = None


class SkillTrust(BaseModel):
    """Trust for one scenario class from scored forecast windows."""

    scenario_class: str
    model: str
    recommendation: Recommendation = "DO_NOT_USE"
    reason: str = ""
    targets: dict[str, TargetTrust] = {}
    evidence: str = ""

    def describe(self) -> str:
        parts = [f"{self.scenario_class} ({self.model}): {self.recommendation}. {self.reason}"]
        for t in self.targets.values():
            if t.skill_vs_best_reference is None:
                continue
            parts.append(
                f"{t.target}: skill {t.skill_vs_best_reference:+.2f} vs {t.best_reference}, "
                f"80% interval covered {t.coverage80:.0%} of {t.n_dates} dates."
            )
        return " ".join(parts)


def decide_target(
    *,
    target: str,
    n_dates: int,
    mean_crps: float | None,
    coverage80: float | None,
    best_reference: str | None,
    skill: float | None,
    p_better: float | None,
) -> TargetTrust:
    base = {
        "target": target,
        "n_dates": n_dates,
        "mean_crps": mean_crps,
        "coverage80": coverage80,
        "best_reference": best_reference,
        "skill_vs_best_reference": skill,
        "p_better": p_better,
        "p_worse": (1.0 - p_better) if p_better is not None else None,
    }
    if n_dates < MIN_DATES:
        return TargetTrust(
            **base,
            recommendation="DO_NOT_USE",
            reason=f"insufficient evidence: {n_dates} origin dates, need {MIN_DATES}",
        )
    if skill is None or coverage80 is None or p_better is None:
        return TargetTrust(
            **base, recommendation="DO_NOT_USE", reason="no reference comparison available"
        )
    p_worse = 1.0 - p_better
    lo_c, hi_c = COVERAGE_CAUTION
    lo_u, hi_u = COVERAGE_USE
    if not (lo_c <= coverage80 <= hi_c):
        return TargetTrust(
            **base,
            recommendation="DO_NOT_USE",
            reason=f"miscalibrated: 80% interval covered {coverage80:.0%} of outcomes",
        )
    if skill < 0 and p_worse < ALPHA:
        return TargetTrust(
            **base,
            recommendation="DO_NOT_USE",
            reason=f"significantly worse than {best_reference} (skill {skill:+.2f}, p={p_worse:.3f})",
        )
    if skill > 0 and p_better < ALPHA and lo_u <= coverage80 <= hi_u:
        return TargetTrust(
            **base,
            recommendation="USE",
            reason=f"significantly better than {best_reference} (skill {skill:+.2f}, p={p_better:.3f})",
        )
    return TargetTrust(
        **base,
        recommendation="CAUTION",
        reason=f"not distinguishable from {best_reference} (skill {skill:+.2f})",
    )


def skill_trust_from_summary(
    summary: dict[str, Any],
    *,
    scenario_class: str,
    model: str,
    evidence: str = "",
    deciding_targets: tuple[str, ...] | None = None,
) -> SkillTrust:
    """Build a SkillTrust from ``market_backtest.summarize`` output.

    ``deciding_targets`` names the targets whose worst label becomes the
    class label; it defaults to the market pair.
    """
    targets: dict[str, TargetTrust] = {}
    for target, block in summary.items():
        entry = (block.get("models") or {}).get(model)
        best_ref = block.get("best_reference")
        if entry is None:
            continue
        vs = (entry.get("vs") or {}).get(best_ref) if best_ref else None
        targets[target] = decide_target(
            target=target,
            n_dates=int(entry.get("n_dates", 0)),
            mean_crps=entry.get("mean_crps"),
            coverage80=entry.get("coverage80"),
            best_reference=best_ref,
            skill=(vs or {}).get("skill"),
            p_better=(vs or {}).get("p_better"),
        )
    deciding = [targets[t] for t in (deciding_targets or DECIDING_TARGETS) if t in targets]
    if not deciding:
        return SkillTrust(
            scenario_class=scenario_class,
            model=model,
            recommendation="DO_NOT_USE",
            reason="no scored windows for this scenario class; do not trust it",
            targets=targets,
            evidence=evidence,
        )
    worst = min(deciding, key=lambda t: _ORDER[t.recommendation])
    return SkillTrust(
        scenario_class=scenario_class,
        model=model,
        recommendation=worst.recommendation,
        reason=f"decided by {worst.target}: {worst.reason}",
        targets=targets,
        evidence=evidence,
    )

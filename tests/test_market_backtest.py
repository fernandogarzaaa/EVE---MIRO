"""Walk-forward backtest, grounding, event detection and the skill trust rule."""

from __future__ import annotations

import numpy as np
import pytest

from eve_miro.core.calibration.params import CalibrationParams
from eve_miro.core.evaluation.market_backtest import (
    Climatology,
    GaussianWalk,
    GroundingRule,
    SimForecaster,
    evaluate_origin,
    origin_indices,
    run_backtest,
    scale_for_sigma,
    summarize,
)
from eve_miro.core.evaluation.market_events import (
    CLASS_SCENARIO,
    EVENT_CLASSES,
    detect_events,
    run_shock_backtest,
    summarize_class,
    template_shocks,
)
from eve_miro.core.reality.skill_trust import (
    MIN_DATES,
    decide_target,
    skill_trust_from_summary,
)

PARAMS = CalibrationParams.starting_point().to_dict()
RESPONSE = ((0.25, 0.004), (1.0, 0.009), (3.0, 0.024), (6.0, 0.046))


def _closes(n: int = 900, seed: int = 3, sigma: float = 0.011) -> list[tuple[str, float]]:
    rng = np.random.default_rng(seed)
    px = 100.0 * np.exp(np.cumsum(rng.normal(0.0, sigma, n)))
    start = np.datetime64("2020-01-01")
    return [(str(start + np.timedelta64(i, "D")), float(p)) for i, p in enumerate(px)]


# -- grounding ---------------------------------------------------------------


def test_grounding_blends_trailing_and_long_variance():
    rng = np.random.default_rng(0)
    hist = np.concatenate([rng.normal(0, 0.01, 600), rng.normal(0, 0.03, 20)])
    lo = GroundingRule(weight=0.0).sigma_daily(hist)
    hi = GroundingRule(weight=1.0).sigma_daily(hist)
    mid = GroundingRule(weight=0.5).sigma_daily(hist)
    assert hi == pytest.approx(np.std(hist[-20:], ddof=1))
    assert lo == pytest.approx(np.std(hist[-504:], ddof=1))
    assert lo < mid < hi
    assert mid == pytest.approx(np.sqrt(0.5 * lo**2 + 0.5 * hi**2))


def test_grounding_fails_closed():
    with pytest.raises(ValueError):
        GroundingRule(weight=1.5)
    with pytest.raises(ValueError):
        GroundingRule().sigma_daily(np.zeros(5))
    with pytest.raises(ValueError, match="not positive"):
        GroundingRule().sigma_daily(np.zeros(600))


def test_scale_for_sigma_inverts_and_clamps():
    assert scale_for_sigma(RESPONSE, 0.009) == pytest.approx(1.0)
    assert 1.0 < scale_for_sigma(RESPONSE, 0.015) < 3.0
    assert scale_for_sigma(RESPONSE, 0.0001) == 0.25  # below the noise floor
    assert scale_for_sigma(RESPONSE, 1.0) == 6.0  # above the measured range
    # a non-monotone measurement is flattened, never extrapolated through
    bumpy = ((1.0, 0.010), (2.0, 0.009), (3.0, 0.02))
    assert scale_for_sigma(bumpy, 0.015) > 2.0
    with pytest.raises(ValueError):
        scale_for_sigma(((1.0, 0.01),), 0.01)


# -- the walk ----------------------------------------------------------------


def test_origin_indices_respect_history_period_and_window_end():
    dates = [d for d, _ in _closes(700)]
    idx = origin_indices(dates, start=dates[0], end=dates[-1], horizon=20, stride=20, min_history=504)
    assert idx[0] == 504
    assert all(b - a == 20 for a, b in zip(idx, idx[1:]))
    assert idx[-1] + 20 < len(dates)
    capped = origin_indices(dates, start=dates[0], end=dates[560], horizon=20, stride=20, min_history=504)
    assert capped == [504, 524]  # windows ending after `end` are excluded
    assert origin_indices(dates, start="2099-01-01", end="2099-12-31", horizon=20, stride=20, min_history=504) == []


def test_forecasters_see_only_history_before_the_origin():
    rows = _closes(700)
    rets = np.diff(np.log(np.array([c for _, c in rows])))
    seen: list[int] = []

    class Spy:
        name = "spy"

        def sample(self, hist, horizon, members, seed):
            seen.append(len(hist))
            assert np.array_equal(hist, rets[:600])
            return np.random.default_rng(seed).normal(0, 0.01, (members, horizon))

    out = evaluate_origin(
        ticker="T", ticker_index=0, returns=rets, origin_index=600, origin_date=rows[600][0],
        horizon=20, members=8, forecasters=[Spy()],
    )
    assert seen == [600]
    assert {r["target"] for r in out} == {"realized_vol", "max_drawdown", "terminal_return"}
    obs = next(r["observed"] for r in out if r["target"] == "terminal_return")
    assert obs == pytest.approx(float(rets[600:620].sum()))


def test_evaluate_origin_rejects_incomplete_window():
    rets = np.random.default_rng(0).normal(0, 0.01, 610)
    with pytest.raises(ValueError, match="incomplete"):
        evaluate_origin(ticker="T", ticker_index=0, returns=rets, origin_index=600,
                        origin_date="d", horizon=20, members=4, forecasters=[Climatology()])


def test_backtest_ranks_a_correct_forecaster_above_a_wrong_one():
    """On iid Gaussian data the right volatility must beat a 3x wrong one."""
    closes = {"A": _closes(1400, seed=11), "B": _closes(1400, seed=12)}

    class Fixed:
        def __init__(self, name, sigma):
            self.name, self.sigma = name, sigma

        def sample(self, hist, horizon, members, seed):
            return np.random.default_rng(seed).normal(0, self.sigma, (members, horizon))

    rows = run_backtest(
        closes, [Climatology(), GaussianWalk(), Fixed("right", 0.011), Fixed("wrong", 0.033)],
        start="2020-01-01", end="2030-01-01", members=40,
    )
    s = summarize(rows)
    vol = s["realized_vol"]["models"]
    assert vol["right"]["mean_crps"] < vol["wrong"]["mean_crps"] / 3
    assert vol["right"]["coverage80"] == pytest.approx(0.8, abs=0.15)
    assert vol["wrong"]["coverage80"] < 0.2
    assert vol["wrong"]["vs"]["climatology"]["skill"] < -1.0
    assert vol["wrong"]["vs"]["climatology"]["p_better"] > 0.99
    # significance is clustered by date: two tickers do not double the sample
    assert vol["right"]["n_windows"] == 2 * vol["right"]["n_dates"]
    assert vol["right"]["vs"]["climatology"]["n_dates"] == vol["right"]["n_dates"]


def test_backtest_is_deterministic_and_fails_closed_without_origins():
    closes = {"A": _closes(700)}
    fcs = [Climatology(), GaussianWalk()]
    a = run_backtest(closes, fcs, start="2020-01-01", end="2030-01-01", members=10)
    b = run_backtest(closes, fcs, start="2020-01-01", end="2030-01-01", members=10)
    assert a == b
    with pytest.raises(ValueError, match="no admissible origins"):
        run_backtest(closes, fcs, start="2099-01-01", end="2099-12-31")


def test_sim_forecaster_grounding_moves_ensemble_volatility():
    calm = np.random.default_rng(1).normal(0, 0.006, 600)
    wild = np.random.default_rng(1).normal(0, 0.03, 600)
    fc = SimForecaster(name="sim", params=PARAMS, grounding=GroundingRule(1.0), vol_response=RESPONSE)
    assert fc.vol_scale(wild) > 3 * fc.vol_scale(calm)
    v_calm = fc.sample(calm, 20, 10, seed=5).std()
    v_wild = fc.sample(wild, 20, 10, seed=5).std()
    assert v_wild > 2 * v_calm
    ungrounded = SimForecaster(name="sim", params=PARAMS)
    assert ungrounded.vol_scale(wild) == 1.0
    with pytest.raises(ValueError):
        SimForecaster(name="sim", params=PARAMS, grounding=GroundingRule(1.0)).vol_scale(calm)


# -- skill trust -------------------------------------------------------------


def _decide(**over):
    base = dict(target="realized_vol", n_dates=30, mean_crps=0.03, coverage80=0.8,
                best_reference="climatology", skill=0.1, p_better=0.01)
    base.update(over)
    return decide_target(**base)


def test_trust_rule_branches():
    assert _decide().recommendation == "USE"
    assert _decide(n_dates=MIN_DATES - 1).recommendation == "DO_NOT_USE"
    assert "insufficient evidence" in _decide(n_dates=3).reason
    # better on average but not significantly: no USE
    assert _decide(p_better=0.2).recommendation == "CAUTION"
    # a tie with a naive reference is CAUTION, not a pass
    assert _decide(skill=-0.02, p_better=0.6).recommendation == "CAUTION"
    assert _decide(skill=-0.3, p_better=0.99).recommendation == "DO_NOT_USE"
    # skilful but overconfident intervals are not usable
    assert _decide(coverage80=0.45).recommendation == "DO_NOT_USE"
    assert "miscalibrated" in _decide(coverage80=0.45).reason
    # significant skill with slightly loose coverage is only CAUTION
    assert _decide(coverage80=0.93).recommendation == "CAUTION"
    assert _decide(skill=None, p_better=None).recommendation == "DO_NOT_USE"


def test_class_trust_is_the_worst_deciding_target_and_ignores_terminal_return():
    def block(skill, p, cov=0.8):
        return {"best_reference": "climatology", "models": {"m": {
            "n_dates": 30, "mean_crps": 0.01, "coverage80": cov,
            "vs": {"climatology": {"skill": skill, "p_better": p}}}}}

    summary = {
        "realized_vol": block(0.2, 0.001),
        "max_drawdown": block(0.01, 0.4),
        "terminal_return": block(-0.5, 0.999, cov=0.2),
    }
    t = skill_trust_from_summary(summary, scenario_class="baseline", model="m")
    assert t.targets["realized_vol"].recommendation == "USE"
    assert t.targets["terminal_return"].recommendation == "DO_NOT_USE"
    assert t.recommendation == "CAUTION" and "max_drawdown" in t.reason
    assert "baseline" in t.describe()
    empty = skill_trust_from_summary(summary, scenario_class="baseline", model="absent")
    assert empty.recommendation == "DO_NOT_USE"


# -- events ------------------------------------------------------------------


def _event_closes() -> dict[str, list[tuple[str, float]]]:
    rng = np.random.default_rng(21)
    rets = rng.normal(0, 0.008, 900)
    rets[600] = -0.09  # gap down, then keeps drifting
    rets[601:606] = -0.004
    rets[700] = -0.09  # gap down, then snaps back
    rets[701] = 0.04
    rets[702:706] = 0.01
    rets[800] = -0.03  # two escalating down days
    rets[801] = -0.035
    px = 100.0 * np.exp(np.concatenate([[0.0], np.cumsum(rets)]))
    start = np.datetime64("2020-01-01")
    return {"T": [(str(start + np.timedelta64(i, "D")), float(p)) for i, p in enumerate(px)]}


def test_event_detection_classifies_by_what_followed():
    events = detect_events(_event_closes(), start="2020-01-01")
    by = {(e["scenario_class"], e["origin_index"]) for e in events}
    assert ("sell_shock", 600) in by and ("earn_gap_down", 600) in by
    assert ("earn_gap_snapback", 600) not in by
    assert ("sell_shock", 700) in by and ("earn_gap_snapback", 700) in by
    assert ("sector_flash", 700) in by and ("earn_gap_down", 700) not in by
    assert ("macro_slide", 800) in by
    e = next(e for e in events if e["origin_index"] == 600 and e["scenario_class"] == "sell_shock")
    assert e["event_return"] == pytest.approx(-0.09)
    assert detect_events(_event_closes(), start="2099-01-01") == []


def test_events_of_one_class_do_not_overlap():
    events = detect_events(_event_closes(), start="2020-01-01", horizon=20)
    for sclass in EVENT_CLASSES:
        idx = sorted(e["origin_index"] for e in events if e["scenario_class"] == sclass)
        assert all(b - a >= 20 for a, b in zip(idx, idx[1:]))


def test_every_class_has_a_template_with_shocks():
    assert set(CLASS_SCENARIO) == set(EVENT_CLASSES)
    for sclass, scenario in CLASS_SCENARIO.items():
        shocks = template_shocks(scenario)
        assert shocks, sclass
        assert all(s.hour >= 0 for s in shocks)
    with pytest.raises(FileNotFoundError):
        template_shocks("no_such_scenario")


def test_shock_backtest_scores_template_against_no_shock_baseline():
    closes = _event_closes()
    events = [e for e in detect_events(closes, start="2020-01-01") if e["scenario_class"] == "sell_shock"]
    doc = run_shock_backtest(
        closes, events, params=PARAMS, vol_response=RESPONSE,
        grounding=GroundingRule(0.5), members=6,
    )
    block = doc["classes"]["sell_shock"]
    assert block["n_events"] == len(events) == 2
    dd = block["targets"]["max_drawdown"]
    assert dd["template_mean_crps"] > 0 and dd["baseline_mean_crps"] > 0
    assert dd["skill_vs_baseline"] is not None
    # two events can never be enough to call it
    assert block["verdict"] == "INSUFFICIENT_EVENTS"
    assert doc["classes"]["rate_shock"]["verdict"] == "INSUFFICIENT_EVENTS"
    assert "never how likely" in doc["note"]


def test_class_verdict_needs_significance_not_just_a_better_mean():
    def rows(template_scale, n=24):
        rng = np.random.default_rng(4)
        out = []
        for i in range(n):
            base = 0.03 + rng.normal(0, 0.002)
            for model, crps in (("template", base * template_scale + rng.normal(0, 0.001)),
                                ("baseline_sim", base), ("climatology", base * 1.1)):
                for target in ("realized_vol", "max_drawdown", "terminal_return"):
                    out.append({"ticker": "T", "origin": f"2021-01-{i + 1:02d}", "model": model,
                                "target": target, "crps": crps, "covered": True})
        return out

    assert summarize_class(rows(0.6), holdout_start="2024-01-01")["verdict"] == "DESCRIBES_EVENTS"
    assert summarize_class(rows(1.6), holdout_start="2024-01-01")["verdict"] == "WORSE_THAN_NO_SHOCK"
    assert summarize_class(rows(1.0), holdout_start="2024-01-01")["verdict"] == "NO_EVIDENCE"
    assert summarize_class(rows(0.6, n=5), holdout_start="2024-01-01")["verdict"] == "INSUFFICIENT_EVENTS"

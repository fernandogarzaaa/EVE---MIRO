"""Stochastic fundamental and the fast single-instrument core."""

from __future__ import annotations

import math

import numpy as np
import pytest

from eve_miro.core.calibration.params import CalibrationParams, build_agents
from eve_miro.core.calibration.runner import simulate_daily_closes
from marketsim.fastsim import Shock, simulate_path
from marketsim.fundamental import FundamentalSpec, log_increments


def _v2(**over) -> CalibrationParams:
    d = CalibrationParams.starting_point().to_dict()
    d.update(over)
    return CalibrationParams.from_dict(d)


def test_inactive_spec_is_all_zeros():
    assert log_increments(FundamentalSpec(), hours=48, seed=1) == [0.0] * 48


def test_increments_deterministic_and_seed_dependent():
    spec = FundamentalSpec(vol_daily=0.01, vol_persist=0.9, volvol=0.2)
    a = log_increments(spec, hours=240, seed=7)
    assert a == log_increments(spec, hours=240, seed=7)
    assert a != log_increments(spec, hours=240, seed=8)


def test_unconditional_daily_vol_matches_spec():
    spec = FundamentalSpec(vol_daily=0.012, vol_persist=0.9, volvol=0.25)
    daily = []
    for seed in range(300):
        inc = np.array(log_increments(spec, hours=24 * 40, seed=seed))
        daily.extend(inc.reshape(-1, 24).sum(axis=1))
    assert np.std(daily) == pytest.approx(0.012, rel=0.08)


def test_vol_scale_scales_linearly():
    spec = FundamentalSpec(vol_daily=0.01, vol_persist=0.5, volvol=0.1)
    a = np.array(log_increments(spec, hours=120, seed=3))
    b = np.array(log_increments(spec.scaled(2.5), hours=120, seed=3))
    assert np.allclose(b, 2.5 * a)


def test_volvol_makes_realized_vol_more_dispersed():
    def vols(spec):
        out = []
        for seed in range(200):
            inc = np.array(log_increments(spec, hours=24 * 20, seed=seed))
            out.append(inc.reshape(-1, 24).sum(axis=1).std())
        return np.std(out) / np.mean(out)

    flat = vols(FundamentalSpec(vol_daily=0.01))
    clustered = vols(FundamentalSpec(vol_daily=0.01, vol_persist=0.95, volvol=0.3))
    assert clustered > 1.5 * flat


@pytest.mark.parametrize(
    "kwargs",
    [
        {"vol_daily": -0.1},
        {"vol_daily": 0.01, "vol_persist": 1.0},
        {"vol_daily": 0.01, "volvol": -1.0},
        {"vol_daily": 0.01, "vol_scale": 0.0},
        {"vol_daily": float("nan")},
    ],
)
def test_spec_rejects_bad_values(kwargs):
    with pytest.raises(ValueError):
        FundamentalSpec(**kwargs)


def test_v1_vector_is_version_1_and_v2_runner_args_fail_closed():
    d = {k: v for k, v in CalibrationParams.starting_point().to_dict().items() if not k.startswith("fund_vol")}
    v1 = CalibrationParams.from_dict(d)
    assert v1.model_version == 1 and not v1.fundamental_spec().active
    with pytest.raises(ValueError):
        simulate_daily_closes(v1, days=5, seed=1, vol_scale=2.0)
    with pytest.raises(ValueError):
        simulate_daily_closes(v1, days=5, seed=1, shocks=(Shock("rate_shock", 30, fair_value_pct_change=-0.1),))


def test_v2_runner_deterministic_and_price_follows_fundamental():
    p = _v2()
    assert p.model_version == 2
    a = simulate_daily_closes(p, days=20, seed=11)
    assert a == simulate_daily_closes(p, days=20, seed=11)
    assert len(a) == 20 and all(c > 0 for c in a)
    path = simulate_path(
        build_agents(p, "ACME", 5), hours=24 * 30, seed=5, fundamental=p.fundamental_spec()
    )
    gap = np.abs(np.log(np.array(path.mids) / np.array(path.fair_values)))
    assert np.median(gap) < 0.03  # traded price tracks fair value
    assert path.fair_values[-1] != path.fair_values[0]


def test_grounding_scale_raises_simulated_vol():
    p = _v2()

    def vol(scale):
        out = []
        for seed in range(12):
            c = np.array(simulate_daily_closes(p, days=21, seed=100 + seed, vol_scale=scale))
            out.append(np.diff(np.log(c)).std())
        return float(np.mean(out))

    # Order flow adds noise on top, so the response is monotone but sub-linear.
    assert vol(3.0) > 1.1 * vol(1.0)
    assert vol(8.0) > 1.3 * vol(1.0)


def test_shocks_move_the_path_the_right_way():
    p = _v2()

    def run(shocks):
        return simulate_path(
            build_agents(p, "ACME", 9), hours=24 * 6, seed=9,
            fundamental=p.fundamental_spec(), shocks=shocks,
        )

    base = run(())
    rate = run((Shock("rate_shock", 24, fair_value_pct_change=-0.2),))
    assert rate.fair_values[30] == pytest.approx(base.fair_values[30] * 0.8)
    assert rate.mids[-1] < base.mids[-1] * 0.9
    sell = run((Shock("sell_shock", 24, quantity=50_000.0, duration_hours=12),))
    assert min(sell.mids[24:40]) < min(base.mids[24:40])
    spike = run((Shock("volatility_spike", 24, multiplier=5.0, duration_hours=48),))
    r_base = np.diff(np.log(base.fair_values[24:72]))
    r_spike = np.diff(np.log(spike.fair_values[24:72]))
    assert np.std(r_spike) == pytest.approx(5.0 * np.std(r_base), rel=1e-6)


def test_shock_parsing_from_scenario_interventions():
    s = Shock.from_intervention(
        {"type": "sell_shock", "timestamp": "+7h", "extra": {"quantity": 90000.0, "duration_hours": 30}}
    )
    assert (s.kind, s.hour, s.quantity, s.duration_hours) == ("sell_shock", 7, 90000.0, 30)
    assert Shock.from_intervention({"type": "evacuation_order", "timestamp": "+1h"}) is None
    with pytest.raises(ValueError):
        Shock.from_intervention({"type": "rate_shock", "timestamp": "2024-11-04T06:00:00Z"})


def test_fast_core_fails_closed_on_bad_input():
    p = _v2()
    agents = build_agents(p, "ACME", 1)
    with pytest.raises(ValueError):
        simulate_path(agents, hours=0, seed=1)
    with pytest.raises(ValueError):
        simulate_path(agents, hours=5, seed=1, initial_price=0.0)
    with pytest.raises(ValueError):
        simulate_path([], hours=5, seed=1)
    assert math.isfinite(simulate_path(agents, hours=5, seed=1).mids[-1])

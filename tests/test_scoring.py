"""Forecast-verification primitives: CRPS, PIT, skill, Diebold-Mariano."""

from __future__ import annotations

import numpy as np
import pytest

from eve_miro.core.evaluation.scoring import (
    central_interval_covers,
    crps_ensemble,
    diebold_mariano,
    pit_value,
    skill_score,
    window_statistics,
)


def test_crps_matches_brute_force_definition():
    rng = np.random.default_rng(1)
    x = rng.normal(size=40)
    y = 0.3
    m = len(x)
    pair = np.abs(x[:, None] - x[None, :]).sum()
    assert crps_ensemble(x, y, fair=False) == pytest.approx(np.abs(x - y).mean() - pair / (2 * m * m))
    assert crps_ensemble(x, y) == pytest.approx(np.abs(x - y).mean() - pair / (2 * m * (m - 1)))


def test_crps_is_proper_true_distribution_scores_best():
    rng = np.random.default_rng(2)
    obs = rng.normal(0.0, 1.0, size=600)
    good = [crps_ensemble(rng.normal(0.0, 1.0, 60), y) for y in obs]
    too_narrow = [crps_ensemble(rng.normal(0.0, 0.3, 60), y) for y in obs]
    too_wide = [crps_ensemble(rng.normal(0.0, 3.0, 60), y) for y in obs]
    biased = [crps_ensemble(rng.normal(1.0, 1.0, 60), y) for y in obs]
    assert np.mean(good) < min(np.mean(too_narrow), np.mean(too_wide), np.mean(biased))


def test_fair_crps_is_unbiased_across_ensemble_sizes():
    rng = np.random.default_rng(3)
    obs = rng.normal(size=3000)
    small = np.mean([crps_ensemble(rng.normal(size=5), y) for y in obs])
    large = np.mean([crps_ensemble(rng.normal(size=80), y) for y in obs])
    assert small == pytest.approx(large, rel=0.05)
    biased_small = np.mean([crps_ensemble(rng.normal(size=5), y, fair=False) for y in obs])
    assert biased_small > large * 1.08


def test_crps_rejects_bad_input():
    with pytest.raises(ValueError):
        crps_ensemble([1.0], 0.0)
    with pytest.raises(ValueError):
        crps_ensemble([1.0, float("nan")], 0.0)
    with pytest.raises(ValueError):
        crps_ensemble([1.0, 2.0], float("inf"))


def test_pit_uniform_and_coverage_nominal_for_calibrated_forecaster():
    rng = np.random.default_rng(4)
    pits, covered = [], []
    for _ in range(1500):
        ens = rng.normal(size=50)
        y = rng.normal()
        pits.append(pit_value(ens, y))
        covered.append(central_interval_covers(ens, y, 0.8))
    assert np.mean(pits) == pytest.approx(0.5, abs=0.03)
    assert np.mean(covered) == pytest.approx(0.8, abs=0.04)


def test_skill_score_sign_and_degenerate_reference():
    assert skill_score([1.0, 1.0], [2.0, 2.0]) == pytest.approx(0.5)
    assert skill_score([2.0, 2.0], [1.0, 1.0]) == pytest.approx(-1.0)
    assert skill_score([1.0], [0.0]) is None
    with pytest.raises(ValueError):
        skill_score([1.0], [1.0, 2.0])


def test_dm_detects_a_better_forecaster_and_not_a_tie():
    rng = np.random.default_rng(5)
    base = rng.uniform(1.0, 2.0, size=60)
    better = diebold_mariano(base - 0.3 + rng.normal(0, 0.1, 60), base)
    assert better.mean_diff < 0 and better.p_a_better < 0.01
    tie = diebold_mariano(base + rng.normal(0, 0.1, 60), base + rng.normal(0, 0.1, 60))
    assert tie.p_two_sided > 0.05


def test_dm_undefined_cases_return_none_not_a_fake_number():
    assert diebold_mariano([1.0, 2.0], [1.0, 2.0]).statistic is None
    assert diebold_mariano([1.0, 1.0, 1.0, 1.0], [0.5, 0.5, 0.5, 0.5]).statistic is None
    with pytest.raises(ValueError):
        diebold_mariano([1.0], [1.0, 2.0])


def test_dm_lag_widens_pvalue_for_autocorrelated_differences():
    rng = np.random.default_rng(6)
    e = rng.normal(size=204)
    d = np.convolve(e, np.ones(5) / 5, mode="valid") - 0.15  # overlapping-window style
    p0 = diebold_mariano(d, np.zeros_like(d), lag=0).p_a_better
    p4 = diebold_mariano(d, np.zeros_like(d), lag=4).p_a_better
    assert p4 > p0


def test_window_statistics_known_path():
    lr = np.log(np.array([[1.1, 0.5, 2.0]]))  # 100 -> 110 -> 55 -> 110
    s = window_statistics(lr)
    assert s["max_drawdown"][0] == pytest.approx(-0.5)
    assert s["terminal_return"][0] == pytest.approx(np.log(1.1))
    assert s["realized_vol"][0] == pytest.approx(lr.std(ddof=1) * np.sqrt(252))
    up = window_statistics(np.full((1, 5), 0.01))
    assert up["max_drawdown"][0] == 0.0
    with pytest.raises(ValueError):
        window_statistics(np.array([[0.1]]))

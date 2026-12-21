"""Verified domains: harness, seismic (ETAS), epidemic (SIR), weather (dressing),
the trust board and the simulate front end. Synthetic data only, no network."""

from __future__ import annotations

import json
import math

import numpy as np
import pytest

from eve_miro.core.evaluation.market_backtest import summarize
from eve_miro.core.evaluation.verification import Case, score_case, score_cases
from eve_miro.domains import epidemic as ep
from eve_miro.domains import seismic as sm
from eve_miro.domains import weather as wx
from eve_miro.domains import registry, simulate


# -- harness -----------------------------------------------------------------


class _Const:
    def __init__(self, name, mean, sd):
        self.name, self.mean, self.sd = name, mean, sd

    def forecast(self, history, seed):
        return {"x": np.random.default_rng(seed).normal(self.mean, self.sd, 60)}


def test_harness_passes_history_only_and_scores_every_target():
    seen = []

    class Spy:
        name = "spy"

        def forecast(self, history, seed):
            seen.append(history)
            return {"a": np.arange(10.0), "b": np.arange(10.0)}

    rows = score_case(Case("s", "2020-01-01", history="H", truth={"a": 4.0, "b": 40.0}), [Spy()], seed=1)
    assert seen == ["H"]
    assert {r["target"] for r in rows} == {"a", "b"}
    assert next(r for r in rows if r["target"] == "a")["covered"] is True
    assert next(r for r in rows if r["target"] == "b")["covered"] is False


def test_harness_fails_closed_on_missing_target_and_empty_cases():
    class Half:
        name = "half"

        def forecast(self, history, seed):
            return {"a": np.arange(5.0)}

    with pytest.raises(ValueError, match="no ensemble for target 'b'"):
        score_case(Case("s", "d", None, {"a": 1.0, "b": 2.0}), [Half()], seed=1)
    with pytest.raises(ValueError):
        score_cases([], [Half()])


def test_harness_rows_feed_summarize_for_any_domain():
    rng = np.random.default_rng(0)
    cases = [Case("s", f"2020-{1 + i // 28:02d}-{1 + i % 28:02d}", None, {"x": float(rng.normal())}) for i in range(60)]
    rows = score_cases(cases, [_Const("ref", 0.0, 1.0), _Const("bad", 3.0, 1.0)])
    s = summarize(rows, references=("ref",), horizon=1, stride=1, targets=("x",))
    assert s["x"]["best_reference"] == "ref"
    assert s["x"]["models"]["bad"]["vs"]["ref"]["skill"] < -1
    assert score_cases(cases, [_Const("ref", 0.0, 1.0)]) == score_cases(cases, [_Const("ref", 0.0, 1.0)])


# -- seismic -----------------------------------------------------------------

TRUE = sm.EtasParams(mu=0.3, k=0.008, alpha=0.8, c=0.01, p=1.15, b=1.0, mc=4.5)


def _synthetic_catalog(days: float = 2500.0, seed: int = 0) -> np.ndarray:
    """A catalogue drawn from a known ETAS process, in weekly blocks."""
    rng = np.random.default_rng(seed)
    t = np.empty(0)
    m = np.empty(0)
    t0 = 0.0
    while t0 < days:
        # simulate_window returns magnitudes only; rebuild times by rerunning
        # with a fixed seed is unnecessary: uniform placement inside the week
        # keeps the weekly counts, which is all these tests rely on.
        mags = sm.simulate_window(TRUE, t, m, t0=t0, days=7.0, rng=rng)
        times = np.sort(t0 + rng.random(len(mags)) * 7.0)
        t, m = np.concatenate([t, times]), np.concatenate([m, mags])
        t0 += 7.0
    return np.column_stack([t, m])


def test_branching_ratio_and_stability_cap():
    assert 0 < TRUE.branching_ratio() < 1
    hot = sm.EtasParams(mu=0.3, k=0.5, alpha=1.0, c=0.01, p=1.05, b=1.0, mc=4.5)
    assert hot.branching_ratio() > 1


def test_gutenberg_richter_and_omori_samplers():
    rng = np.random.default_rng(1)
    mags = sm._sample_gr(rng, 20000, b=1.0, mc=4.5)
    assert mags.min() >= 4.5 and mags.max() <= sm.M_MAX
    # Catalogues report magnitudes to 0.1, so "M >= 4.5" holds true values
    # from 4.45 up; the estimator's binning correction assumes exactly that.
    reported = np.round(sm._sample_gr(rng, 20000, b=1.0, mc=4.45), 1)
    assert sm.aki_b_value(reported, 4.5) == pytest.approx(1.0, abs=0.06)
    d = sm._sample_omori(rng, 20000, c=0.01, p=1.2, a=0.5, b=7.5)
    assert d.min() >= 0.5 and d.max() <= 7.5
    assert np.mean(d < 2.0) > np.mean(d > 5.0)  # decays
    with pytest.raises(ValueError):
        sm.aki_b_value(np.array([5.0] * 5), 4.5)


def test_a_large_event_raises_the_simulated_rate():
    rng = np.random.default_rng(2)
    quiet = [len(sm.simulate_window(TRUE, np.empty(0), np.empty(0), t0=100.0, days=7.0, rng=rng)) for _ in range(300)]
    after = [
        len(sm.simulate_window(TRUE, np.array([99.99]), np.array([7.5]), t0=100.0, days=7.0, rng=rng))
        for _ in range(300)
    ]
    assert np.mean(after) > 3 * np.mean(quiet)
    assert TRUE.mu * 7 * 0.9 < np.mean(quiet) < TRUE.mu * 7 / (1 - TRUE.branching_ratio())


def test_etas_fit_is_stable_and_beats_climatology_on_its_own_process():
    cat = _synthetic_catalog()
    split = 1800.0
    params = sm.fit_etas(cat[cat[:, 0] < split], 4.5, max_events=900)
    assert params.branching_ratio() <= sm.STABLE_BRANCHING + 1e-9
    assert params.mu > 0 and 0.8 <= params.p <= 2.0
    assert params.b == pytest.approx(1.0, abs=0.2)
    region = sm.Region("synthetic", 0, 1, 0, 1)
    # build_cases works in epoch days; this catalogue starts at day 0 = 1970-01-01
    cases = sm.build_cases(region, cat, start="1974-12-06", end="1976-11-01")
    assert len(cases) > 80
    rows = score_cases(cases, sm.forecasters_for(TRUE, members=60))
    s = summarize(rows, references=sm.REFERENCES, horizon=7, stride=7, targets=sm.TARGETS)
    etas = s["count"]["models"]["etas"]
    assert etas["vs"][s["count"]["best_reference"]]["skill"] > 0
    assert 0.6 <= etas["coverage80"] <= 0.97


def test_seismic_cases_hold_no_event_at_or_after_the_origin():
    cat = _synthetic_catalog(days=1200.0, seed=3)
    cases = sm.build_cases(sm.Region("x", 0, 1, 0, 1), cat, start="1972-06-01", end="1973-01-01")
    for c in cases[:20]:
        assert c.history.t.size == 0 or c.history.t.max() < c.history.t0
        in_window = (cat[:, 0] >= c.history.t0) & (cat[:, 0] < c.history.t0 + 7.0)
        assert c.truth["count"] == in_window.sum()
        assert c.truth["max_magnitude"] == (cat[in_window, 1].max() if in_window.any() else 4.5)


def test_window_climatology_needs_history():
    h = sm.History(t=np.array([1.0, 2.0]), m=np.array([5.0, 5.0]), t0=3.0, days=7.0, mc=4.5)
    with pytest.raises(ValueError):
        sm.WindowClimatology(n_windows=10, name="c").forecast(h, 1)


# -- epidemic ----------------------------------------------------------------


def _flu_series(years: int = 12, seed: int = 0) -> list[tuple[int, float]]:
    rng = np.random.default_rng(seed)
    rows = []
    for y in range(years):
        peak = rng.uniform(3.0, 6.0)
        for w in range(1, 53):
            season = math.exp(-0.5 * ((((w - 3 + 26) % 52) - 26) / 5.0) ** 2)
            rows.append(((2003 + y) * 100 + w, float((1.0 + peak * season) * math.exp(rng.normal(0, 0.05)))))
    return rows


def test_seasonal_growth_points_up_in_autumn_and_down_after_the_peak():
    rows = _flu_series()
    y = np.array([v for _, v in rows])
    wk = np.array([e % 100 for e, _ in rows])
    g = ep.seasonal_growth(y, wk)
    assert g[48 - 1] > 0.05 and g[8 - 1] < -0.05
    assert np.all(ep.seasonal_growth(y[:50], wk[:50]) == 0)


def test_epidemic_cases_are_cut_at_the_origin_week():
    series = {"nat": _flu_series()}
    cases = ep.build_cases(series, start_epiweek=200840)
    assert cases
    c = cases[0]
    ew = [e for e, _ in series["nat"]]
    o = ew.index(int(c.origin))
    assert len(c.history.values) == o + 1
    for h in ep.HORIZONS:
        assert c.truth[f"wili_{h}wk"] == series["nat"][o + h][1]


def test_epidemic_forecasters_issue_all_targets_and_sir_follows_the_trend():
    rows = _flu_series()
    y = np.array([v for _, v in rows])
    wk = np.array([e % 100 for e, _ in rows])
    o = len(y) - 52 + 47  # week 48 of the last year: rising
    hist = ep.History(values=y[: o + 1], weeks=wk[: o + 1])
    for fc in ep.forecasters(80):
        out = fc.forecast(hist, 3)
        assert set(out) == set(ep.TARGETS)
        assert all(np.all(v > 0) and np.all(np.isfinite(v)) for v in out.values())
    sir = ep.SirForecaster(members=200).forecast(hist, 3)
    assert np.median(sir["wili_2wk"]) > y[o]  # a rising season keeps rising
    assert np.median(sir["wili_4wk"]) < 4 * y[o]  # and does not explode


# -- weather -----------------------------------------------------------------


def _weather(n_obs: int = 1500, n_fc: int = 500, seed: int = 0, bias: float = 4.0):
    rng = np.random.default_rng(seed)
    start = np.datetime64("2021-01-01")
    dates = np.array([str(start + np.timedelta64(i, "D")) for i in range(n_obs)])
    doy = np.arange(n_obs) % 365
    wind = 20 + 8 * np.sin(2 * np.pi * doy / 365) + rng.gamma(2.0, 3.0, n_obs)
    precip = rng.gamma(0.4, 8.0, n_obs)
    observed = {"dates": dates, "wind": wind, "precip": precip}
    fdates = dates[-n_fc:]
    issued = {"dates": fdates}
    for lead, noise in ((1, 1.5), (3, 2.5)):
        issued[f"wind_{lead}d"] = wind[-n_fc:] - bias + rng.normal(0, noise, n_fc)
        issued[f"precip_{lead}d"] = np.maximum(precip[-n_fc:] + rng.normal(0, noise, n_fc), 0)
    return observed, issued


def test_weather_cases_use_only_errors_known_at_the_origin():
    observed, issued = _weather()
    loc = wx.Location("x", 0.0, 0.0)
    cases = wx.build_cases(loc, observed, issued, start=str(issued["dates"][150]))
    assert len(cases) > 50
    c = cases[0]
    f = list(issued["dates"]).index(c.origin)
    o = list(observed["dates"]).index(c.origin)
    fc, past_fc, past_obs = c.history.issued["wind_max_3d"]
    assert len(past_fc) == len(past_obs) == f + 1  # nothing after the origin day
    assert fc == issued["wind_3d"][f + 3]
    assert len(c.history.obs["wind"]) == o + 1
    assert c.truth["wind_max_3d"] == observed["wind"][o + 3]


def test_dressing_removes_bias_and_beats_persistence_and_climatology():
    observed, issued = _weather()
    cases = wx.build_cases(wx.Location("x", 0.0, 0.0), observed, issued, start=str(issued["dates"][150]))
    rows = score_cases(cases, wx.forecasters(80))
    s = summarize(rows, references=wx.REFERENCES, horizon=3, stride=3, targets=wx.TARGETS)
    for target in ("wind_max_1d", "wind_max_3d"):
        e = s[target]["models"]["nwp_dressed"]
        best = s[target]["best_reference"]
        assert e["vs"][best]["skill"] > 0.15 and e["vs"][best]["p_better"] < 0.01
        assert 0.65 <= e["coverage80"] <= 0.92  # the -4 km/h bias was dressed away
    assert s["precip_1d"]["models"]["nwp_dressed"]["mean_crps"] > 0


def test_weather_missing_hours_and_short_history_fail_closed():
    observed, issued = _weather()
    loc = wx.Location("x", 0.0, 0.0)
    cases = wx.build_cases(loc, observed, issued, start=str(issued["dates"][5]))
    with pytest.raises(ValueError, match="too little forecast history"):
        wx.DressedForecast(members=10).forecast(cases[0].history, 1)
    issued["wind_1d"][200:260] = np.nan  # days with a missing hour are NaN upstream
    kept = wx.build_cases(loc, observed, issued, start=str(issued["dates"][150]))
    bad = {str(d) for d in issued["dates"][199:259]}
    assert not any(c.origin in bad for c in kept)


def test_issued_forecasts_are_requested_one_month_at_a_time():
    chunks = wx._month_chunks("2024-02-01", "2025-01-15")
    assert chunks[0] == ("2024-02-01", "2024-02-29")
    assert chunks[-1] == ("2025-01-01", "2025-01-15")
    assert len(chunks) == 12
    assert all(a[:7] == b[:7] for a, b in chunks)
    assert wx._month_chunks("2024-12-20", "2024-12-25") == [("2024-12-20", "2024-12-25")]


# -- board and simulate ------------------------------------------------------


def _doc(rec: str, skill: float) -> dict:
    return {
        "question": "q?", "period": {"start": "a", "end": "b"}, "n_dates": 50, "limits": ["l"],
        "generated_at": "2026-12-21T00:00:00+00:00",
        "trust": {"model": "m", "recommendation": rec, "reason": "because", "targets": {
            "t": {"recommendation": rec, "skill_vs_best_reference": skill, "best_reference": "climatology",
                  "coverage80": 0.8, "n_dates": 50, "reason": "because"}}},
    }


def test_board_lists_verified_stress_and_unverified_separately(tmp_path):
    vdir, mdir = tmp_path / "v", tmp_path / "m"
    vdir.mkdir()
    mdir.mkdir()
    (vdir / "seismic.json").write_text(json.dumps(_doc("USE", 0.2)))
    (vdir / "epidemic.json").write_text(json.dumps(_doc("CAUTION", 0.0)))
    (mdir / "backtest_holdout.json").write_text(json.dumps(_doc("DO_NOT_USE", -0.3)))
    (mdir / "shock_backtest.json").write_text(json.dumps({"note": "n", "classes": {
        "sell_shock": {"scenario": "sell_shock_001", "verdict": "NO_EVIDENCE", "n_events": 12,
                       "targets": {"max_drawdown": {"skill_vs_baseline": -0.1}}}}}))
    board = registry.write_board(vdir, mdir)
    assert [e["domain"] for e in board["verified"]] == ["market", "seismic", "epidemic"]
    assert {e["domain"]: e["recommendation"] for e in board["verified"]} == {
        "market": "DO_NOT_USE", "seismic": "USE", "epidemic": "CAUTION"}
    assert board["market_stress_templates"][0]["verdict"] == "NO_EVIDENCE"
    names = {u["domain"] for u in board["unverified"]}
    assert {"politics", "typhoon_evacuation_swarm"} <= names
    assert not names & {e["domain"] for e in board["verified"]}
    md = (vdir / "board.md").read_text()
    assert "Simulated but not verified" in md and "| seismic | m | t | USE | +0.200 |" in md
    assert json.loads((vdir / "board.json").read_text())["verified"] == board["verified"]


def test_board_with_nothing_verified_still_names_the_unverified(tmp_path):
    board = registry.build_board(tmp_path / "v", tmp_path / "m")
    assert board["verified"] == [] and len(board["unverified"]) >= 2


def test_simulate_answer_attaches_trust_and_reference_ranges(tmp_path):
    (tmp_path / "seismic.json").write_text(json.dumps(_doc("CAUTION", 0.0)))
    ens = {"etas": {"count": np.arange(100.0)}, "climatology": {"count": np.arange(100.0) * 2}}
    common = dict(domain="seismic", series="x", horizon="7 days", simulator="etas", ensembles=ens,
                  context={}, probabilities={"p": 0.1}, verification_dir=tmp_path, market_dir=tmp_path)
    a = simulate._answer(what_if=None, **common)
    assert a["provenance"] == "SIMULATED" and a["trust"]["recommendation"] == "CAUTION"
    assert a["ranges"]["count"]["p50"] == pytest.approx(49.5)
    assert a["reference_ranges"]["climatology"]["count"]["p90"] == pytest.approx(178.2)
    assert "read both ranges" in a["how_to_read"]
    b = simulate._answer(what_if={"hypothetical_mainshock_magnitude": 7.0}, **common)
    assert "nothing about how likely" in b["how_to_read"]


def test_simulate_unverified_domain_is_do_not_use(tmp_path):
    t = simulate._trust("weather", tmp_path, tmp_path)
    assert t["recommendation"] == "DO_NOT_USE" and "not been verified" in t["reason"]
    with pytest.raises(ValueError, match="unknown region"):
        simulate.simulate_seismic(region="atlantis", verification_dir=tmp_path)
    with pytest.raises(FileNotFoundError):
        simulate.simulate_seismic(region="japan", verification_dir=tmp_path)
    with pytest.raises(ValueError, match="unknown region"):
        simulate.simulate_epidemic(region="mars")
    with pytest.raises(ValueError, match="unknown location"):
        simulate.simulate_weather(location="atlantis")

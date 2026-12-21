"""Tests for eve-miro market-accumulate: weekly live forecast verification.

The fetch layer and the dashboard engine run are stubbed; the forecast
scoring itself runs for real on synthetic bars with a small ensemble.
Covers ledger append/idempotency, the no-leakage origin, trust decisions
(holdout backtest first, live ledger once it has enough dates, shock
verdicts from the conditional backtest), legacy records, soft skips and
fail-closed behavior. No network.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import numpy as np
import pytest

from eve_miro.cli.main import COMMANDS
from eve_miro.cli.market_accumulate import (
    BASELINE_SCENARIO,
    HORIZON_DAYS,
    MIN_BARS_PER_TICKER,
    PRODUCT_MODEL,
    TICKERS,
    accumulate_week,
    closes_from_bars,
    fetch_macro,
    forecast_rows,
    iso_week,
    load_calibration,
    load_grounding,
    read_ledger,
    recompute_trust_summary,
    score_week,
    week_seed,
)
from eve_miro.core.calibration.params import CalibrationParams
from eve_miro.core.evaluation.market_backtest import GroundingRule
from eve_miro.core.reality.skill_trust import MIN_DATES
from eve_miro.errors import EngineNotConfigured, ProviderError

PARAMS = CalibrationParams.starting_point()
RESPONSE = ((0.25, 0.004), (1.0, 0.009), (3.0, 0.024), (6.0, 0.046))
CALIBRATION = {"params": PARAMS, "vol_response": RESPONSE, "source": "test"}
GROUNDING = GroundingRule(weight=0.5)
N_BARS = MIN_BARS_PER_TICKER + 10


def _bars(seed: int = 1, tickers=("SPY", "AAPL"), tail_shift: float = 0.0) -> list[dict]:
    """Synthetic daily closes: a seeded random walk per ticker."""
    rows = []
    for k, t in enumerate(tickers):
        rng = np.random.default_rng(seed + k)
        rets = rng.normal(0.0003, 0.011, N_BARS - 1)
        rets[-HORIZON_DAYS:] += tail_shift
        px = 100.0 * np.exp(np.concatenate([[0.0], np.cumsum(rets)]))
        for i, c in enumerate(px):
            day = np.datetime64("2024-01-01") + np.timedelta64(i, "D")
            rows.append({"ticker": t, "close": float(c), "date": f"{day}T05:00:00+00:00"})
    return rows


async def _fake_bars():
    return _bars()


async def _none():
    return None


def _make_runner(calls: list):
    async def run(scenario, hours, fixture_dir, **kwargs):
        calls.append((scenario, hours, kwargs))
        return {"scenario": scenario, "hours": hours, "alignment": {"symbols": {}}}

    return run


def _kwargs(tmp_path: Path, calls: list | None = None, **extra) -> dict:
    return dict(
        week="2026-W53",
        fetch_bars=_fake_bars,
        fetch_vix_fn=_none,
        fetch_macro_fn=_none,
        fetch_news_fn=_none,
        run_scenario=_make_runner(calls if calls is not None else []),
        ledger_path=tmp_path / "trust_ledger.jsonl",
        trust_summary_path=tmp_path / "trust_summary.json",
        latest_run_path=tmp_path / "latest_market_run.json",
        calibration=CALIBRATION,
        grounding=GROUNDING,
        backtest_path=tmp_path / "backtest_holdout.json",
        shock_path=tmp_path / "shock_backtest.json",
        members=6,
        **extra,
    )


def test_command_wired():
    assert COMMANDS["market-accumulate"].__name__ == "cmd_market_accumulate"
    assert COMMANDS["market-backtest"].__name__ == "cmd_market_backtest"


def test_iso_week_format():
    from datetime import datetime, timezone

    assert iso_week(datetime(2026, 10, 5, tzinfo=timezone.utc)) == "2026-W41"


def test_week_seed_stable_within_week_distinct_across_weeks():
    assert week_seed("2026-W46") == week_seed("2026-W46")
    assert week_seed("2026-W46") != week_seed("2026-W47")
    assert week_seed("2026-W46") == 202646


def test_ticker_universe():
    assert TICKERS == ("SPY", "AAPL", "QQQ", "IWM")


def test_accumulate_appends_one_forecast_record_then_skips(tmp_path):
    calls: list = []
    kwargs = _kwargs(tmp_path, calls)
    first = asyncio.run(accumulate_week(**kwargs))
    assert first["status"] == "ran"
    assert first["scenarios"] == [BASELINE_SCENARIO]
    # the dashboard run is the baseline scenario, grounded, at the calibrated population
    assert len(calls) == 1
    scenario, hours, run_kwargs = calls[0]
    assert (scenario, hours) == (BASELINE_SCENARIO, HORIZON_DAYS * 24)
    assert run_kwargs["population"] == 32
    assert run_kwargs["fundamental"]["vol_daily"] > 0
    assert run_kwargs["fundamental"]["vol_scale"] > 0
    assert run_kwargs["agent_kwargs"]["market_maker"]["info_weight"] == PARAMS["mm_info_weight"]

    second = asyncio.run(accumulate_week(**kwargs))
    assert second["status"] == "skipped"
    assert len(calls) == 1  # no duplicate simulation

    recs = read_ledger(kwargs["ledger_path"])
    assert len(recs) == 1
    rec = recs[0]
    assert rec["schema"] == 2 and rec["week"] == "2026-W53" and rec["data_source"] == "live"
    assert rec["scenario_class"] == "baseline" and rec["model"] == PRODUCT_MODEL
    fc = rec["forecast"]
    assert fc["horizon"] == HORIZON_DAYS and fc["members"] == 6
    assert set(fc["tickers"]) == {"SPY", "AAPL"}
    models = fc["tickers"]["SPY"]["models"]
    assert set(models) == {"climatology", "gbm_trailing", "gbm_grounded", PRODUCT_MODEL}
    entry = models[PRODUCT_MODEL]["realized_vol"]
    assert entry["crps"] >= 0 and entry["ens_lo"] <= entry["ens_median"] <= entry["ens_hi"]
    assert 0.0 < entry["pit"] < 1.0

    summary = json.loads(kwargs["trust_summary_path"].read_text())
    assert summary["schema"] == 2 and summary["n_forecast_records"] == 1
    assert summary["baseline"]["live_origin_dates"] == 1
    latest = json.loads(kwargs["latest_run_path"].read_text())
    assert latest["accumulation_week"] == "2026-W53"
    assert set(latest["trust"]) == set(summary["classes"])
    assert latest["forecast"]["origin"] == fc["origin"]


def test_forecast_never_sees_the_realized_window():
    """Changing only the last 20 days must not change any ensemble."""
    common = dict(params=PARAMS, vol_response=RESPONSE, grounding=GROUNDING, seed=7, members=6)
    a = score_week(closes_from_bars(_bars(tail_shift=0.0)), **common)
    b = score_week(closes_from_bars(_bars(tail_shift=-0.03)), **common)
    for ticker in a["tickers"]:
        for model, targets in a["tickers"][ticker]["models"].items():
            for target, e in targets.items():
                other = b["tickers"][ticker]["models"][model][target]
                assert (e["ens_lo"], e["ens_median"], e["ens_hi"]) == (
                    other["ens_lo"], other["ens_median"], other["ens_hi"],
                ), (ticker, model, target)
        # ...while the observation, and so the score, does change
        assert (
            a["tickers"][ticker]["models"][PRODUCT_MODEL]["terminal_return"]["observed"]
            != b["tickers"][ticker]["models"][PRODUCT_MODEL]["terminal_return"]["observed"]
        )
    assert a["origin"] == b["origin"]


def test_score_week_fails_closed_on_short_history():
    bars = [r for r in _bars() if r["date"] >= "2025-06-01"]
    with pytest.raises(ProviderError, match="usable closes"):
        score_week(closes_from_bars(bars), params=PARAMS, vol_response=RESPONSE,
                   grounding=GROUNDING, seed=1, members=4)


def _fc_record(week: str, origin: str, sim_crps: float, ref_crps: float, covered: bool = True) -> dict:
    def e(crps):
        return {"crps": crps, "covered": covered, "pit": 0.5, "observed": 0.1,
                "ens_lo": 0.0, "ens_median": 0.1, "ens_hi": 0.2}

    targets = ("realized_vol", "max_drawdown", "terminal_return")
    return {
        "schema": 2, "week": week, "scenario_class": "baseline",
        "forecast": {"origin": origin, "tickers": {"SPY": {"origin": origin, "models": {
            PRODUCT_MODEL: {t: e(sim_crps) for t in targets},
            "climatology": {t: e(ref_crps) for t in targets},
            "gbm_trailing": {t: e(ref_crps * 1.5) for t in targets},
        }}}},
    }


def test_baseline_trust_comes_from_holdout_backtest_until_live_has_enough_dates(tmp_path):
    backtest = tmp_path / "backtest_holdout.json"
    backtest.write_text(json.dumps({
        "period": {"start": "2024-01-01", "end": "2026-12-18"},
        "trust": {"scenario_class": "baseline", "model": PRODUCT_MODEL,
                  "recommendation": "CAUTION", "reason": "decided by realized_vol: tie",
                  "evidence": "walk-forward backtest", "targets": {
                      "max_drawdown": {"skill_vs_best_reference": 0.04}}},
    }))
    few = [_fc_record(f"2027-W{i:02d}", f"2027-01-{i + 1:02d}", 0.5, 1.0) for i in range(3)]
    s = recompute_trust_summary(few, "2027-W03", backtest_path=backtest, shock_path=tmp_path / "x.json")
    assert s["baseline"]["decided_by"] == "holdout_backtest"
    base = s["classes"]["baseline"]
    assert base["recommendation"] == "CAUTION" and base["score"] == 0.04
    assert base["n_alignments"] == 3
    # the live block is reported, and says it lacks evidence
    assert s["baseline"]["live"]["recommendation"] == "DO_NOT_USE"
    assert "insufficient evidence" in s["baseline"]["live"]["reason"]

    rng = np.random.default_rng(0)
    many = [
        _fc_record(f"2027-W{i:02d}", f"2027-{1 + i // 28:02d}-{1 + i % 28:02d}",
                   0.5 + rng.normal(0, 0.02), 1.0 + rng.normal(0, 0.02),
                   covered=(i % 5 != 0))
        for i in range(MIN_DATES + 4)
    ]
    s2 = recompute_trust_summary(many, "2027-W30", backtest_path=backtest, shock_path=tmp_path / "x.json")
    assert s2["baseline"]["decided_by"] == "live"
    assert s2["classes"]["baseline"]["recommendation"] == "USE"
    assert s2["classes"]["baseline"]["score"] == pytest.approx(0.5, abs=0.05)


def test_live_ledger_can_demote_a_simulator_that_loses_to_the_reference(tmp_path):
    rng = np.random.default_rng(1)
    recs = [
        _fc_record(f"2027-W{i:02d}", f"2027-{1 + i // 28:02d}-{1 + i % 28:02d}",
                   1.6 + rng.normal(0, 0.02), 1.0 + rng.normal(0, 0.02),
                   covered=(i % 5 != 0))
        for i in range(MIN_DATES + 2)
    ]
    s = recompute_trust_summary(recs, "2027-W30", backtest_path=tmp_path / "none.json",
                                shock_path=tmp_path / "none2.json")
    base = s["classes"]["baseline"]
    assert base["recommendation"] == "DO_NOT_USE"
    assert "significantly worse" in base["describe"]


def test_shock_classes_take_verdicts_from_conditional_backtest(tmp_path):
    shock = tmp_path / "shock_backtest.json"
    shock.write_text(json.dumps({"classes": {
        "sell_shock": {"verdict": "DESCRIBES_EVENTS", "n_events": 31,
                       "targets": {"max_drawdown": {"skill_vs_baseline": 0.21}}},
        "rate_shock": {"verdict": "WORSE_THAN_NO_SHOCK", "n_events": 14,
                       "targets": {"max_drawdown": {"skill_vs_baseline": -0.4}}},
        "macro_slide": {"verdict": "INSUFFICIENT_EVENTS", "n_events": 3, "targets": {}},
    }}))
    s = recompute_trust_summary([], "2027-W01", backtest_path=tmp_path / "n.json", shock_path=shock)
    c = s["classes"]
    # a template that describes its events is a stress shape: CAUTION at most, never USE
    assert c["sell_shock"]["recommendation"] == "CAUTION" and c["sell_shock"]["score"] == 0.21
    assert c["sell_shock"]["n_alignments"] == 31
    assert "nothing about how likely" in c["sell_shock"]["describe"]
    assert c["rate_shock"]["recommendation"] == "DO_NOT_USE"
    assert c["macro_slide"]["recommendation"] == "DO_NOT_USE"
    # a class with no conditional evidence on file is not trusted
    assert c["volatility_spike"]["recommendation"] == "DO_NOT_USE"
    assert c["baseline"]["recommendation"] == "DO_NOT_USE"


def test_legacy_schema1_records_are_kept_but_excluded_from_trust(tmp_path):
    kwargs = _kwargs(tmp_path)
    legacy = {"week": "2026-W53", "scenario_class": "sell_shock", "scenario": "sell_shock_001",
              "alignment": {"symbols": {"AAPL": {"drawdown_error": 0.0, "ks_statistic": 0.0}}}}
    kwargs["ledger_path"].write_text(json.dumps(legacy) + "\n")
    result = asyncio.run(accumulate_week(**kwargs))
    assert result["status"] == "ran"  # a schema 1 record does not mark the week as done
    recs = read_ledger(kwargs["ledger_path"])
    assert len(recs) == 2 and recs[0] == legacy
    summary = json.loads(kwargs["trust_summary_path"].read_text())
    assert summary["legacy"]["n_schema1_records"] == 1
    assert summary["n_forecast_records"] == 1
    assert len(forecast_rows(recs)) == len(forecast_rows(recs[1:]))
    # a perfect legacy alignment buys the shock class nothing
    assert summary["classes"]["sell_shock"]["recommendation"] == "DO_NOT_USE"


def test_jev_fields_recorded_as_weak_signal_and_never_read_by_trust(tmp_path):
    judged: list = []

    def relevance(state):
        return {"sell_shock": 0.75, "baseline": 0.2}

    def judge(sim_text, realized_text):
        judged.append(sim_text)
        return 0.6

    with_jev = _kwargs(tmp_path / "a", jev=True, score_relevance_fn=relevance, judge_fn=judge)
    without = _kwargs(tmp_path / "b", jev=False)
    r1 = asyncio.run(accumulate_week(**with_jev))
    asyncio.run(accumulate_week(**without))
    assert r1["jev_relevance"]["sell_shock"] == 0.75
    assert len(judged) == 1 and "Baseline simulator forecast" in judged[0]
    rec = read_ledger(with_jev["ledger_path"])[0]
    assert rec["jev_relevance"]["sell_shock"] == 0.75 and rec["jev_judge_score"] == 0.6
    plain = read_ledger(without["ledger_path"])[0]
    assert plain["jev_relevance"] is None and plain["jev_judge_score"] is None
    a = json.loads(with_jev["trust_summary_path"].read_text())
    b = json.loads(without["trust_summary_path"].read_text())
    assert a["classes"] == b["classes"]
    latest = json.loads(with_jev["latest_run_path"].read_text())
    assert "weak signal" in latest["jev_note"]
    assert "jev_note" not in json.loads(without["latest_run_path"].read_text())


def test_jev_failure_does_not_fail_the_run(tmp_path):
    def boom(state):
        raise RuntimeError("api down")

    def boom_judge(a, b):
        raise RuntimeError("api down")

    result = asyncio.run(
        accumulate_week(**_kwargs(tmp_path, jev=True, score_relevance_fn=boom, judge_fn=boom_judge))
    )
    assert result["status"] == "ran" and result["jev_relevance"] == {}


def test_fred_absent_soft_skips(monkeypatch):
    monkeypatch.delenv("FRED_API_KEY", raising=False)
    monkeypatch.delenv("FRED_MACRO_JSON", raising=False)
    assert asyncio.run(fetch_macro()) is None


def test_live_fetch_failure_raises_and_writes_nothing(tmp_path):
    async def boom():
        raise ProviderError("yfinance down")

    kwargs = _kwargs(tmp_path)
    kwargs["fetch_bars"] = boom
    with pytest.raises(ProviderError):
        asyncio.run(accumulate_week(**kwargs))
    assert not kwargs["ledger_path"].exists()
    assert not kwargs["trust_summary_path"].exists()
    assert not kwargs["latest_run_path"].exists()


def test_corrupt_ledger_line_fails_closed(tmp_path):
    ledger = tmp_path / "trust_ledger.jsonl"
    ledger.write_text('{"week": "2026-W40"}\nnot json\n')
    with pytest.raises(ValueError, match="corrupt ledger line 2"):
        read_ledger(ledger)


def test_missing_calibration_or_grounding_fails_closed(tmp_path):
    with pytest.raises(FileNotFoundError):
        load_calibration(tmp_path / "nope.json")
    with pytest.raises(FileNotFoundError):
        load_grounding(tmp_path / "nope.json")


def test_version1_calibration_is_refused(tmp_path):
    from eve_miro.paths import REPO_ROOT

    with pytest.raises(ValueError, match="version 1"):
        load_calibration(REPO_ROOT / "storage" / "market" / "calibration_result.json")


def test_calibration_without_response_curve_fails_closed(tmp_path):
    path = tmp_path / "calibration_result_v2.json"
    path.write_text(json.dumps({"best": {"params": PARAMS.to_dict()}}))
    with pytest.raises(FileNotFoundError, match="response curve"):
        load_calibration(path)
    (tmp_path / "vol_response.json").write_text(json.dumps({"response": [[1.0, 0.01], [2.0, 0.02]]}))
    cal = load_calibration(path)
    assert cal["params"].model_version == 2 and cal["vol_response"] == ((1.0, 0.01), (2.0, 0.02))


def test_build_agents_applies_calibrated_kwargs():
    from marketsim.engine import MarketSimEngine

    eng = MarketSimEngine()
    agents = eng._build_agents(
        ["SPY"],
        10,
        123,
        {"noise": 1.0},
        {"noise": {"trade_prob": 0.9, "size": 42.0}},
    )
    noise_agents = [a for a in agents if type(a).__name__ == "NoiseTrader"]
    assert noise_agents
    assert all(a.trade_prob == 0.9 and a.size == 42.0 for a in noise_agents)


def test_build_agents_rejects_bad_kwarg():
    from marketsim.engine import MarketSimEngine

    eng = MarketSimEngine()
    with pytest.raises(EngineNotConfigured, match="agent_kwargs"):
        eng._build_agents(
            ["SPY"], 10, 123, {"noise": 1.0}, {"noise": {"nope": 1.0}}
        )


def test_build_agents_fundamental_gets_fair_value():
    from marketsim.engine import MarketSimEngine

    eng = MarketSimEngine()
    agents = eng._build_agents(
        ["SPY"],
        10,
        123,
        {"fundamental": 1.0},
        {"fundamental": {"tolerance": 0.03}},
        {"SPY": 250.0},
    )
    funds = [a for a in agents if type(a).__name__ == "FundamentalTrader"]
    assert funds
    assert all(a.fair_value == 250.0 and a.tolerance == 0.03 for a in funds)

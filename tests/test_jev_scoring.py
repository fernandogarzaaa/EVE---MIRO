"""Tests for Jev (TypeSafe) weak-signal scoring in the accumulation run.

The Jev HTTP layer is mocked; these tests cover relevance scoring shape,
judge score normalization and storage, fail-soft behavior, the
JEV_ENABLED opt-in gate. The rule that trust never ingests Jev fields is
covered end to end in test_market_accumulate.py. No network.
"""

from __future__ import annotations

import pytest

import eve_miro.core.reality.jev_scoring as jev


def _answers_for(classes, score=1.7):
    answers = {}
    for sclass in classes:
        answers[f"relevance_{sclass}"] = {
            "type": "score",
            "score": score,
            "confidence": 0.5,
            "legend": {"0": "a", "1": "b", "2": "c", "3": "d"},
        }
    return {"model": "jev-test", "answers": answers}


def _enable(monkeypatch):
    monkeypatch.setenv("JEV_ENABLED", "1")


def test_relevance_shape_and_normalization(monkeypatch):
    _enable(monkeypatch)
    monkeypatch.setattr(
        jev, "_post_decide", lambda state, questions, timeout=30: _answers_for(jev.RELEVANCE_CLASSES)
    )
    out = jev.score_scenario_relevance({"vix": 18.0, "window_days": 20, "tickers": {}})
    assert out is not None
    assert set(out) == set(jev.RELEVANCE_CLASSES)
    # 1.7 on a 0..3 scale normalizes to 0.5667
    assert out["sell_shock"] == pytest.approx(1.7 / 3)
    assert all(isinstance(v, float) and 0.0 <= v <= 1.0 for v in out.values())


def test_relevance_disabled_without_env(monkeypatch):
    monkeypatch.delenv("JEV_ENABLED", raising=False)
    called = []
    monkeypatch.setattr(
        jev, "_post_decide", lambda *a, **k: called.append(True) or {}
    )
    assert jev.score_scenario_relevance({}) is None
    assert jev.judge_alignment("sim", "realized") is None
    assert called == []


def test_relevance_fail_soft_on_api_error(monkeypatch):
    _enable(monkeypatch)

    def boom(state, questions, timeout=30):
        raise RuntimeError("network down")

    monkeypatch.setattr(jev, "_post_decide", boom)
    assert jev.score_scenario_relevance({"vix": 20.0}) is None
    assert jev.judge_alignment("sim", "realized") is None


def test_relevance_fail_soft_on_none_response(monkeypatch):
    _enable(monkeypatch)
    monkeypatch.setattr(jev, "_post_decide", lambda *a, **k: None)
    assert jev.score_scenario_relevance({"vix": 20.0}) is None


def test_judge_normalization(monkeypatch):
    _enable(monkeypatch)
    monkeypatch.setattr(
        jev,
        "_post_decide",
        lambda state, questions, timeout=30: {
            "answers": {
                "judge": {
                    "type": "score",
                    "score": 2.4,
                    "legend": {"0": "a", "1": "b", "2": "c", "3": "d"},
                }
            }
        },
    )
    assert jev.judge_alignment("sim text", "realized text") == pytest.approx(2.4 / 3)


def test_judge_unparseable_answer_is_none(monkeypatch):
    _enable(monkeypatch)
    monkeypatch.setattr(
        jev, "_post_decide", lambda *a, **k: {"answers": {"judge": {"score": "high"}}}
    )
    assert jev.judge_alignment("sim", "realized") is None


def test_build_market_state_arithmetic():
    bars = [
        {"ticker": "SPY", "close": 100.0 + i, "date": f"2026-09-{i + 1:02d}"}
        for i in range(25)
    ]
    state = jev.build_market_state(bars, 18.5, window=20)
    assert state["vix"] == 18.5
    spy = state["tickers"]["SPY"]
    assert spy["trailing_vol"] is not None and spy["trailing_vol"] > 0
    assert spy["max_drawdown"] == pytest.approx(0.0)  # monotonic rise
    # window=20 keeps the last 20 closes: 105.0 .. 124.0
    assert spy["trend"] == pytest.approx(124.0 / 105.0 - 1.0, rel=1e-3)
    text = jev.render_market_state(state)
    assert "VIX: 18.5" in text and "SPY" in text

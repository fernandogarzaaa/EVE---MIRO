"""Helpers to build market Scenarios programmatically.

The canonical scenario definitions live as YAML under experiments/market/.
This module is a thin builder for tests and ad-hoc runs; it uses the same
Scenario/Intervention models as every other engine.
"""

from __future__ import annotations

from typing import Any

from eve_miro.core.simulation.scenarios import Intervention, Scenario

SELL_SHOCK = "sell_shock"
VOLATILITY_SPIKE = "volatility_spike"
RATE_SHOCK = "rate_shock"


def market_scenario(
    name: str,
    symbols: list[str],
    *,
    simulated_hours: int = 48,
    population: int = 60,
    random_seed: int = 202411,
    origin: str = "2024-11-04T00:00:00Z",
    initial_prices: dict[str, float] | None = None,
    agent_mix: dict[str, float] | None = None,
    agent_kwargs: dict[str, dict[str, Any]] | None = None,
    interventions: list[dict[str, Any]] | None = None,
    fundamental: dict[str, float] | None = None,
) -> Scenario:
    """Build a market Scenario.

    agent_kwargs maps archetype kind ("market_maker", "momentum", "noise",
    "fundamental") to constructor kwargs, letting calibrated parameters
    flow into the engine. Empty/absent means engine defaults.
    fundamental is a ``marketsim.fundamental.FundamentalSpec`` dict; absent
    keeps the fair value constant.
    """
    return Scenario(
        name=name,
        type="market",
        initial_world={"source": "world_state", "timestamp": origin, "region": "global"},
        duration={"simulated_hours": simulated_hours},
        agents={"population": population},
        conditions={
            "symbols": symbols,
            "initial_prices": initial_prices or {},
            "agent_mix": agent_mix or {},
            "agent_kwargs": agent_kwargs or {},
            **({"fundamental": dict(fundamental)} if fundamental else {}),
        },
        interventions=[Intervention.model_validate(i) for i in (interventions or [])],
        random_seed=random_seed,
        information_cutoff=origin,
        disclaimer=(
            "SIMULATED. Agent-based scenario projections under stated assumptions, "
            "not a forecast of market prices."
        ),
    )

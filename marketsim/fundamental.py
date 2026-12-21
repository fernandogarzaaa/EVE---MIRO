"""Exogenous fundamental-value process for the market simulator.

Version 1 of the simulator anchored every fundamental trader to the
initial price for the whole run. The price then bounced inside a fixed
band around that anchor: daily returns looked plausible, but multi-day
quantities (drawdown depth, the 20-day return distribution) were pinned.
The walk-forward backtest showed the consequence (see
``docs/market-skill.md``): under-dispersed forecasts that lose to a
naive climatological reference.

Here the fair value follows a geometric random walk with stochastic
volatility, the standard assumption in the agent-based market
literature (ABIDES value agents observe a noisy mean-reverting or
random-walk fundamental; Chiarella-Iori chartist/fundamentalist models
use a random-walk fundamental):

    log F[h+1] = log F[h] + (sigma_day / sqrt(steps_per_day)) * s[d] * z[h]

``s[d]`` is a daily volatility multiplier whose log follows a stationary
AR(1), which gives volatility clustering and, across ensemble members,
dispersion in the realized-volatility level. It is normalized so that
E[s^2] = 1: ``sigma_day`` stays the unconditional daily volatility of
the fundamental.

Grounding: ``vol_scale`` multiplies ``sigma_day``. The backtest and the
weekly job set it from OBSERVED trailing volatility at the information
cutoff, which is the only channel through which current market state
enters the simulated dynamics.

Pure standard library, seed-deterministic.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from random import Random


@dataclass(frozen=True)
class FundamentalSpec:
    """Parameters of the fundamental process. vol_daily=0 disables it."""

    vol_daily: float = 0.0  # unconditional daily log-return std of F
    vol_persist: float = 0.0  # AR(1) coefficient of daily log-vol, in [0, 1)
    volvol: float = 0.0  # innovation std of daily log-vol
    vol_scale: float = 1.0  # grounding multiplier on vol_daily

    def __post_init__(self) -> None:
        if self.vol_daily < 0 or not math.isfinite(self.vol_daily):
            raise ValueError(f"vol_daily must be finite and >= 0, got {self.vol_daily}")
        if not (0.0 <= self.vol_persist < 1.0):
            raise ValueError(f"vol_persist must be in [0, 1), got {self.vol_persist}")
        if self.volvol < 0 or not math.isfinite(self.volvol):
            raise ValueError(f"volvol must be finite and >= 0, got {self.volvol}")
        if self.vol_scale <= 0 or not math.isfinite(self.vol_scale):
            raise ValueError(f"vol_scale must be finite and > 0, got {self.vol_scale}")

    @property
    def active(self) -> bool:
        return self.vol_daily > 1e-9

    def scaled(self, vol_scale: float) -> "FundamentalSpec":
        return FundamentalSpec(self.vol_daily, self.vol_persist, self.volvol, vol_scale)

    def to_dict(self) -> dict[str, float]:
        return {
            "vol_daily": self.vol_daily,
            "vol_persist": self.vol_persist,
            "volvol": self.volvol,
            "vol_scale": self.vol_scale,
        }

    @classmethod
    def from_dict(cls, d: dict[str, float] | None) -> "FundamentalSpec":
        d = dict(d or {})
        return cls(
            vol_daily=float(d.get("vol_daily", 0.0)),
            vol_persist=float(d.get("vol_persist", 0.0)),
            volvol=float(d.get("volvol", 0.0)),
            vol_scale=float(d.get("vol_scale", 1.0)),
        )


def log_increments(
    spec: FundamentalSpec,
    *,
    hours: int,
    seed: int,
    steps_per_day: int = 24,
) -> list[float]:
    """Hourly log increments of the fundamental. Zeros when inactive."""
    if hours < 0:
        raise ValueError(f"hours must be >= 0, got {hours}")
    if steps_per_day <= 0:
        raise ValueError(f"steps_per_day must be positive, got {steps_per_day}")
    if not spec.active:
        return [0.0] * hours
    # Distinct stream from the agents' seeds (which are seed + small ints).
    rng = Random((seed * 1_000_003) ^ 0xF00DFACE)
    sigma_h = spec.vol_daily * spec.vol_scale / math.sqrt(steps_per_day)
    phi, nu = spec.vol_persist, spec.volvol
    var_x = (nu * nu) / (1.0 - phi * phi) if nu > 0 else 0.0
    x = rng.gauss(0.0, math.sqrt(var_x)) if var_x > 0 else 0.0
    out: list[float] = []
    mult = 1.0
    for h in range(hours):
        if h % steps_per_day == 0:
            if h > 0 and nu > 0:
                x = phi * x + rng.gauss(0.0, nu)
            # E[exp(2x - 2 var_x)] = 1 for x ~ N(0, var_x).
            mult = math.exp(x - var_x)
        out.append(sigma_h * mult * rng.gauss(0.0, 1.0))
    return out

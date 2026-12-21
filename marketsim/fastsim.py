"""Fast single-instrument market core: agents against one limit order book.

Same archetypes and order book as ``MarketSimEngine``, without the
WorldState / per-agent action / trace overhead, so that hundreds of
ensemble members and thousands of calibration evaluations are feasible.
It adds what the calibration runner lacked: the stochastic fundamental
(``marketsim.fundamental``) and the three shock interventions, so that
baseline and shock scenarios run through one stepping loop.

Simulation is in normalized units (initial price 100 by default). Use
the returned log returns to apply a path to an observed price; nothing
here depends on the price level.

Mid when the book has no two-sided quote: the hour's volume-weighted
trade price if anything printed, else the previous mid. This is the
same rule ``MarketSimEngine.step`` uses.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any, Sequence

from marketsim.agents import MarketMaker, MarketView, TraderAgent
from marketsim.fundamental import FundamentalSpec, log_increments
from marketsim.orderbook import LimitOrderBook, Order, Side, Trade


@dataclass
class FastPath:
    """One simulated path. ``mids[0]`` is the initial price."""

    mids: list[float]
    fair_values: list[float]
    volumes: list[float] = field(default_factory=list)

    def daily_closes(self, steps_per_day: int = 24, skip_days: int = 0) -> list[float]:
        """Mid at the end of each simulated day, after ``skip_days``."""
        closes = [
            self.mids[i]
            for i in range(steps_per_day, len(self.mids), steps_per_day)
        ]
        return closes[skip_days:]


@dataclass(frozen=True)
class Shock:
    """A shock intervention in fast-core terms (hours from origin)."""

    kind: str  # sell_shock | volatility_spike | rate_shock
    hour: int
    quantity: float = 0.0
    duration_hours: int = 1
    multiplier: float = 1.0
    fair_value_pct_change: float = 0.0

    @classmethod
    def from_intervention(cls, raw: dict[str, Any]) -> "Shock | None":
        """Parse a scenario intervention dict (``timestamp: "+6h"``)."""
        kind = str(raw.get("type", ""))
        if kind not in {"sell_shock", "volatility_spike", "rate_shock"}:
            return None
        ts = str(raw.get("timestamp", "")).strip().lower()
        if not (ts.startswith("+") and ts.endswith("h")):
            raise ValueError(
                f"fast core needs relative-hour timestamps like '+6h', got {ts!r}"
            )
        try:
            hour = int(float(ts[1:-1]))
        except ValueError as exc:
            raise ValueError(f"bad intervention timestamp {ts!r}") from exc
        extra = dict(raw.get("extra") or {})
        return cls(
            kind=kind,
            hour=hour,
            quantity=float(extra.get("quantity", 1000.0)),
            duration_hours=max(int(extra.get("duration_hours", 12 if kind == "volatility_spike" else 1)), 1),
            multiplier=float(extra.get("multiplier", 3.0)),
            fair_value_pct_change=float(extra.get("fair_value_pct_change", 0.0)),
        )


def simulate_path(
    agents: Sequence[TraderAgent],
    *,
    hours: int,
    seed: int,
    initial_price: float = 100.0,
    fundamental: FundamentalSpec | None = None,
    shocks: Sequence[Shock] = (),
    steps_per_day: int = 24,
    symbol: str = "ACME",
) -> FastPath:
    """Run ``hours`` hourly steps and return mids and fair values.

    ``agents`` are freshly built archetypes for ``symbol`` (they carry
    their own seeded RNGs). Fail closed on bad input.
    """
    if hours <= 0:
        raise ValueError(f"hours must be positive, got {hours}")
    if initial_price <= 0:
        raise ValueError(f"initial_price must be positive, got {initial_price}")
    if not agents:
        raise ValueError("simulate_path needs at least one agent")

    spec = fundamental or FundamentalSpec()
    incs = log_increments(spec, hours=hours, seed=seed, steps_per_day=steps_per_day)

    book = LimitOrderBook(symbol)
    book.add(
        Order(order_id="bootstrap-bid", agent_id="bootstrap", symbol=symbol,
              side=Side.BID, quantity=1000.0, price=round(initial_price * 0.999, 4)),
        step=-1,
    )
    book.add(
        Order(order_id="bootstrap-ask", agent_id="bootstrap", symbol=symbol,
              side=Side.ASK, quantity=1000.0, price=round(initial_price * 1.001, 4)),
        step=-1,
    )
    by_id = {a.agent_id: a for a in agents}
    shocks_by_hour: dict[int, list[Shock]] = {}
    for s in shocks:
        shocks_by_hour.setdefault(s.hour, []).append(s)

    mids = [initial_price]
    fair = initial_price
    fairs = [fair]
    volumes: list[float] = []
    vol_mult = 1.0
    vol_until = -1
    sell_qty = 0.0
    sell_until = -1

    def fill(trades: list[Trade]) -> None:
        for tr in trades:
            buyer = by_id.get(tr.buyer_id)
            seller = by_id.get(tr.seller_id)
            if buyer is not None:
                buyer.on_fill(Side.BID, tr.quantity)
            if seller is not None:
                seller.on_fill(Side.ASK, tr.quantity)

    for hour in range(hours):
        hour_trades: list[Trade] = []
        for s in shocks_by_hour.get(hour, ()):
            if s.kind == "sell_shock" and s.quantity > 0:
                if s.duration_hours == 1:
                    tr = book.add(
                        Order(order_id=f"shock-{hour}", agent_id="shock", symbol=symbol,
                              side=Side.ASK, quantity=s.quantity, price=None),
                        step=hour,
                    )
                    fill(tr)
                    hour_trades.extend(tr)
                else:
                    sell_qty = s.quantity / s.duration_hours
                    sell_until = hour + s.duration_hours
            elif s.kind == "volatility_spike" and s.multiplier > 0:
                vol_mult = s.multiplier
                vol_until = hour + s.duration_hours
            elif s.kind == "rate_shock":
                fair *= 1.0 + s.fair_value_pct_change
        spike = vol_mult if hour < vol_until else 1.0
        # A volatility spike is faster information arrival as well as
        # heavier uninformed flow: the fundamental moves faster too.
        fair *= math.exp(incs[hour] * spike)
        pressure = hour < sell_until
        if pressure:
            tr = book.add(
                Order(order_id=f"liquidator-{hour}", agent_id="liquidator", symbol=symbol,
                      side=Side.ASK, quantity=sell_qty, price=None),
                step=hour,
            )
            fill(tr)
            hour_trades.extend(tr)
        flow_shock = -1.0 if pressure else 0.0

        for agent in agents:
            if isinstance(agent, MarketMaker):
                book.cancel_agent_orders(agent.agent_id)
            quote = book.quote()
            mid = quote.mid if quote.mid is not None else mids[-1]
            view = MarketView(
                symbol=symbol,
                mid=mid,
                spread=quote.spread,
                mid_history=mids,
                inventory=agent.inventory,
                fair_value=fair,
                step=hour,
                vol_multiplier=spike,
                flow_shock=flow_shock,
            )
            for order in agent.decide(view):
                tr = book.add(order, step=hour)
                fill(tr)
                hour_trades.extend(tr)

        quote = book.quote()
        if quote.mid is not None:
            mid = quote.mid
        elif hour_trades:
            qty = sum(t.quantity for t in hour_trades)
            mid = sum(t.price * t.quantity for t in hour_trades) / qty
        else:
            mid = mids[-1]
        if not (mid > 0 and math.isfinite(mid)):
            raise RuntimeError(f"fast core produced a non-positive mid at hour {hour}")
        mids.append(mid)
        fairs.append(fair)
        volumes.append(sum(t.quantity for t in hour_trades))
        # The book keeps every print; drop them so long runs stay O(1) in memory.
        book.trades.clear()
    return FastPath(mids=mids, fair_values=fairs, volumes=volumes)

"""EVE-MIRO as an MCP server: simulate a question, read the trust board.

Three tools, all read-only with respect to the repository:

- ``simulate``: a range for a question in one domain right now, next to
  the naive references, with the simulator's trust label.
- ``trust_board``: every domain's verification result and the list of
  simulations that are not verified.
- ``list_domains``: what can be asked and with which arguments.

The server never returns a range without its trust label, and never
returns a single-number prediction. Start it with ``eve-miro-mcp`` or
``python -m eve_miro.mcp_server`` (stdio transport).

Needs the optional ``mcp`` dependency: ``pip install "eve-miro[plugin]"``.
"""

from __future__ import annotations

import json
from typing import Any

from eve_miro.domains.registry import VERIFICATION_DIR, build_board
from eve_miro.domains.simulate import SIMULATORS

SERVER_NAME = "eve-miro"

DOMAIN_HELP: dict[str, dict[str, Any]] = {
    "seismic": {
        "question": "How many earthquakes at or above the catalogue threshold in the next days, and how large is the biggest?",
        "series": ["philippines", "japan", "chile", "indonesia_sumatra_java", "new_zealand", "california"],
        "what_if": "mainshock_magnitude: a hypothetical mainshock just now (conditional run)",
    },
    "weather": {
        "question": "Peak wind and total rainfall tomorrow and in three days.",
        "series": ["manila", "tuguegarao", "tacloban", "cebu", "davao", "naha"],
        "what_if": None,
    },
    "epidemic": {
        "question": "Influenza-like illness (percent of outpatient visits) 1, 2 and 4 weeks ahead, United States.",
        "series": ["nat"] + [f"hhs{i}" for i in range(1, 11)],
        "what_if": None,
    },
    "market": {
        "question": "Volatility and worst drawdown of a US stock or index fund over the next 20 trading days.",
        "series": "any ticker with two years of daily history, e.g. SPY, QQQ, AAPL",
        "what_if": "market_scenario: a shock template id such as sell_shock_001 (conditional run)",
    },
}


def run_simulate(
    domain: str,
    series: str | None = None,
    mainshock_magnitude: float | None = None,
    market_scenario: str | None = None,
    days: float | None = None,
) -> dict[str, Any]:
    """Dispatch to a domain simulator. Errors come back as a dict, not a crash."""
    if domain not in SIMULATORS:
        return {"error": f"unknown domain {domain!r}", "domains": sorted(SIMULATORS)}
    kwargs: dict[str, Any] = {}
    if domain == "seismic":
        if series:
            kwargs["region"] = series
        if mainshock_magnitude is not None:
            kwargs["mainshock"] = mainshock_magnitude
        if days is not None:
            kwargs["days"] = days
    elif domain == "weather":
        if series:
            kwargs["location"] = series
    elif domain == "epidemic":
        if series:
            kwargs["region"] = series
    elif domain == "market":
        if series:
            kwargs["ticker"] = series
        if market_scenario:
            kwargs["scenario"] = market_scenario
    try:
        return SIMULATORS[domain](**kwargs)
    except Exception as exc:  # the host needs a message, not a dead server
        return {"error": f"{type(exc).__name__}: {exc}", "domain": domain}


def run_trust_board() -> dict[str, Any]:
    path = VERIFICATION_DIR / "board.json"
    if path.is_file():
        return json.loads(path.read_text(encoding="utf-8"))
    return build_board()


def run_list_domains() -> dict[str, Any]:
    return {
        "domains": DOMAIN_HELP,
        "note": (
            "Every answer is a range with a track record, never a single prediction. "
            "Politics and the typhoon evacuation swarm are not verified and are not offered here."
        ),
    }


def build_server() -> Any:
    """Create the MCP server. Imports the SDK lazily so the package works without it."""
    try:
        from mcp.server import MCPServer as Server  # mcp >= 2
    except ImportError:
        try:
            from mcp.server.fastmcp import FastMCP as Server  # mcp 1.x
        except ImportError as exc:
            raise RuntimeError(
                'the MCP server needs the optional dependency: pip install "eve-miro[plugin]"'
            ) from exc
    server = Server(SERVER_NAME)

    @server.tool()
    def simulate(
        domain: str,
        series: str | None = None,
        mainshock_magnitude: float | None = None,
        market_scenario: str | None = None,
        days: float | None = None,
    ) -> dict[str, Any]:
        """Simulate one domain forward from now and return ranges, not a prediction.

        domain: seismic, weather, epidemic or market. series: a region,
        location or ticker (see list_domains). mainshock_magnitude
        (seismic) and market_scenario (market) make the run conditional:
        "if this happens", which says nothing about how likely it is.
        The answer holds the simulator's 10/50/90th percentiles per
        target, the same from naive references, and the trust label the
        simulator earned against observed outcomes. Report the label
        with the numbers; when it is not USE, say so plainly.
        """
        return run_simulate(domain, series, mainshock_magnitude, market_scenario, days)

    @server.tool()
    def trust_board() -> dict[str, Any]:
        """Verification results for every domain, and which simulations are unverified."""
        return run_trust_board()

    @server.tool()
    def list_domains() -> dict[str, Any]:
        """What can be simulated, for which regions, locations or tickers."""
        return run_list_domains()

    return server


def main() -> int:
    build_server().run()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

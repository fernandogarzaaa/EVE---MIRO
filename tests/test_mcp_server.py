"""MCP server front end: dispatch and error handling. No SDK or network needed."""

from __future__ import annotations

import json

import pytest

from eve_miro import mcp_server


def test_unknown_domain_is_an_error_document_not_an_exception():
    out = mcp_server.run_simulate("atlantis")
    assert "unknown domain" in out["error"]
    assert set(out["domains"]) == {"seismic", "weather", "epidemic", "market"}


def test_domain_errors_are_reported_not_raised():
    out = mcp_server.run_simulate("seismic", series="atlantis")
    assert out["error"].startswith("ValueError") and out["domain"] == "seismic"


def test_arguments_are_routed_to_the_right_simulator(monkeypatch):
    seen = {}

    def fake(name):
        def run(**kwargs):
            seen[name] = kwargs
            return {"domain": name}

        return run

    monkeypatch.setattr(mcp_server, "SIMULATORS", {n: fake(n) for n in ("seismic", "weather", "epidemic", "market")})
    mcp_server.run_simulate("seismic", "japan", mainshock_magnitude=7.1, days=3)
    mcp_server.run_simulate("weather", "cebu", mainshock_magnitude=7.1)
    mcp_server.run_simulate("epidemic", "hhs4")
    mcp_server.run_simulate("market", "QQQ", market_scenario="sell_shock_001")
    assert seen["seismic"] == {"region": "japan", "mainshock": 7.1, "days": 3}
    assert seen["weather"] == {"location": "cebu"}  # a mainshock means nothing to the weather
    assert seen["epidemic"] == {"region": "hhs4"}
    assert seen["market"] == {"ticker": "QQQ", "scenario": "sell_shock_001"}


def test_list_domains_matches_the_simulators_and_names_the_unverified():
    doc = mcp_server.run_list_domains()
    assert set(doc["domains"]) == set(mcp_server.SIMULATORS)
    assert "not verified" in doc["note"]


def test_trust_board_reads_the_written_board(tmp_path, monkeypatch):
    monkeypatch.setattr(mcp_server, "VERIFICATION_DIR", tmp_path)
    (tmp_path / "board.json").write_text(json.dumps({"verified": [], "marker": 1}))
    assert mcp_server.run_trust_board()["marker"] == 1


def test_plugin_manifest_points_at_the_launcher():
    from eve_miro.paths import REPO_ROOT

    manifest = json.loads((REPO_ROOT / ".claude-plugin" / "plugin.json").read_text())
    server = manifest["mcpServers"]["eve-miro"]
    assert server["args"] == ["${CLAUDE_PLUGIN_ROOT}/scripts/mcp_launch.py"]
    assert (REPO_ROOT / "scripts" / "mcp_launch.py").is_file()
    market = json.loads((REPO_ROOT / ".claude-plugin" / "marketplace.json").read_text())
    assert market["plugins"][0]["name"] == manifest["name"]


def test_server_builds_when_the_sdk_is_installed():
    pytest.importorskip("mcp")
    assert mcp_server.build_server() is not None

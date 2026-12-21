"""FastAPI entrypoint.

Run: uvicorn eve_miro.api.main:app --reload --port 8000
The layout folder apps/api is a pointer; this module is the real app.
"""

from __future__ import annotations

import json
import os
from datetime import timedelta
from pathlib import Path
from typing import Any
from uuid import uuid4

from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field

from eve_miro import __version__
from eve_miro.api.metrics_prom import inc_eval, inc_ingest, inc_sim_run
from eve_miro.api.routes_extra import resolve_simulation_engine, router as extra_router
from eve_miro.api import state as app_state
from eve_miro.api.state import WorldRecord
from eve_miro.config import PROVIDER_INTERVALS
from eve_miro.core.evaluation.reality_check import reality_check, reliability_from_freshness
from eve_miro.core.experience.engine import get_experience_engine
from eve_miro.core.simulation.orchestration import run_scenario
from eve_miro.core.simulation.scenarios import load_scenario
from eve_miro.core.world.events import ProvenanceKind, WorldEvent
from eve_miro.core.world.projector import project_world_state
from eve_miro.core.world.state import Population
from eve_miro.core.world.temporal import as_utc, iso, utcnow
from eve_miro.errors import EngineNotConfigured, FutureLeakageError, ProvenanceError, ReplayError
from eve_miro.providers.protocol import TimeWindow
from eve_miro.providers.common import fixture_mode
from eve_miro.providers.registry import all_providers
from eve_miro.worker.loop import ingest_from_providers, provider_cadence

STATIC = Path(__file__).resolve().parent / "static"
DASHBOARD = Path(__file__).resolve().parents[3] / "apps" / "dashboard"

app = FastAPI(
    title="EVE-MIRO",
    version=__version__,
    description="Reality-grounded experiential simulation. Provenance kinds are never mixed.",
)
# The API has no auth, so browsers may only call it from loopback origins
# (the dashboard is served same-origin by this app). Wildcard + credentials
# used to reflect ANY Origin, letting every web page drive the API and read
# its responses. Extra origins: EVE_MIRO_CORS_ORIGINS="https://a,https://b".
_CORS_EXTRA = [o.strip() for o in os.environ.get("EVE_MIRO_CORS_ORIGINS", "").split(",") if o.strip()]
app.add_middleware(
    CORSMiddleware,
    allow_origins=_CORS_EXTRA,
    allow_origin_regex=r"^https?://(localhost|127\.0\.0\.1|\[::1\])(:\d+)?$",
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)
app.include_router(extra_router)

if STATIC.exists():
    app.mount("/static", StaticFiles(directory=str(STATIC)), name="static")


@app.exception_handler(ProvenanceError)
async def _prov(_req, exc: ProvenanceError):
    return JSONResponse(status_code=400, content={"error": "provenance", "detail": str(exc)})


@app.exception_handler(FutureLeakageError)
async def _leak(_req, exc: FutureLeakageError):
    return JSONResponse(status_code=400, content={"error": "future_leakage", "detail": str(exc)})


@app.exception_handler(ReplayError)
async def _replay(_req, exc: ReplayError):
    return JSONResponse(status_code=400, content={"error": "replay", "detail": str(exc)})


@app.exception_handler(EngineNotConfigured)
async def _engine(_req, exc: EngineNotConfigured):
    return JSONResponse(status_code=503, content={"error": "engine_not_configured", "detail": str(exc)})


class CreateWorldBody(BaseModel):
    id: str | None = None
    region: str = "philippines"
    information_cutoff: str | None = None
    label: str = ""


class IngestBody(BaseModel):
    events: list[dict[str, Any]] | None = None
    providers: list[str] | None = None
    window: dict[str, str] | None = None
    channel: ProvenanceKind = ProvenanceKind.OBSERVED
    use_fixtures: bool = True


class CreateSimBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    world_id: str
    scenario: str | None = "typhoon_manila_001"
    population: int | None = Field(default=None, ge=1, le=10_000)
    seed: int | None = None


class EvaluateBody(BaseModel):
    world_id: str
    simulation_id: str
    metric_name: str = "wind_speed_10m"
    predicted: list[float] | None = None
    observed: list[float] | None = None


def _world_or_404(world_id: str) -> WorldRecord:
    if world_id not in app_state.STATE.worlds:
        raise HTTPException(404, f"world {world_id} not found")
    return app_state.STATE.worlds[world_id]


@app.get("/health")
async def health():
    providers = {}
    for name, p in all_providers().items():
        h = await p.health()
        providers[name] = h.model_dump(mode="json")
        providers[name]["interval"] = str(PROVIDER_INTERVALS.get(name, ""))
    return {
        "status": "ok",
        "version": __version__,
        "providers": providers,
        "cadence": provider_cadence(),
        "store": type(app_state.STATE.store).__name__,
    }


@app.get("/reliability")
async def reliability(world_id: str | None = None):
    now = utcnow()
    freshness: dict[str, dict[str, Any]] = {}
    events = []
    if world_id and world_id in app_state.STATE.worlds:
        events = app_state.STATE.store.list(world_id)
    by_src: dict[str, list] = {}
    for e in events:
        by_src.setdefault(e.source.provider, []).append(e)
    for name in list(all_providers()):
        rows = by_src.get(name, [])
        last = max((e.temporal.effective_time for e in rows), default=None)
        age = (now - last).total_seconds() if last else None
        prov = all_providers()[name]
        health = await prov.health()
        freshness[name] = {
            "event_count": len(rows),
            "last_effective_time": iso(last) if last else None,
            "age_seconds": age,
            "complete": len(rows) > 0,
            "completeness": 1.0 if rows else 0.0,
            "available": bool(health.available),
            "interval_seconds": PROVIDER_INTERVALS.get(name, timedelta(hours=24)).total_seconds(),
        }
    report = reliability_from_freshness(freshness)
    payload = report.model_dump(mode="json")
    payload["simulation_calibration"] = [
        {
            "id": e.id,
            "world_id": e.world_id,
            "simulation_id": e.simulation_id,
            "metric_name": e.metric_name,
            "mae": e.mae,
            "rmse": e.rmse,
            "n": e.calibration.n,
            "reliability_note": e.calibration.reliability_note,
            "domain_trusted": e.domain_trusted,
            "predicted_kind": e.predicted_kind.value if hasattr(e.predicted_kind, "value") else e.predicted_kind,
            "observed_kind": e.observed_kind.value if hasattr(e.observed_kind, "value") else e.observed_kind,
        }
        for e in app_state.STATE.evaluations.values()
        if (not world_id or e.world_id == world_id)
    ]
    return payload


@app.post("/worlds")
async def create_world(body: CreateWorldBody):
    wid = body.id or f"world_{uuid4().hex[:10]}"
    if wid in app_state.STATE.worlds:
        raise HTTPException(status_code=409, detail=f"world already exists: {wid}")
    rec = WorldRecord(
        id=wid,
        created_at=utcnow(),
        region=body.region,
        information_cutoff=as_utc(body.information_cutoff) if body.information_cutoff else None,
        label=body.label,
    )
    app_state.STATE.worlds[wid] = rec
    return {"id": wid, "region": rec.region, "information_cutoff": iso(rec.information_cutoff) if rec.information_cutoff else None}


@app.post("/worlds/{world_id}/ingest")
async def ingest(world_id: str, body: IngestBody):
    rec = _world_or_404(world_id)
    accepted: list[WorldEvent] = []
    cutoff = rec.information_cutoff
    if body.events:
        events = [WorldEvent.model_validate(e) for e in body.events]
        accepted.extend(
            app_state.STATE.store.append_many(world_id, events, channel=body.channel, information_cutoff=cutoff)
        )
    if body.providers:
        window_raw = body.window or {
            "start": "2024-11-01T00:00:00Z",
            "end": "2024-11-03T23:00:00Z",
        }
        window = TimeWindow(start=window_raw["start"], end=window_raw["end"], region=rec.region)
        try:
            with fixture_mode(body.use_fixtures):
                accepted.extend(
                    await ingest_from_providers(
                        app_state.STATE.store,
                        world_id,
                        body.providers,
                        window,
                        channel=body.channel,
                        information_cutoff=cutoff,
                    )
                )
        except KeyError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
    kinds = sorted({e.kind.value for e in accepted})
    inc_ingest(len(accepted))
    return {
        "ingested": len(accepted),
        "ids": [e.id for e in accepted[:50]],
        "kinds": kinds,
        "note": "Provenance kinds are never mixed. Simulated data cannot be ingested as observed.",
    }


@app.post("/worlds/{world_id}/snapshot")
async def snapshot(world_id: str, at: str | None = None):
    rec = _world_or_404(world_id)
    when = as_utc(at) if at else utcnow()
    cutoff = rec.information_cutoff or when
    events = app_state.STATE.store.list(world_id)
    state = project_world_state(world_id, events, at=when, information_cutoff=cutoff, reject_leaks=False)
    return state.model_dump(mode="json")


@app.get("/worlds/{world_id}/state")
async def get_state(world_id: str, at: str | None = None):
    return await snapshot(world_id, at=at)


@app.get("/worlds/{world_id}/events")
async def list_events(world_id: str):
    _world_or_404(world_id)
    events = app_state.STATE.store.list(world_id)
    return {
        "n": len(events),
        "events": [
            {
                "id": e.id,
                "source": e.source.model_dump(),
                "event_type": e.event_type,
                "observed_at": iso(e.observed_at),
                "kind": e.kind.value,
                "freshness": iso(e.temporal.effective_time),
                "payload_keys": list(e.payload.keys()),
                "location": (
                    {"lat": e.location.lat, "lon": e.location.lon} if e.location else None
                ),
            }
            for e in events
        ],
    }


@app.post("/simulations")
async def create_sim(body: CreateSimBody):
    rec = _world_or_404(body.world_id)
    scenario = None
    if body.scenario:
        if "/" in body.scenario or chr(92) in body.scenario or ".." in body.scenario or ":" in body.scenario:
            raise HTTPException(status_code=400, detail="scenario must be a bundled or stored scenario identifier")
        stored = app_state.STATE.scenarios.get(body.scenario)
        from eve_miro.core.simulation.scenarios import Scenario

        if isinstance(stored, dict) and isinstance(stored.get("scenario"), Scenario):
            scenario = stored["scenario"]
        else:
            try:
                scenario = load_scenario(name=body.scenario)
            except (FileNotFoundError, ValueError) as exc:
                raise HTTPException(status_code=404, detail=f"scenario not found: {body.scenario}") from exc
    if scenario and body.population:
        scenario.agents["population"] = body.population
    if scenario and body.seed is not None:
        scenario.random_seed = body.seed
    cutoff = rec.information_cutoff or (scenario.cutoff if scenario else utcnow())
    events = app_state.STATE.store.list(body.world_id)
    world = project_world_state(body.world_id, events, at=cutoff, information_cutoff=cutoff)
    n = body.population or (scenario.population if scenario else 200)
    engine = resolve_simulation_engine(scenario)
    sim = await engine.initialize(world, Population(synthetic_n=n))
    app_state.STATE.simulations[sim.id] = sim
    app_state.STATE.scenarios[sim.id] = {"engine": engine, "scenario": scenario}
    return {
        "id": sim.id,
        "status": sim.status,
        "population_n": sim.population_n,
        "hours": sim.hours,
        "information_cutoff": iso(sim.information_cutoff),
        "provenance_kind": sim.provenance_kind.value,
        "disclaimer": sim.disclaimer,
    }


@app.get("/simulations/{sim_id}")
async def get_sim(sim_id: str):
    sim = app_state.STATE.simulations.get(sim_id)
    if not sim:
        raise HTTPException(404, "simulation not found")
    return sim.model_dump(mode="json", exclude={"personas", "steps"}) | {
        "steps_n": len(sim.steps),
        "personas_n": len(sim.personas),
    }


@app.post("/simulations/{sim_id}/run")
async def run_sim(sim_id: str):
    sim = app_state.STATE.simulations.get(sim_id)
    if not sim:
        raise HTTPException(404, "simulation not found")
    pack = app_state.STATE.scenarios.get(sim_id) or {}
    engine = pack.get("engine") or resolve_simulation_engine()
    until = sim.origin + timedelta(hours=sim.hours)
    result = await engine.run(sim, until)
    app_state.STATE.results[sim_id] = result
    # experiences
    from eve_miro.core.experience.candidates import Trajectory

    exp_engine = get_experience_engine()
    traj = Trajectory(simulation_id=sim.id, actions=result.traces, predicted_series=result.predicted_series)
    for cand in await exp_engine.observe(traj):
        val = await exp_engine.validate(cand)
        app_state.STATE.experiences[val.id] = val
    # auto reality-check against observed weather in the world if present
    events = app_state.STATE.store.list(sim.world_id, kinds=[ProvenanceKind.OBSERVED])
    obs_w = []
    obs_t = []
    for e in events:
        if e.event_type.startswith("weather") and e.payload.get("wind_speed_10m") is not None:
            obs_t.append(iso(e.temporal.effective_time))
            obs_w.append(float(e.payload["wind_speed_10m"]))
    pred = result.predicted_series.get("wind_speed_10m") or []
    ev = reality_check(
        world_id=sim.world_id,
        simulation_id=sim.id,
        predicted=pred,
        observed=obs_w,
        pred_times=result.predicted_times,
        obs_times=obs_t,
        metric_name="wind_speed_10m",
    )
    app_state.STATE.evaluations[ev.id] = ev
    result.summary["evaluation_id"] = ev.id
    inc_sim_run()
    inc_eval()
    return {
        "id": sim.id,
        "status": sim.status,
        "summary": result.summary,
        "evaluation_id": ev.id,
        "provenance_kind": "simulated",
    }


@app.post("/simulations/{sim_id}/pause")
async def pause_sim(sim_id: str):
    sim = app_state.STATE.simulations.get(sim_id)
    if not sim:
        raise HTTPException(404, "simulation not found")
    sim.status = "paused"
    return {"id": sim_id, "status": sim.status}


@app.post("/simulations/{sim_id}/resume")
async def resume_sim(sim_id: str):
    sim = app_state.STATE.simulations.get(sim_id)
    if not sim:
        raise HTTPException(404, "simulation not found")
    sim.status = "running"
    return {"id": sim_id, "status": sim.status}


@app.get("/simulations/{sim_id}/actions")
async def sim_actions(sim_id: str, limit: int = 200):
    result = app_state.STATE.results.get(sim_id)
    if not result:
        raise HTTPException(404, "run the simulation first")
    return {"n": len(result.traces), "actions": result.traces[:limit], "kind": "simulated"}


@app.get("/simulations/{sim_id}/outcomes")
async def sim_outcomes(sim_id: str):
    result = app_state.STATE.results.get(sim_id)
    if not result:
        raise HTTPException(404, "run the simulation first")
    return {"summary": result.summary, "predicted_series": result.predicted_series, "kind": "simulated"}


@app.get("/experiences")
async def list_exp():
    return {
        "n": len(app_state.STATE.experiences),
        "experiences": [e.model_dump(mode="json") for e in app_state.STATE.experiences.values()],
    }


@app.get("/experiences/{exp_id}")
async def get_exp(exp_id: str):
    e = app_state.STATE.experiences.get(exp_id)
    if not e:
        raise HTTPException(404, "experience not found")
    return e.model_dump(mode="json")


@app.post("/experiences/{exp_id}/validate")
async def validate_exp(exp_id: str):
    e = app_state.STATE.experiences.get(exp_id)
    if not e:
        raise HTTPException(404, "experience not found")
    engine = get_experience_engine()
    val = await engine.validate(e.candidate)
    app_state.STATE.experiences[val.id] = val
    return val.model_dump(mode="json")


@app.post("/scenarios")
async def post_scenario(payload: dict[str, Any]):
    name = str(payload.get("name") or f"scenario_{uuid4().hex[:8]}").strip()
    if not name or "/" in name or chr(92) in name or ".." in name or ":" in name:
        raise HTTPException(status_code=400, detail="scenario name must be a simple identifier")
    if name in app_state.STATE.scenarios:
        raise HTTPException(status_code=409, detail=f"scenario already exists: {name}")
    from eve_miro.core.simulation.scenarios import Scenario

    definition = {**payload, "name": name}
    try:
        scenario = Scenario.model_validate(definition)
    except Exception as exc:
        raise HTTPException(status_code=422, detail=f"invalid scenario definition: {exc}") from exc
    app_state.STATE.scenarios[name] = {"scenario": scenario, "definition": definition}
    return {"id": name, "stored": True}


@app.post("/scenarios/{scenario_id}/simulate")
async def simulate_scenario(scenario_id: str, world_id: str | None = None):
    from eve_miro.core.simulation.scenarios import Scenario

    stored = app_state.STATE.scenarios.get(scenario_id)
    if isinstance(stored, dict) and isinstance(stored.get("scenario"), Scenario):
        scenario = stored["scenario"]
    else:
        if not scenario_id or "/" in scenario_id or chr(92) in scenario_id or ".." in scenario_id or ":" in scenario_id:
            raise HTTPException(status_code=400, detail="scenario_id must be a bundled or stored scenario identifier")
        try:
            scenario = load_scenario(name=scenario_id)
        except (FileNotFoundError, ValueError) as exc:
            raise HTTPException(status_code=404, detail=f"scenario not found: {scenario_id}") from exc
    wid = world_id or next(iter(app_state.STATE.worlds), None)
    if not wid:
        rec = WorldRecord(id=f"world_{uuid4().hex[:10]}", created_at=utcnow(), information_cutoff=scenario.cutoff)
        app_state.STATE.worlds[rec.id] = rec
        wid = rec.id
    else:
        _world_or_404(wid)
    events = app_state.STATE.store.list(wid)
    result, selected = await run_scenario(wid, events, scenario)
    app_state.STATE.simulations[result.simulation.id] = result.simulation
    app_state.STATE.results[result.simulation.id] = result
    for v in selected:
        app_state.STATE.experiences[v.id] = v
    return {
        "simulation_id": result.simulation.id,
        "summary": result.summary,
        "experiences": [v.id for v in selected],
        "kind": "simulated",
    }


@app.get("/evaluations/{eval_id}")
async def get_eval(eval_id: str):
    e = app_state.STATE.evaluations.get(eval_id)
    if not e:
        raise HTTPException(404, "evaluation not found")
    return e.model_dump(mode="json")


@app.post("/evaluations")
async def post_eval(body: EvaluateBody):
    result = app_state.STATE.results.get(body.simulation_id)
    predicted = body.predicted
    if predicted is None and result:
        predicted = result.predicted_series.get(body.metric_name) or result.predicted_series.get("wind_speed_10m") or []
    observed = body.observed or []
    ev = reality_check(
        world_id=body.world_id,
        simulation_id=body.simulation_id,
        predicted=predicted or [],
        observed=observed,
        metric_name=body.metric_name,
    )
    app_state.STATE.evaluations[ev.id] = ev
    inc_eval()
    return ev.model_dump(mode="json")


def _dashboard_html() -> str:
    for candidate in (DASHBOARD / "index.html", STATIC / "index.html"):
        if candidate.exists():
            return candidate.read_text()
    return "<h1>EVE-MIRO</h1><p>Dashboard file missing.</p>"


@app.get("/", response_class=HTMLResponse)
@app.get("/dashboard", response_class=HTMLResponse)
async def dashboard():
    return HTMLResponse(_dashboard_html())


@app.get("/market/latest")
async def market_latest():
    """Latest offline `eve-miro market-sim` run summary, for the dashboard.

    404 when no run has been recorded yet. The file is written by the CLI;
    the API never fabricates market output.
    """
    from eve_miro.cli.market_sim import summary_path

    path = summary_path()
    if not path.is_file():
        raise HTTPException(
            404, "no market-sim run recorded yet (run: eve-miro market-sim)"
        )
    return JSONResponse(json.loads(path.read_text(encoding="utf-8")))


@app.get("/market/scenarios")
def market_scenarios():
    """List runnable market scenarios from the experiments/market/ registry."""
    from eve_miro.cli.market_sim import list_scenarios
    from eve_miro.core.orchestration.market_alignment import scenario_class_for

    return JSONResponse(
        [{"id": s, "class": scenario_class_for(s)} for s in list_scenarios()]
    )


class MarketRunBody(BaseModel):
    scenario: str = "sell_shock_001"
    hours: int = 120


@app.post("/market/run")
def market_run(body: MarketRunBody):
    """Run a market scenario synchronously and record it for the dashboard.

    Same computation as `eve-miro market-sim`: grounds WorldState(t0) from
    fixtures, runs the marketsim scenario, aligns against the held-out
    fixture window, writes storage/market/latest_market_run.json, and
    returns the summary. 400 on bad input; 500 with a plain message on
    any failure. Never fabricates: a failure surfaces as an error, never
    as a made-up summary.
    """
    from eve_miro.cli.market_sim import run_market_scenario, write_market_summary

    try:
        summary = run_market_scenario(body.scenario, body.hours)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    except (FileNotFoundError, EngineNotConfigured) as exc:
        raise HTTPException(500, str(exc))
    except Exception as exc:  # fail closed: never a fabricated result
        raise HTTPException(500, f"market-sim failed: {exc}")
    write_market_summary(summary)
    return JSONResponse(summary)


def run() -> None:
    import uvicorn

    uvicorn.run("eve_miro.api.main:app", host=os.environ.get("API_HOST", "127.0.0.1"), port=int(os.environ.get("API_PORT", "8000")))


@app.get("/verification/board")
def verification_board():
    """Trust board: every verified domain's label, and the unverified ones.

    Read from storage/verification/board.json when a verification run has
    written it; otherwise assembled from whatever result files exist. The
    API never invents a label: a domain with no result file is absent
    from the verified list.
    """
    from eve_miro.domains.registry import VERIFICATION_DIR, build_board

    path = VERIFICATION_DIR / "board.json"
    if path.is_file():
        return JSONResponse(json.loads(path.read_text(encoding="utf-8")))
    return JSONResponse(build_board())


class SimulateBody(BaseModel):
    domain: str
    series: str | None = Field(default=None, max_length=64)
    mainshock_magnitude: float | None = Field(default=None, ge=3.0, le=9.5)
    market_scenario: str | None = Field(default=None, max_length=64, pattern=r"^[A-Za-z0-9_]+$")
    days: float | None = Field(default=None, gt=0, le=30)


@app.post("/simulate")
def simulate_domain(body: SimulateBody):
    """A simulated range for one domain right now, with its trust label.

    Pulls live public observations (fail closed), so it needs network
    access. 400 for an unknown domain, series or scenario; 503 when a
    provider or a prerequisite file is unavailable.
    """
    from eve_miro.mcp_server import run_simulate

    doc = run_simulate(
        body.domain, body.series, body.mainshock_magnitude, body.market_scenario, body.days
    )
    if "error" in doc:
        bad_input = doc["error"].startswith(("unknown domain", "ValueError"))
        raise HTTPException(400 if bad_input else 503, doc["error"])
    return JSONResponse(doc)

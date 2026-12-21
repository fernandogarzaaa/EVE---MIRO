# Changelog

All notable changes to this project are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

## [1.2.0] - 2026-12-21

The project now measures its simulators against naive references with
proper scoring rules, and reports what each one earned. See
`docs/domains.md` and `docs/market-skill.md`.

### Added

- **Forecast verification** (`core/evaluation/scoring.py`,
  `verification.py`): fair CRPS, PIT, interval coverage, skill score,
  Diebold-Mariano with Newey-West variance and the HLN correction.
- **Skill-based trust** (`core/reality/skill_trust.py`): USE, CAUTION or
  DO_NOT_USE from skill against the best reference plus calibration.
- **Market simulator version 2**: stochastic fundamental
  (`marketsim/fundamental.py`), market maker that re-centers on public
  information, fast single-instrument core (`marketsim/fastsim.py`),
  grounding in observed volatility through a measured response curve,
  `baseline_001` scenario. Recalibrated under a new frozen prereg
  (objective 1.80, was 3.71).
- `eve-miro market-backtest vol-response|select-grounding|run|shocks`:
  walk-forward backtest, and conditional verification of the shock
  templates on historical event windows.
- `eve-miro market-calibrate targets`: fit-period targets are built in
  the repository; the calibration no longer depends on an outside file.
- **Three new domains** behind one harness (`src/eve_miro/domains/`):
  seismic (ETAS on the USGS catalogue), epidemic (seasonal SIR on CDC
  ILINet), weather (issued forecast with error dressing, Open-Meteo).
- `eve-miro verify <domain>|all|board` and the trust board
  (`storage/verification/board.md`), which also lists what is simulated
  but not verified.
- `eve-miro simulate <domain>`: a range for a question now, next to the
  reference ranges, with the trust label. `POST /simulate`,
  `GET /verification/board`, and a Trust board section on the dashboard.
- **Claude Code plugin** for the whole project
  (`.claude-plugin/plugin.json`, `eve-miro-mcp`): tools `simulate`,
  `trust_board`, `list_domains`.
- `.github/workflows/weekly-verify.yml`: the weekly ledger, domain
  verification and trust board run in CI and open a data-only PR.
- `docs/research.md`: related work and how it shaped the design.
- **FunnelSim** (#58): agent-based funnel scenarios for a post-job SMS
  loop and a speed-to-lead experiment, `eve-miro funnel-sim`. Projection
  only; listed on the trust board as not verified.

### Changed

- **`market-accumulate` scores a forecast, not a resemblance.** Each
  week it makes the baseline forecast from 20 trading days ago and
  scores it against the realized window and the references (ledger
  schema 2). Shock scenarios are no longer compared with calm weeks.
  The 77 schema 1 records stay in the ledger and are excluded from
  trust.
- Merged the open trust-loop fix (PR #87): mid fallback, calibrated
  population, per-week seeds.
- MiroFish backend migrated from zep-cloud 3.30.0 to 4.0.0 (#73); the
  root `engines` extra now pins the same version.
- Dependencies: `@anthropic-ai/sdk` range widened to `<2.0.0` (lock at
  1.19.0), playwright 1.65.2, `@types/node`, `@vitest/coverage-v8` in
  `eve/`; vue 3.5.47, vue-router 5.6.1, vue-i18n 11.4.27, d3 7.9.2,
  vite 8.4.2 in `mirofish/frontend`; concurrently 10.1.0 in `mirofish`;
  `duckdb` range widened to `<3` (suite passes on 2.0.1).

### Fixed

- The packaged dashboard (`src/eve_miro/api/static/index.html`) had
  drifted from the served one and lacked the 1.1.0 HTML-escaping fix. The
  two files are identical again and a test keeps them so.
- The test suite rewrote `storage/market/latest_market_run.json` on
  every run. Tests now write the dashboard summary to a temp directory
  (`EVE_MIRO_MARKET_SUMMARY`).

### Results (holdout, run of 2026-12-21)

- Seismic, weekly counts: beats climatology by 6% (p = 0.013), 88%
  coverage. **USE.** Largest-magnitude forecast: do not use.
- Epidemic, 1 to 4 weeks: tied with persistence. **CAUTION.**
- Market, 20 days: version 2 ties climatology on volatility, drawdown
  and return (version 1 lost by 21%, 43% and 15%), but its volatility
  interval is too wide (96% coverage). **DO_NOT_USE** by the calibration
  rule.
- Market stress templates: `rate_shock` and `macro_slide` describe
  their event windows better than no shock; five others show no
  evidence.
- Weather: implemented, not yet verified (provider quota reached on the
  first run).

### Honest limitations

- The seismic and epidemic simulators were each revised once after a
  first holdout run; the market grounding was selected twice. Each case
  is documented where the result is reported.
- 37 independent dates for the market holdout is a small sample.
- The LLM swarm (MiroFish/OASIS), the funnel simulator, politics and
  EVE's experience selection remain unverified and are listed as such.
- The zep-cloud 4 migration is covered by the backend's contract tests
  against the real SDK; no call was made to a live Zep Cloud account.

## [1.1.1] - 2026-10-13

### Security

- **API CORS reflected any origin with credentials.** `allow_origins=["*"]` +
  `allow_credentials=True` echoed every `Origin`, so any web page could drive
  the unauthenticated API (create worlds, run simulations/experiments) and
  read its responses. CORS now allows loopback origins only (the dashboard is
  same-origin), without credentials; add more with `EVE_MIRO_CORS_ORIGINS`.
- **`eve-miro api` bound `0.0.0.0` by default** (also `.env.example`), exposing
  the unauthenticated API to the LAN. Default is now `127.0.0.1`; pass
  `--host 0.0.0.0` / `API_HOST` to opt in. MiroFish `run.py` likewise defaults
  `FLASK_HOST` to `127.0.0.1` (docker-compose and the Dockerfile set `0.0.0.0`
  explicitly and are unchanged).
- **`POST /experiments/run` opened arbitrary server files**: `experiment` was
  passed to `load_experiment()`, which accepts any existing filesystem path.
  The endpoint now accepts bundled experiment ids only (400 for paths) and
  returns 404 instead of 500 for an unknown id.

## [1.1.0] - 2026-10-13

### Added

- **Market simulation** (MarketSim): market-data fabric (#7), simulation engine (#8),
  alignment metrics with per-scenario-class trust (#9), `eve-miro market-sim` CLI,
  dashboard **Market** tab and user guide (#10), run scenarios from the browser (#11),
  MSM calibration of archetypes (#13).
- Weekly trust-accumulation job for the market simulator (#14), historical shock
  scenario templates from Signal Lab events (#15), Jev weak-signal scoring (#16),
  FRED macro provider reading a pre-fetched JSON cache (#17).
- CI covers the `eve/` TypeScript suite (vitest) (#4); root SECURITY.md (#2).
- Dependabot configuration (weekly) for pip (root), uv (`mirofish/backend`, `mirofish/simulations`), npm (`eve`, `mirofish`, `mirofish/frontend`) and GitHub Actions.

### Fixed

- Dashboard: every server-provided string (event fields, GDELT/simulation text,
  experience artifacts, market summaries) is HTML-escaped before rendering, closing
  an HTML/script-injection path from external feeds and LLM output.
- Dashboard: simulation buttons report API errors instead of failing silently;
  stale world/simulation ids from a previous database are discarded; tabs expose
  `role="tab"`/`aria-selected`; status lines are announced (`aria-live`).
- `eve mcp-eval --help` no longer crashes (#6); `install.sh` `log()` printf error (#18);
  httpx proxy-environment hardening (#51).
- OASIS simulation scripts decoupled from the backend (#19).

### Security

- Patched critical CVEs: anyio and nltk in `uv.lock` (#3), PyJWT 2.10.1 → 2.14.0 in the
  MiroFish backend lock (#12).

### Changed

- User-Agent `eve-miro/1.1`.
- Dependency updates across `eve/`, `mirofish/frontend` and GitHub Actions (Dependabot).

## [1.0.0] - 2026-08-31

### Added

- `eve-miro` CLI (`setup`, `serve`, `run`, `api`, `doctor`) and one-liner installers (`install.sh`, `install.ps1`).
- Fail-closed in-tree engines: MiroFish Flask + EVE CLI. `EVE_MIRO_ENGINES=stub` is a **test double only**.
- On-disk local graph memory (`MIROFISH_MEMORY=local`) when Zep Cloud is not configured.
- Live public-data adapters: Open-Meteo, USGS, OpenSky, GDACS, GDELT, OSM, NASA STAC, CelesTrak, CoinGecko, World Bank, NOAA SWPC, AISStream (key-gated).
- OASIS twitter/reddit `actions.jsonl` harvest via `PlatformActionLogger`. Truncated runs start in a peak posting hour.
- `map_mirofish_result` copies WorldState Open-Meteo `wind_speed_10m` / precipitation into `predicted_series` and derives congestion from posts-per-round. Social action types (`CREATE_POST`) are kept.
- CI: ruff lint + pytest (`FIXTURES=1`) with concurrency cancel-in-progress.
- GitHub Release workflow on `v*` tags (sdist/wheel, `install.sh` / `install.ps1`, sha256). No secrets.

### Changed

- Production live `fetch()` fail-closes (`ProviderError`) on HTTP/parse/missing-key errors. Fixtures remain the offline path (`FIXTURES=1`).
- Docker Compose default `EVE_MIRO_ENGINES=in-tree`.
- User-Agent `eve-miro/1.0`.
- EVE `observe` / `select` / `transfer` are labeled **local-heuristic** in provenance. Only `validate()` invokes `eve.js`.

### Honest limitations

- Live OASIS still needs Python **3.11** (`mirofish/.venv`) plus an OpenAI-compatible LLM (Ollama/GGUF). This release did not run a live GPU loop.
- AISStream live is WebSocket-only; missing key or live request without a REST snapshot raises `ProviderError`.
- Weather MAE for a 1-hour sim at information cutoff needs at least the first post-cutoff hour in `predicted_series` (mapper emits ≥2 hours of persistence).

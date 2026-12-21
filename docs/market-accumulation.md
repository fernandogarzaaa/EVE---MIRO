# Market trust accumulation

`eve-miro market-accumulate` is the weekly job that adds live evidence
about the market simulator. Each run makes the baseline forecast that
would have been made 20 trading days ago, using bars up to that date
only, and scores it against the window that has since been observed and
against naive references. One record per ISO week is appended to the
trust ledger.

The design and its reasons are in `docs/market-skill.md`. This page is
the operating manual.

## What one run does

1. **Fetch.** Five years of live daily bars for SPY, AAPL, QQQ and IWM
   via yfinance (fail closed when unavailable), the latest VIX close
   (soft-fail), a FRED macro snapshot (soft skip) and a GDELT
   market-news article count (soft skip). A bar dated today (UTC) is
   dropped: it may be an incomplete session.
2. **Forecast from the past.** The origin is the close 20 trading days
   before the latest complete bar. The version 2 simulator
   (`storage/market/calibration_result_v2.json`) is grounded in the
   volatility observed up to the origin
   (`storage/market/grounding_result.json`) and issues 50 paths per
   ticker. So do the references: climatology, a random walk at trailing
   volatility, and a random walk at the grounded volatility.
3. **Score.** Realized volatility, max drawdown and terminal return of
   the realized window are scored with the CRPS for every forecaster;
   the 80% interval and the PIT are recorded.
4. **Ledger.** One schema 2 JSON record is appended to
   `storage/market/trust_ledger.jsonl`. `trust_summary.json` is
   recomputed from the whole ledger file and the two backtest files,
   never from memory.
5. **Dashboard.** The baseline scenario is run once through the full
   engine, grounded the same way, and written to
   `latest_market_run.json` with the trust table. That picture is for
   the eye; trust comes from the scored ensembles.

Idempotency: a week that already has a schema 2 record exits 0 with a
skip message. To re-run a week by hand, pass `--week` with an unused
label such as `2026-W40b`.

Shock scenarios are not run here. See `eve-miro market-backtest shocks`.

## Ledger schema 2

One JSON object per line:

- `schema`: 2
- `week`, `run_at`, `seed` (derived from the ISO week)
- `scenario`: `baseline_001`; `scenario_class`: `baseline`;
  `model`: `sim_v2_grounded`
- `tickers`, `calibration` (file name), `grounding` (rule in force)
- `vix`, `macro`, `news`: context, or null when the fetch failed
- `jev_relevance`, `jev_judge_score`: weak-signal annotations, or null
- `forecast`: `origin`, `window_end`, `horizon`, `members`, and per
  ticker, per model, per target: `crps`, `covered`, `pit`, `observed`,
  `ens_lo`, `ens_median`, `ens_hi`
- `data_source`: always `"live"` (fail closed: no bars, no record)

Records without `schema` are schema 1 (2026-W41 to 2026-W52). They came
from the version 1 engine with the mid-fallback bug, a fixed seed and
an uncalibrated population, and compared shock scenarios with calm
weeks. They are kept for the audit trail and excluded from trust;
`trust_summary.json` counts them under `legacy`.

## Trust summary

`trust_summary.json` has:

- `classes`: one row per scenario class for the dashboard
  (`recommendation`, `score`, `basis`, `describe`).
- `baseline`: the live ledger's own decision, the holdout backtest's
  decision, and which of the two decides. The holdout backtest decides
  until the ledger holds 20 origin dates; after that the ledger does.
  Weekly windows overlap by 15 days, so the significance test uses a
  Newey-West variance with three lags.
- Shock classes take their verdict from
  `storage/market/shock_backtest.json`. A template that describes its
  events is CAUTION at most; no evidence, worse than no shock, or too
  few events is DO_NOT_USE.

The decision rule is in `src/eve_miro/core/reality/skill_trust.py`.

## Jev weak-signal scoring

When `JEV_ENABLED=1`, the run asks the TypeSafe Jev decision API two
kinds of typed score questions (module
`src/eve_miro/core/reality/jev_scoring.py`):

1. **Relevance.** After the fetch, one score question per scenario
   class: how relevant is it to stress-test this class this week, given
   the market snapshot (VIX, trailing vol, drawdown, trend per ticker)?
   The answers drive weighting and attention in the report, never
   prediction. Stored on the record and on
   `latest_market_run.json` as the `jev_relevance` map.
2. **Judge.** After scoring, one question for the baseline forecast:
   do the simulated ranges capture the character of the realized
   window? Stored as `jev_judge_score`.

Standing rules, carried over from Signal Lab: Jev is a scalable weak
signal, NOT gold. The empirical per-class trust computation never
ingests Jev scores; they live under separate JSON keys and are labeled
as weak signal wherever they appear. Scoring fails soft everywhere: no
key, missing credential helper, API error, or timeout means skip
scoring with a logged note, never fail the run. Jev scoring is opt-in:
manual runs default off, the weekly cron enables it with
`JEV_ENABLED=1`.

## Running

From the repo root with the package installed:

```sh
eve-miro market-accumulate
```

No live flags are needed (the job fetches live data directly and fails
closed without it). It needs the committed calibration, response curve
and grounding files under `storage/market/`.

The scheduled run is `.github/workflows/weekly-verify.yml` (Mondays
01:17 UTC, or on demand). It also re-verifies the other domains,
rebuilds the trust board and opens a data-only pull request. It needs no
secrets; `FRED_API_KEY` is optional. Because a recorded week is skipped,
it can run alongside any other scheduled copy of the job.

## Macro context

The weekly run records a macro snapshot alongside each run: the latest
observation of four FRED series read by
`src/eve_miro/providers/macro_fred.py`:

- `DGS10`: 10-Year Treasury Constant Maturity Rate (percent)
- `CPIAUCSL`: Consumer Price Index for All Urban Consumers (index)
- `UNRATE`: Unemployment Rate (percent)
- `FEDFUNDS`: Effective Federal Funds Rate (percent)

Two ways to supply them. For local runs, export `FRED_API_KEY` (free key
from stlouisfed.org) and the provider calls the API directly. For the
scheduled run, whose credential lives behind the Secure Vault rather than
the process environment, pre-fetch observations into a JSON file and point
`FRED_MACRO_JSON` at it. The file takes precedence over the API key; a
corrupt file is a loud soft skip (warned, run continues without macro).

File schema:

```json
{
  "DGS10": [{"date": "2026-10-01", "value": "5.24"}],
  "CPIAUCSL": [{"date": "2026-09-01", "value": "320.1"}],
  "UNRATE": [{"date": "2026-09-01", "value": "4.1"}],
  "FEDFUNDS": [{"date": "2026-09-01", "value": "4.33"}]
}
```

Pre-fetch with the fred skill CLI (machine-local; the repo never imports
it, the JSON file is the whole interface):

```sh
for s in DGS10 CPIAUCSL UNRATE FEDFUNDS; do
  python3 ~/workspace/skills/fred/bin/fred.py observations \
    --series-id "$s" --limit 12 > "/tmp/fred_$s.json"
done
python3 - <<'EOF'
import json
out = {}
for s in ["DGS10", "CPIAUCSL", "UNRATE", "FEDFUNDS"]:
    doc = json.load(open(f"/tmp/fred_{s}.json"))
    out[s] = [{"date": o["date"], "value": o["value"]}
              for o in doc["observations"]]
json.dump(out, open("/tmp/fred_macro.json", "w"), indent=2)
EOF
FRED_MACRO_JSON=/tmp/fred_macro.json eve-miro market-accumulate
```

## Honest limits

- The label says whether the simulator's ranges were calibrated and
  beat a naive reference on past windows. It is not a price forecast.
- One new origin date a week, and consecutive windows overlap, so live
  evidence accumulates slowly: about five months to reach 20 dates.
- Exogenous news is not modeled.
- Calibrated on SPY 2019 to 2023; see `docs/market-calibration.md`.

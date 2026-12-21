# Verified domains

EVE-MIRO simulates several domains. A simulation here is only called
trusted after it has been scored against observed outcomes and against a
naive reference. This page says what each domain forecasts, how it is
checked, what it earned, and what is still simulated without a check.

The current labels live in `storage/verification/board.md` (and
`board.json`). Rebuild them with `eve-miro verify all`.

## The contract

A domain is verifiable when it has three things:

1. **An observable target.** A number that public data reveals later:
   earthquakes next week, peak wind tomorrow, flu visits in two weeks,
   a month's realized volatility.
2. **A simulator that issues a range.** An ensemble of possible values,
   produced from data available at the forecast origin and nothing later.
3. **A naive reference.** "Like the past few years at this time"
   (climatology) or "like right now" (persistence). A simulator that
   cannot beat the better of these is not adding anything.

Scoring is the same everywhere (`core/evaluation/scoring.py`,
`core/evaluation/verification.py`):

- **CRPS** per forecast, a proper scoring rule in the units of the
  target. Lower is better.
- **Skill** = 1 - CRPS / reference CRPS. Positive beats the reference.
- **Coverage**: how often the 80% interval contained the outcome.
- **Significance**: a Diebold-Mariano test on score differences,
  clustered by forecast date.

The label comes from `core/reality/skill_trust.py`:

| Label | Meaning |
|---|---|
| USE | Significantly better than the best reference (p < 0.05) and the 80% interval covers 70 to 90% |
| CAUTION | Not distinguishable from the best reference |
| DO_NOT_USE | Significantly worse, or coverage outside 60 to 95%, or fewer than 20 forecast dates |

A domain's label is its worst *deciding* target. The thresholds were
fixed before the simulators were scored on their holdout periods.

## Results (run of 2026-12-21)

| Domain | Simulator | Deciding target | Skill vs best reference | 80% coverage | Dates | Label |
|---|---|---|---|---|---|---|
| Seismic | ETAS | weekly count | +0.06 vs climatology (p = 0.013) | 0.88 | 468 | **USE** |
| Epidemic | seasonal SIR | wILI, 1 week | +0.02 vs persistence (p = 0.19) | 0.83 | 421 | **CAUTION** |
| Epidemic | seasonal SIR | wILI, 4 weeks | -0.04 vs persistence (p = 0.76) | 0.65 | 421 | CAUTION |
| Market | marketsim v2, grounded | realized volatility, 20 days | -0.04 vs climatology (p = 0.74) | 0.96 | 37 | **DO_NOT_USE** (interval too wide) |
| Market | marketsim v2, grounded | max drawdown, 20 days | +0.01 vs climatology (p = 0.44) | 0.86 | 37 | CAUTION |
| Weather | forecast dressing | peak wind, 1 and 3 days | not yet run | | | not verified |

One simulator out of four has earned USE, on one target. That is the
honest state of the project, and the reason the labels exist.

### Seismic

*How many earthquakes at or above the catalogue threshold will a region
see in the next seven days, and how large is the biggest?*

- Data: USGS FDSN catalogue. Six regions: Philippines, Japan, Chile,
  Sumatra and Java, New Zealand (M >= 4.5) and California (M >= 3.5).
- Simulator: temporal ETAS (`domains/seismic.py`). Every earthquake
  raises the rate of later ones; the effect decays as a power law.
  Parameters are refitted each 1 January on earlier events only.
- References: resampled past weeks from five years (climatology) and
  from the last twelve weeks (recent).
- Result: on 2808 region-weeks from 2018, the count forecast beats
  climatology by 6% (p = 0.013) with 88% coverage. The gain comes from
  the Philippines (+17%) and California (+9%); the other four regions
  are ties. The *largest magnitude* forecast is slightly worse than
  climatology (-2%) and should not be used.
- Second look: a first run with one fit frozen at 2017 tied the
  reference and produced an unstable fit for California. Yearly
  refitting with a stability cap was adopted after seeing that, so this
  is not a pre-registered result.
- Limit: rates for a region and a week. Never the time, place or size
  of a particular earthquake.

### Epidemic

*What share of outpatient visits will be for influenza-like illness in
1, 2 and 4 weeks?*

- Data: CDC ILINet wILI via Delphi Epidata, United States and ten HHS
  regions, 2003 on. Holdout: seasons from 2010/11.
- Simulator: stochastic SIR fitted to the last six weeks by importance
  sampling, with seasonally forced transmission (`domains/epidemic.py`).
- References: persistence with resampled historical changes, and
  same-week climatology.
- Result: a tie with persistence at one and two weeks, slightly behind
  at four, and far ahead of seasonal climatology (skill +0.69 at one
  week). Four-week intervals are too narrow (65% coverage).
- Second look: the first holdout run lost at every horizon. A live
  forecast showed why: the prior let the susceptible pool run out
  several times too fast. It was corrected on seasons before 2010 and
  the holdout rerun.
- Limit: finally revised data is used as history; real-time skill is
  lower for every forecaster.

### Market

*Over the next 20 trading days, how volatile will a US index fund or
large stock be, and how deep is its worst drawdown?*

Covered in detail in `docs/market-skill.md`. In short: the version 1
simulator lost to climatology on every target (by 21%, 43% and 15%).
Version 2 ties it on all three, but its volatility interval is too wide
(96% coverage against a nominal 80%), which the rule counts as
miscalibrated. Price direction is never claimed.

The seven shock scenarios are stress templates, not forecasts. They are
checked only on historical windows where a matching event happened
(`eve-miro market-backtest shocks`), and the best label a template can
earn is CAUTION.

### Weather

*What will the peak wind and total rainfall be tomorrow and in three
days?* Six locations: Manila, Tuguegarao, Tacloban, Cebu, Davao, Naha.

- The atmosphere is not simulated here. The range is the issued
  forecast plus errors resampled from that forecast's own last 60 days
  at the same lead ("error dressing"), which removes local bias and
  gives a calibrated spread.
- References: persistence and calendar climatology.
- Status: implemented and tested on synthetic data. The first real run
  exhausted Open-Meteo's free daily quota before finishing, so there is
  no result yet and the domain is reported as not verified. Requests
  are now one calendar month each and cached. Run
  `eve-miro verify weather`.

## Simulated but not verified

These run, and their output is labelled SIMULATED, but nothing checks
them against outcomes. Treat them as illustrations.

| What | Why it is not verified |
|---|---|
| Typhoon evacuation swarm (MiroFish/OASIS agents on simulated social platforms) | No public outcome series is ingested to score it against, and no live end-to-end run has been recorded. Its weather series are copied from the observed input. |
| Funnel (`funnelsim`: post-job SMS loop, speed-to-lead) | Projection only. Baseline figures come from a proposal, not observed outcomes. Verifiable once real funnel results are recorded. |
| Politics (elections, public opinion) | No free, reliable outcome feed is wired in. A political simulation needs outcomes and a reference such as a polling average before it can be scored. |
| EVE experience selection | A heuristic with no observed ground truth in this loop. |

## Asking for a simulation

```bash
eve-miro simulate seismic  --region philippines
eve-miro simulate seismic  --region japan --mainshock 7.2    # what if
eve-miro simulate epidemic --region nat
eve-miro simulate market   --ticker SPY
eve-miro simulate market   --ticker AAPL --scenario earn_gap_down_001   # what if
eve-miro simulate weather  --location manila
```

Each answer gives the simulator's 10th, 50th and 90th percentile per
target, the same from the naive references, and the trust label. When
the label is not USE the answer says to prefer the reference range. A
"what if" run is conditional: it describes the window if the event
happens and says nothing about how likely the event is.

The same is available over HTTP (`POST /simulate`,
`GET /verification/board`) and as a Claude Code plugin (tools
`simulate`, `trust_board`, `list_domains`; see the README).

## Adding a domain

1. Write `src/eve_miro/domains/<name>.py` with a fetcher (use
   `_fetch.cached_get`, fail closed), a simulator and at least one
   reference, each with `forecast(history, seed) -> {target: ensemble}`,
   and `build_cases` returning `verification.Case` objects whose
   `history` holds nothing after the origin.
2. Fix every setting on data before the holdout period. Write down the
   holdout start in the module.
3. Add a `verify_<name>` function and an entry in `DOMAINS` in
   `domains/registry.py`, and a simulator in `domains/simulate.py`.
4. Add offline tests on synthetic data, including one that proves the
   forecasters cannot see past the origin.
5. Run `eve-miro verify <name>` once. Report what it says. If you change
   the simulator after seeing the holdout, say so in the domain's
   `limits`, as the seismic and epidemic domains do.

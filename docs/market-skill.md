# Market simulator: what it was tested on and what it earned

This page records how the market simulator is verified and the result,
including the parts that did not go its way.

## The question

*Over the next 20 trading days, how volatile will a US index fund or
large stock be, how deep is its worst drawdown, and where does it end?*

Three window statistics are scored: realized volatility (annualized),
maximum drawdown, and terminal log return. Volatility and drawdown
decide the trust label. Terminal return is reported and never decides:
no claim is made about price direction.

## Why the old trust score could not work

From 2026-W41 to 2026-W52 the weekly job compared seven shock scenarios
with the last 20 trading days and gave every class DO_NOT_USE, with
nearly identical scores each week. Four separate problems:

1. **Mid fallback.** When one side of the book emptied, the simulated
   price jumped to the last trade, so paths moved 10% a day. (Fixed in
   PR #87.)
2. **Operating point.** The job ran 60 agents with one fixed seed; the
   calibration was fitted at 32. Every week replayed the same path.
   (Fixed in PR #87.)
3. **Category error.** A crash scenario was scored against whatever the
   last month was. A simulated sell-off should not look like a calm
   month, so the score could only fail.
4. **No reference.** The score had no notion of "compared with what".

With 1 and 2 fixed, the version 1 simulator was put through the
walk-forward backtest described below. It lost to a naive reference on
every target (table, row `sim_v1`). The cause was structural: every
fundamental trader was anchored to the starting price for the whole
run, so the price bounced inside a fixed band. Daily returns looked
realistic; monthly drawdowns and returns were pinned.

## Version 2

- **Moving fair value** (`marketsim/fundamental.py`). The fundamental
  follows a geometric random walk whose daily volatility itself follows
  a stationary AR(1) in logs, which gives volatility clustering.
- **Informed market maker** (`MarketMaker.info_weight`). Quotes
  re-center toward fair value. Without this the price lagged the
  fundamental by a median 2.4% and a sixfold rise in fundamental
  volatility raised simulated volatility by only 1.7 times, so the
  simulator could not be steered by observed volatility at all.
- **Grounding** (`GroundingRule`). At the forecast origin the
  fundamental's volatility is set so that the simulator's total
  volatility equals a blend of the trailing 20-day and two-year
  observed volatility. The mapping is a measured response curve
  (`storage/market/vol_response.json`), not an assumed proportion.
- **One loop** (`marketsim/fastsim.py`) for baseline and shock runs.

Calibration is the same simulated-method-of-moments procedure as
version 1, on the same 16 moments of SPY 2019 to 2023, with 13 free
parameters (`experiments/market/calibration_prereg_v2.json`, frozen
before any fit). The objective fell from 3.71 to 1.80 and three starts
showed no parameter degeneracy. Fit targets are now built in the
repository (`eve-miro market-calibrate targets`).

## The backtest

`eve-miro market-backtest run --split holdout`:

- Origins every 20 trading days from 2024-01-01 (after the calibration
  period), SPY, AAPL, QQQ, IWM: 37 dates, 148 windows.
- Each forecaster sees daily returns up to the origin and issues 50
  paths. `evaluate_origin` slices the data before any forecaster runs,
  and a test proves a forecaster cannot see past the origin.
- References: `climatology` (resampled 20-day windows from the trailing
  two years) and `gbm_trailing` (a random walk at trailing volatility).
  `gbm_grounded` is a random walk at the simulator's own grounded
  volatility, to show what the agent mechanism adds beyond its input.
- Significance is clustered by date: four tickers in one window are one
  observation, not four.

### Result

CRPS (lower is better), 80% interval coverage, and skill against
climatology, which was the best reference on every target.

| Forecaster | Volatility CRPS | cov. | skill | Drawdown CRPS | cov. | skill | Return CRPS | cov. | skill |
|---|---|---|---|---|---|---|---|---|---|
| climatology | 0.0449 | 0.70 | | 0.0173 | 0.78 | | 0.0295 | 0.81 | |
| gbm_trailing | 0.0561 | 0.41 | -0.25 | 0.0183 | 0.61 | -0.06 | 0.0301 | 0.79 | -0.02 |
| gbm_grounded | 0.0475 | 0.42 | -0.06 | 0.0182 | 0.65 | -0.05 | 0.0298 | 0.81 | -0.01 |
| sim_v1 | 0.0542 | 0.41 | -0.21 | 0.0249 | 0.32 | -0.43 | 0.0340 | 0.50 | -0.15 |
| sim_v2 (not grounded) | 0.0671 | 0.86 | -0.50 | 0.0200 | 0.86 | -0.16 | 0.0315 | 0.64 | -0.07 |
| **sim_v2_grounded** | 0.0467 | **0.96** | -0.04 | 0.0172 | 0.86 | +0.01 | 0.0301 | 0.82 | -0.02 |

Reading it:

- Version 2 with grounding is statistically tied with climatology on
  all three targets (p = 0.74, 0.44, 0.68). Version 1 was significantly
  worse on all three.
- Grounding matters: the same simulator without it is clearly worse.
- The agent mechanism adds a little over a plain random walk at the
  same volatility (drawdown and volatility CRPS are lower), mainly
  through better-calibrated spread.
- The volatility interval is **too wide**: it contained the outcome 96%
  of the time against a nominal 80%. By the rule fixed in advance,
  coverage outside 60 to 95% is miscalibration.

**Label: DO_NOT_USE**, decided by realized volatility (miscalibrated).
Drawdown and terminal return are CAUTION (no better than the
reference). Nothing is USE.

In plain terms: the simulator is no longer wrong, but it is not yet
better than looking at the last two years, and its volatility ranges
are too cautious to be useful.

### Two looks at the holdout

The holdout was scored twice, and both results are kept.

1. **First look** (`backtest_holdout_look1.json`): grounding weight 0.5
   chosen on pre-2024 windows as pre-registered
   (`experiments/market/grounding_prereg.json`). Volatility coverage
   95%, skill -0.23; drawdown skill -0.03. DO_NOT_USE.
2. **Second look** (`backtest_holdout.json`): the pre-2024 selection
   had already shown 94% coverage, an over-wide interval that the first
   prereg did not cover. A second prereg
   (`grounding_prereg_v2.json`) added one forecast-time parameter, the
   scale of volatility-of-volatility, selected on pre-2024 windows only
   (0.75 won). Volatility skill improved to -0.04; coverage stayed at
   96%. Still DO_NOT_USE.

There will not be a third look at these windows. From here the live
weekly ledger supplies new evidence at one window a week.

## Shock scenarios

The seven shock scenarios are stress templates. They answer "what does
the simulated market do if this happens", not "will this happen".
Scoring them against ordinary weeks is the category error above, so
they are verified conditionally (`eve-miro market-backtest shocks`):

- Event windows are detected from history with fixed rules (a one-day
  drop of four standard deviations, two consecutive drops of 2.5, a
  volatility burst, a ten-day slide), across 25 liquid US tickers from
  2019.
- For each event the template is simulated from the close before it and
  scored against the realized window, next to the same simulator with
  no shock.
- Verdicts: DESCRIBES_EVENTS when the template's drawdown forecast
  beats the no-shock simulator significantly, WORSE_THAN_NO_SHOCK when
  it loses significantly, NO_EVIDENCE otherwise, INSUFFICIENT_EVENTS
  under ten event dates. A template that describes its events gets
  CAUTION at most.

Result (run of 2026-12-21, 30 members per forecast, at most 40 events per class):

| Class | Events found | Scored | Drawdown skill vs no-shock simulator | p | Drawdown skill vs climatology | 80% coverage | Verdict |
|---|---|---|---|---|---|---|---|
| sell_shock | 172 | 40 | -0.02 | 0.728 | +0.04 | 0.62 | NO_EVIDENCE |
| volatility_spike | 172 | 40 | -0.03 | 0.902 | +0.06 | 0.85 | NO_EVIDENCE |
| rate_shock | 40 | 40 | +0.42 | 0.000 | +0.50 | 0.55 | DESCRIBES_EVENTS |
| earn_gap_down | 89 | 40 | +0.01 | 0.467 | +0.08 | 0.10 | NO_EVIDENCE |
| earn_gap_snapback | 37 | 37 | +0.05 | 0.179 | +0.20 | 0.84 | NO_EVIDENCE |
| sector_flash | 50 | 40 | +0.05 | 0.115 | +0.22 | 0.72 | NO_EVIDENCE |
| macro_slide | 44 | 40 | +0.32 | 0.000 | +0.40 | 0.50 | DESCRIBES_EVENTS |

Two templates, `rate_shock` (fair value repriced lower) and
`macro_slide` (two liquidation waves with a mild impairment), describe
the windows after their events much better than the same simulator
without a shock, and the gain holds on the events from 2024 on (+0.53
and +0.42). Both are too narrow (about half of outcomes fall inside the
80% interval), so read their ranges as a central tendency, not as
bounds. The other five templates add nothing measurable over no shock;
`earn_gap_down` is badly miscalibrated (10% coverage), which fits the
known issue that its sell size swamps the book.

## The weekly job

`eve-miro market-accumulate` (and `.github/workflows/weekly-verify.yml`)
now does one honest thing a week: it makes the baseline forecast that
would have been made 20 trading days ago, from bars up to that date
only, and scores it and the references against the window that has
since been observed. One schema 2 record is appended to
`storage/market/trust_ledger.jsonl`.

- The label comes from the holdout backtest until the ledger holds 20
  origin dates, then from the ledger itself (weekly windows overlap, so
  the significance test uses a Newey-West variance with three lags).
- The 77 schema 1 records from 2026-W41 to W52 stay in the file for the
  audit trail and are excluded from trust.
- Shock classes take their verdict from the conditional backtest file.

## Reproducing

```bash
eve-miro market-calibrate targets                      # fit-period targets from live closes
eve-miro market-calibrate fit --targets storage/market/targets_fit.json --start-index 0 --out /tmp/s0.json
# ... start-index 1 and 2, then:
eve-miro market-calibrate combine --inputs /tmp/s0.json /tmp/s1.json /tmp/s2.json \
    --out storage/market/calibration_result_v2.json
eve-miro market-backtest vol-response
eve-miro market-backtest select-grounding --workers 4  # pre-2024 windows only
eve-miro market-backtest run --split holdout --workers 4
eve-miro market-backtest shocks --workers 4
```

Daily closes are fetched live and cached under `data/market_cache`
(not committed). A rerun on a later date adds windows, so numbers move
slightly.

## Limits

- 37 independent dates is a small sample. A tie means "cannot tell
  apart with this much data", not "proven equal".
- Calibrated on one ticker (SPY) and one period that includes March
  2020.
- Hourly steps with no overnight session; one instrument per run.
- Shock sizes in the templates are not calibrated to the events they
  are named after.
- Daily closes from Yahoo Finance: split-adjusted, not
  dividend-adjusted.

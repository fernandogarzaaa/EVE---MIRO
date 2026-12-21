# Market backtest: holdout (2024-01-01 to 2026-12-18)

Generated 2026-12-21. 37 origin dates, tickers AAPL, IWM, QQQ, SPY, 20-day windows, 50 ensemble members per forecast.

Backtest of simulated return distributions against realized windows. It measures calibration and skill relative to naive references; it is not a forecast of market prices and not investment advice.

CRPS: lower is better. Skill: 1 - CRPS / reference CRPS, positive beats the reference. Coverage: share of outcomes inside the 80% interval (target 0.80). p: one-sided Diebold-Mariano p-value that the model beats the reference, clustered by origin date.

## realized_vol

Best reference: `climatology`.

| model | mean CRPS | coverage80 | skill vs best ref | p (better) |
|---|---|---|---|---|
| climatology | 0.04486 | 0.70 | n/a | n/a |
| sim_v2_grounded | 0.04674 | 0.96 | -0.042 | 0.738 |
| gbm_grounded | 0.04746 | 0.42 | -0.058 | 0.827 |
| sim_v1 | 0.05417 | 0.41 | -0.208 | 0.999 |
| gbm_trailing | 0.05606 | 0.41 | -0.250 | 0.957 |
| sim_v2 | 0.06710 | 0.86 | -0.496 | 1.000 |

## max_drawdown

Best reference: `climatology`.

| model | mean CRPS | coverage80 | skill vs best ref | p (better) |
|---|---|---|---|---|
| sim_v2_grounded | 0.01719 | 0.86 | +0.007 | 0.439 |
| climatology | 0.01732 | 0.78 | n/a | n/a |
| gbm_grounded | 0.01815 | 0.65 | -0.048 | 0.767 |
| gbm_trailing | 0.01832 | 0.61 | -0.058 | 0.724 |
| sim_v2 | 0.02002 | 0.86 | -0.156 | 0.998 |
| sim_v1 | 0.02485 | 0.32 | -0.435 | 1.000 |

## terminal_return

Best reference: `climatology`.

| model | mean CRPS | coverage80 | skill vs best ref | p (better) |
|---|---|---|---|---|
| climatology | 0.02947 | 0.81 | n/a | n/a |
| gbm_grounded | 0.02982 | 0.81 | -0.012 | 0.600 |
| gbm_trailing | 0.03006 | 0.79 | -0.020 | 0.669 |
| sim_v2_grounded | 0.03010 | 0.82 | -0.021 | 0.682 |
| sim_v2 | 0.03145 | 0.64 | -0.067 | 0.915 |
| sim_v1 | 0.03400 | 0.50 | -0.154 | 0.992 |

## Trust decision

**DO_NOT_USE** for `sim_v2_grounded` (class `baseline`): decided by realized_vol: miscalibrated: 80% interval covered 96% of outcomes.

- realized_vol: DO_NOT_USE. miscalibrated: 80% interval covered 96% of outcomes.
- max_drawdown: CAUTION. not distinguishable from climatology (skill +0.01).
- terminal_return: CAUTION. not distinguishable from climatology (skill -0.02).

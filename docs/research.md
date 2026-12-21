# Related work and how it shaped the design

This project sits where three fields meet: agent-based simulation,
forecast verification, and the newer practice of using language-model
agents as synthetic populations. Each has a known failure mode that the
design here is meant to avoid.

## Forecast verification

The scoring layer follows the standard practice of meteorology, which
has verified probabilistic forecasts daily for decades.

- **Proper scoring rules.** Gneiting and Raftery, "Strictly Proper
  Scoring Rules, Prediction, and Estimation" (JASA, 2007). A proper
  rule cannot be gamed by reporting anything but one's true belief. The
  CRPS is the one used here because it is in the units of the target
  and works directly on an ensemble. The fair (unbiased) ensemble form
  is from Ferro, "Fair scores for ensemble forecasts" (QJRMS, 2014).
- **Skill relative to a reference.** Murphy, "Skill scores based on the
  mean square error and their relationships to the correlation
  coefficient" (MWR, 1988). A score on its own says little; skill
  against climatology or persistence says whether a model adds anything.
- **Is the difference real?** Diebold and Mariano, "Comparing
  Predictive Accuracy" (JBES, 1995), with the small-sample correction of
  Harvey, Leybourne and Newbold (IJF, 1997) and a Newey-West variance
  for overlapping windows.
- **Calibration.** Gneiting, Balabdaoui and Raftery, "Probabilistic
  forecasts, calibration and sharpness" (JRSS B, 2007): maximize
  sharpness subject to calibration. This is why an over-wide interval
  costs the market simulator its label even though its CRPS ties the
  reference.
- **Error dressing.** Roulston and Smith, "Combining dynamical and
  statistical ensembles" (Tellus A, 2003). The weather domain turns a
  single issued forecast into a range by adding its own past errors.

What changed here: version 1 compared one simulated path with one
observed path using a fixed 2% tolerance and no reference. A shock
scenario was compared with a calm month and failed every week for
eleven weeks. That design could not have told a good simulator from a
bad one.

## Agent-based market models

- **Stylized facts.** Cont, "Empirical properties of asset returns:
  stylized facts and statistical issues" (Quantitative Finance, 2001).
  Fat tails, volatility clustering and the absence of return
  autocorrelation are the targets of the moment calibration.
- **Calibration by simulated moments.** Gilli and Winker (2003),
  Franke and Westerhoff (2012), and Platt and Gebbie, "Can agent-based
  models probe market microstructure?" (2018). The
  last argues that reproducing stylized facts is weak validation and
  that different parameter sets can produce the same facts. The
  degeneracy report in `market-calibrate` exists for that reason, and
  the walk-forward backtest exists because matching moments turned out
  not to imply useful forecasts: version 1 matched daily moments while
  its monthly drawdowns were pinned.
- **Ergodicity.** Schwartz and Kirstein (2022) show that time averages
  and ensemble averages of moments can differ in these models. The
  backtest scores ensembles across seeds rather than one long run.
- **Fundamental value.** In ABIDES (Byrd, Hybinette and Balch, "ABIDES:
  Towards High-Fidelity Market Simulation for AI Research", 2019, arXiv
  1904.12066) value agents observe a noisy fundamental that moves; in
  Chiarella and Iori, "A simulation analysis of the microstructure of
  double auction markets" (2002), fundamentalists trade against a
  random-walk value. Version 1 here held the fundamental fixed. Version
  2 lets it follow a random walk with stochastic volatility and lets
  the market maker re-center on it, which is the change that fixed the
  drawdown forecasts.
- **Realism metrics.** Vyetrenko et al., "Get Real: Realism Metrics for
  Robust Limit Order Book Market Simulations" (2019). A natural next
  step is to add order-book level facts (spread, depth, impact) to the
  calibration targets.

Related code worth reading: `abides-sim/abides` (reference market
simulator and the RMSC-04 population ratios used here), and JAX-LOB
for a vectorized order book if simulation speed becomes the limit.

## Seismology

- Ogata, "Statistical models for earthquake occurrences and residual
  analysis for point processes" (JASA, 1988): the ETAS model.
- Utsu, Ogata and Matsu'ura, "The centenary of the Omori formula for a
  decay law of aftershock activity" (1995).
- Aki, "Maximum likelihood estimate of b in the formula log N = a - bM"
  (1965).
- The Collaboratory for the Study of Earthquake Predictability (CSEP)
  runs prospective tests of rate forecasts against catalogues, which is
  the model for the seismic domain's weekly count verification. A
  spatial ETAS and CSEP's consistency tests are the obvious extensions.

## Epidemic forecasting

- Reich et al., "A collaborative multiyear, multimodel assessment of
  seasonal influenza forecasting in the United States" (PNAS, 2019),
  and the CDC FluSight challenges. Their consistent finding is that
  simple statistical baselines are hard to beat at short horizons and
  that ensembles of models do best. The SIR simulator here tying
  persistence is in line with that.
- Shaman and Karspeck, "Forecasting seasonal outbreaks of influenza"
  (PNAS, 2012): mechanistic models with data assimilation, the pattern
  followed by the importance-sampled SIR.
- Data: the Delphi Epidata API (Carnegie Mellon) serves versioned
  surveillance data. Using first-release values instead of revised ones
  would make the epidemic verification a true real-time test.

## Language-model agents as synthetic populations

MiroFish drives OASIS agents (`camel-ai/oasis`) on simulated social
platforms. The literature is clear that this kind of simulation is easy
to believe and hard to validate.

- Park et al., "Generative Agent Simulations of 1,000 People" (2024),
  shows agents built from interviews can reproduce survey answers,
  measured against the real people's own answers.
- Larooij and Tornberg, "Do Large Language Models Solve the Problems of
  Agent-Based Modeling? A Critical Review of Generative Social
  Simulations" (2025, arXiv 2504.03274), finds validation is usually
  weak, at worst a language model judging its own believability.
- "Position: Time to Close the Validation Gap in LLM Social
  Simulations" (ICML 2026) calls for shared benchmarks and reproducible
  evaluation.
- A replicated study of a Reddit-like forum (arXiv 2508.21740) compared
  thirty simulations with matched real windows: user and post counts
  matched, comment depth and toxicity did not.
- A NeurIPS 2026 study of a 20,000-agent simulator against a voter
  mobilization field experiment found the right ordering of effects and
  much larger effect sizes than reality.

Consequence here: the swarm is listed as *simulated but not verified*
and the Jev language-model judge is recorded as a weak signal that the
trust computation never reads. Verifying the swarm would need an
observed social outcome (for example post volume by hour during a named
storm) and a reference, scored through the same harness.

## What would strengthen the project next

1. First-release ("as of") data in the epidemic and market domains, so
   the backtests are real-time tests.
2. A calibration step for interval width (for example conformal
   adjustment on a trailing window) so that the market simulator's
   volatility range is neither too wide nor too narrow.
3. A spatial ETAS and CSEP-style consistency tests.
4. An observed outcome for the social swarm.
5. More holdout dates for the market domain: 37 non-overlapping windows
   is a small sample, and the weekly ledger adds one a week.

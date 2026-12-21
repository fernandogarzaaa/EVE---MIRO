# Trust board

Generated 2026-12-21. Verification of simulated ranges against observed outcomes and naive references. A label describes the past track record of a simulator on a target; it is not a prediction and not advice.

USE: significantly better than the best naive reference and calibrated. CAUTION: not distinguishable from it. DO_NOT_USE: significantly worse, miscalibrated, or too little evidence. See src/eve_miro/core/reality/skill_trust.py.

## Verified domains

| domain | simulator | target | label | skill vs best reference | reference | 80% coverage | dates |
|---|---|---|---|---|---|---|---|
| market | sim_v2_grounded | realized_vol | DO_NOT_USE | -0.042 | climatology | 0.96 | 37 |
| market | sim_v2_grounded | max_drawdown | CAUTION | +0.007 | climatology | 0.86 | 37 |
| market | sim_v2_grounded | terminal_return | CAUTION | -0.021 | climatology | 0.82 | 37 |
| seismic | etas | count | USE | +0.059 | climatology | 0.88 | 468 |
| seismic | etas | max_magnitude | DO_NOT_USE | -0.016 | climatology | 0.77 | 468 |
| epidemic | sir | wili_1wk | CAUTION | +0.025 | persistence | 0.83 | 421 |
| epidemic | sir | wili_2wk | CAUTION | +0.009 | persistence | 0.74 | 421 |
| epidemic | sir | wili_4wk | CAUTION | -0.037 | persistence | 0.65 | 421 |

Domain labels (worst deciding target):

- **market**: DO_NOT_USE. decided by realized_vol: miscalibrated: 80% interval covered 96% of outcomes.
- **seismic**: USE. decided by count: significantly better than climatology (skill +0.06, p=0.013).
- **epidemic**: CAUTION. decided by wili_1wk: not distinguishable from persistence (skill +0.02).

## Market stress templates (conditional on the event happening)

| class | events | verdict | drawdown skill vs no-shock simulator |
|---|---|---|---|
| sell_shock | 40 | NO_EVIDENCE | -0.016 |
| volatility_spike | 40 | NO_EVIDENCE | -0.033 |
| rate_shock | 40 | DESCRIBES_EVENTS | +0.424 |
| earn_gap_down | 40 | NO_EVIDENCE | +0.014 |
| earn_gap_snapback | 37 | NO_EVIDENCE | +0.045 |
| sector_flash | 40 | NO_EVIDENCE | +0.047 |
| macro_slide | 40 | DESCRIBES_EVENTS | +0.318 |

## Simulated but not verified

- **typhoon_evacuation_swarm** (MiroFish/OASIS agents reacting to a typhoon warning on simulated social platforms): No public outcome series (evacuation counts, congestion) is ingested to score the swarm against, and no live end-to-end run has been recorded.
- **politics** (election and public-opinion scenarios): No free, reliable outcome feed is wired in. Without outcomes and a reference (for example a polling average) a political simulation cannot be scored.
- **funnel** (funnelsim: customer-funnel scenarios for a post-job SMS loop and speed-to-lead): Projection only. Its baseline figures come from a proposal, not from observed outcomes, so there is nothing yet to score it against. It becomes verifiable once real funnel results (reviews, opt-outs, bookings) are recorded.
- **eve_experience_validation** (EVE's judgement of which simulated experiences are worth keeping): Heuristic selection with no observed ground truth in this loop.

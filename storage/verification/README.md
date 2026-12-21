# Verification results

Written by `eve-miro verify <domain>`:

- `seismic.json`, `epidemic.json`, `weather.json`: one self-describing
  document per domain (question, period, references, scored summary,
  trust decision, per-series breakdown, limits).
- `board.json`, `board.md`: every domain's label in one place, the
  market stress templates, and the simulations that are not verified.

A missing domain file means that domain has not been verified on this
checkout; `eve-miro simulate` then answers DO_NOT_USE for it.
Provider data is cached under `data/verification_cache` and is not
committed.

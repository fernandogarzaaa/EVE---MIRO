"""Verified simulation domains.

Each module here is one domain with the same contract: a simulator that
issues ensembles for quantities that are later observed, at least one
naive reference, and a ``build`` function that turns public observations
into scored cases. ``eve-miro verify <domain>`` runs the holdout
verification and writes the trust decision.

A domain without an observable outcome and a reference cannot be
verified and does not belong here; see ``docs/domains.md``.
"""

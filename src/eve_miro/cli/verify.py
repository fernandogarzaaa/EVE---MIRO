"""eve-miro verify: score a simulated domain against reality and references.

    eve-miro verify seismic|epidemic|weather|all [--members N]
    eve-miro verify board

Each domain run pulls public observations (cached, fail closed), scores
the simulator and the naive references on the holdout period, and writes
``storage/verification/<domain>.json``. ``board`` (also run after every
domain) rebuilds ``storage/verification/board.json`` and ``board.md``:
every verified domain with its label, the market stress templates, and
the domains that are simulated but not verified.
"""

from __future__ import annotations

import argparse
import json
import sys
import time

from eve_miro.domains.registry import DOMAINS, VERIFICATION_DIR, render_board, write_board
from eve_miro.errors import ProviderError


def fail(msg: str) -> int:
    print(f"error: {msg}", file=sys.stderr)
    return 1


def cmd_verify(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="eve-miro verify")
    parser.add_argument("domain", choices=[*DOMAINS, "all", "board"])
    parser.add_argument("--members", type=int, default=200, help="ensemble members per forecast")
    args = parser.parse_args(argv if argv is not None else [])

    names = list(DOMAINS) if args.domain == "all" else [] if args.domain == "board" else [args.domain]
    VERIFICATION_DIR.mkdir(parents=True, exist_ok=True)
    for name in names:
        t0 = time.time()
        try:
            doc = DOMAINS[name](members=args.members)
        except (ProviderError, ValueError, FileNotFoundError) as exc:
            return fail(f"{name}: {exc}")
        doc["runtime_seconds"] = round(time.time() - t0, 1)
        out = VERIFICATION_DIR / f"{name}.json"
        out.write_text(json.dumps(doc, indent=2), encoding="utf-8")
        trust = doc["trust"]
        print(f"{name}: {trust['recommendation']}  ({doc['n_cases']} cases, {doc['n_dates']} dates, "
              f"{doc['runtime_seconds']}s)  {trust['reason']}")
        print(f"  written to {out}")
    board = write_board()
    print()
    print(render_board(board))
    return 0

"""eve-miro simulate: a range for a question, with the simulator's record.

    eve-miro simulate seismic  --region philippines [--days 7] [--mainshock 7.2]
    eve-miro simulate weather  --location manila
    eve-miro simulate epidemic --region nat
    eve-miro simulate market   --ticker SPY [--scenario sell_shock_001]

Prints the simulator's 10th/50th/90th percentile per target, the same
from the naive references, and the trust label the simulator earned in
verification. ``--json`` prints the full document.
"""

from __future__ import annotations

import argparse
import json
import sys

from eve_miro.domains.simulate import SIMULATORS
from eve_miro.errors import ProviderError


def fail(msg: str) -> int:
    print(f"error: {msg}", file=sys.stderr)
    return 1


def render(doc: dict) -> str:
    lines = [
        f"{doc['domain']} / {doc['series']}  horizon {doc['horizon']}  [{doc['provenance']}]",
        f"trust: {doc['trust']['recommendation']}  {doc['trust']['reason']}",
        doc["how_to_read"],
    ]
    if doc["what_if"]:
        lines.append(f"what if: {json.dumps(doc['what_if'])}")
    lines.append("")
    lines.append(f"{'target':18s} {'source':16s} {'p10':>10s} {'p50':>10s} {'p90':>10s}")
    for target, r in doc["ranges"].items():
        lines.append(f"{target:18s} {doc['simulator']:16s} {r['p10']:10.4g} {r['p50']:10.4g} {r['p90']:10.4g}")
        for ref, rr in doc["reference_ranges"].items():
            if target in rr:
                x = rr[target]
                lines.append(f"{'':18s} {ref:16s} {x['p10']:10.4g} {x['p50']:10.4g} {x['p90']:10.4g}")
    if doc["probabilities"]:
        lines.append("")
        for k, v in doc["probabilities"].items():
            lines.append(f"P({k}) = {v:.1%}")
    lines += ["", doc["disclaimer"]]
    return "\n".join(lines)


def cmd_simulate(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="eve-miro simulate")
    sub = parser.add_subparsers(dest="domain", required=True)
    p = sub.add_parser("seismic")
    p.add_argument("--region", default="philippines")
    p.add_argument("--days", type=float, default=7.0)
    p.add_argument("--mainshock", type=float, default=None, help="what if: a mainshock of this magnitude just now")
    p = sub.add_parser("weather")
    p.add_argument("--location", default="manila")
    p = sub.add_parser("epidemic")
    p.add_argument("--region", default="nat")
    p = sub.add_parser("market")
    p.add_argument("--ticker", default="SPY")
    p.add_argument("--scenario", default=None, help="what if: a shock template from experiments/market/")
    for sp in sub.choices.values():
        sp.add_argument("--members", type=int, default=None)
        sp.add_argument("--json", action="store_true")
    args = parser.parse_args(argv if argv is not None else [])
    kwargs = {k: v for k, v in vars(args).items() if k not in {"domain", "json"} and v is not None}
    try:
        doc = SIMULATORS[args.domain](**kwargs)
    except (ProviderError, ValueError, FileNotFoundError, RuntimeError) as exc:
        return fail(str(exc))
    print(json.dumps(doc, indent=2) if args.json else render(doc))
    return 0

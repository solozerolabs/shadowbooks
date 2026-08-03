"""shadowbooks -- an independent second opinion on your bookkeeping connector.

    python -m shadowbooks --month 2026-07
    python -m shadowbooks --self-test

Exit codes are meant for cron: 0 agreed, 2 discrepancy, 3 nothing to compare,
1 the run itself failed.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from . import compare as cmp
from . import qbo, stripe

EXIT = {"OK": 0, "DISCREPANCY": 2, "NO_DATA": 3}


def build(args) -> dict:
    month = stripe.canonical_month(args.month or stripe.last_complete_month(args.tz))
    _, _, first_day, last_day = stripe.month_bounds(month, args.tz)

    summary = stripe.summarise(month, args.tz)
    totals = qbo.account_totals(first_day, last_day, entity=args.entity)
    totals["entity_counts"] = qbo.entity_counts(first_day, last_day)

    mapping = cmp.load_mapping(args.mapping)
    return cmp.compare(summary, totals, mapping, tolerance_cents=args.tolerance,
                       books_start=qbo.company_start_date())


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="shadowbooks", description=__doc__.splitlines()[0],
        formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--month", help="YYYY-MM (default: last complete month)")
    parser.add_argument("--tz", default=stripe.DEFAULT_TZ,
                        help=f"books timezone (default: {stripe.DEFAULT_TZ})")
    parser.add_argument("--mapping", default="mapping.json",
                        help="account -> bucket map (default: mapping.json)")
    parser.add_argument("--entity", default="JournalEntry",
                        help="QuickBooks type the connector posts (default: JournalEntry)")
    parser.add_argument("--tolerance", type=int, default=0, metavar="CENTS",
                        help="allowed absolute delta per bucket (default: 0)")
    parser.add_argument("--out", default="ledger", help="report directory (default: ledger)")
    parser.add_argument("--json", action="store_true", help="print the result as JSON")
    parser.add_argument("--no-write", action="store_true", help="print only, write no files")
    parser.add_argument("--stripe-only", action="store_true",
                        help="summarise Stripe without touching QuickBooks")
    parser.add_argument("--self-test", action="store_true")
    args = parser.parse_args(argv)

    if args.self_test:
        from . import selftest
        return selftest.run()

    try:
        if args.stripe_only:
            month = stripe.canonical_month(args.month or stripe.last_complete_month(args.tz))
            print(json.dumps(stripe.summarise(month, args.tz), indent=2))
            return 0

        result = build(args)
    except (stripe.StripeError, qbo.QBOError, cmp.MappingError, ValueError) as exc:
        print(f"shadowbooks: {exc}", file=sys.stderr)
        return 1
    except FileNotFoundError as exc:
        print(f"shadowbooks: {exc}\nStart from mapping.example.json.", file=sys.stderr)
        return 1

    print(json.dumps(result, indent=2, sort_keys=True) if args.json else cmp.render(result))

    if not args.no_write:
        paths = cmp.write_reports(result, args.out)
        print(f"\nwrote {paths['markdown']}", file=sys.stderr)

    return EXIT[result["status"]]


if __name__ == "__main__":
    sys.exit(main())

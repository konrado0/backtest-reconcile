import argparse
import json
import sys

from . import InputError, __version__, reconcile


def main(argv=None):
    parser = argparse.ArgumentParser(prog="backtest-reconcile", description="Reconstruct balances and compare reported EOD snapshots.")
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    parser.add_argument("directory", help="directory containing the four input CSVs")
    parser.add_argument("--initial-cash", required=True, help="opening cash before the first event")
    parser.add_argument("--snapshots", help="alternative reported snapshots CSV")
    tolerance = parser.add_mutually_exclusive_group()
    tolerance.add_argument("--money-tolerance", default="0.01", help="absolute tolerance, inclusive (default 0.01)")
    tolerance.add_argument("--strict", action="store_true", help="require exact money equality")
    parser.add_argument("--json", action="store_true", help="print the full machine-readable report")
    args = parser.parse_args(argv)
    try:
        report = reconcile(args.directory, initial_cash=args.initial_cash,
                           money_tolerance="0" if args.strict else args.money_tolerance,
                           snapshots_path=args.snapshots)
    except InputError as error:
        print(f"Invalid input: {error}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(report, indent=2))
    else:
        print(f"{report['status'].upper()} | {report['snapshot_count']} snapshots | tolerance {report['money_tolerance']}")
        for key, title in (("first_divergence", "First observed mismatch"), ("first_unresolved", "First unresolved comparison")):
            record = report[key]
            if record:
                print(f"{title}: {record['date']}")
                for name, item in record["fields"].items():
                    print(f"  {name}: {item['status']} | expected {item['expected']}, reported {item['reported']}, delta {item['delta']}")
                parts = ", ".join(f"{k}={v}" for k, v in record["reconstructed"].items())
                print(f"  Reconstructed: {parts}")
                if record["unpriced"]:
                    print("  Unpriced: " + ", ".join(record["unpriced"]))
                if record["events"]:
                    print("  Session events: " + ", ".join(f"{e['kind']} {e['id']} ({e['symbol']})" for e in record["events"]))
        fill = report["first_invalid_fill"]
        if fill:
            print(f"Replay stopped on {fill['date']} at fill {fill['trade_id']} ({fill['symbol']}): "
                  + ", ".join(fill["reasons"]))
            print(f"  Cash: {fill['cash_before']} -> {fill['cash_if_applied']} if applied; "
                  f"outstanding receivables: {fill['receivables_before']}")
            print(f"  Shares: {fill['quantity_before']} -> {fill['quantity_if_applied']} if applied")
            print(f"  Compared {report['snapshot_count']} of {report['reported_snapshot_count']} reported snapshots")
        action = report["first_invalid_action"]
        if action:
            print(f"Replay stopped on {action['date']} at {action['kind']} {action['action_id']} "
                  f"({action['symbol']}): {action['reason']}")
            print(f"  Compared {report['snapshot_count']} of {report['reported_snapshot_count']} reported snapshots")
        trailing = report["trailing_fills"]
        if trailing:
            print(f"{trailing['count']} fills after the final reported snapshot ({report['last_snapshot_date']}); "
                  f"unreconciled dates: {trailing['first_date']} to {trailing['last_date']}")
    return {"match": 0, "mismatch": 1, "unresolved": 3}[report["status"]]

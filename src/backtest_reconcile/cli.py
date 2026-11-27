import argparse
import json
import sys

from . import InputError, __version__, reconcile


def print_events(events):
    def describe(event):
        label = f"{event['kind']} {event['id']}"
        if "symbol" in event:
            return f"{label} ({event['symbol']})"
        return f"{label} ({event['amount']})"

    if events:
        print("  Session events: " + ", ".join(describe(event) for event in events))


def main(argv=None):
    parser = argparse.ArgumentParser(prog="backtest-reconcile", description="Reconstruct balances and compare reported EOD snapshots.")
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    parser.add_argument("directory", help="directory containing the account CSVs")
    parser.add_argument("--initial-cash", required=True, help="opening cash before the first event")
    parser.add_argument("--snapshots", help="alternative reported snapshots CSV")
    parser.add_argument("--no-corporate-actions", action="store_true", help="declare an empty corporate-action history")
    parser.add_argument("--price-basis", choices=["raw"], help="declare raw prices for the whole file")
    tolerance = parser.add_mutually_exclusive_group()
    tolerance.add_argument("--money-tolerance", default="0.01", help="absolute tolerance, inclusive (default 0.01)")
    tolerance.add_argument("--strict", action="store_true", help="require exact money equality")
    parser.add_argument("--json", action="store_true", help="print the full machine-readable report")
    args = parser.parse_args(argv)
    try:
        report = reconcile(args.directory, initial_cash=args.initial_cash,
                           money_tolerance="0" if args.strict else args.money_tolerance,
                           snapshots_path=args.snapshots, no_corporate_actions=args.no_corporate_actions,
                           price_basis=args.price_basis)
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
                print_events(record["events"])
        fill = report["first_invalid_fill"]
        if fill:
            print(f"Replay stopped on {fill['date']} at fill {fill['trade_id']} ({fill['symbol']}): "
                  + ", ".join(fill["reasons"]))
            print(f"  Cash: {fill['cash_before']} -> {fill['cash_if_applied']} if applied; "
                  f"outstanding receivables: {fill['receivables_before']}")
            print(f"  Shares: {fill['quantity_before']} -> {fill['quantity_if_applied']} if applied")
            print_events(fill["events"])
            print(f"  Compared {report['snapshot_count']} of {report['reported_snapshot_count']} reported snapshots")
        action = report["first_invalid_action"]
        if action:
            symbols = action["symbol"]
            if action["successor"]:
                symbols += f" -> {action['successor']}"
            print(f"Replay stopped on {action['date']} at {action['kind']} {action['action_id']} "
                  f"({symbols}): {action['reason']}")
            print(f"  Compared {report['snapshot_count']} of {report['reported_snapshot_count']} reported snapshots")
        flow = report["first_invalid_cash_flow"]
        if flow:
            print(f"Replay stopped on {flow['date']} at {flow['kind']} {flow['flow_id']}: {flow['reason']}")
            print(f"  Cash: {flow['cash_before']} -> {flow['cash_if_applied']} if applied")
            print_events(flow["events"])
        for key, label in (("trailing_fills", "fills"), ("trailing_cash_flows", "cash flows")):
            trailing = report[key]
            if trailing:
                print(f"{trailing['count']} {label} after the final reported snapshot ({report['last_snapshot_date']}); "
                      f"unreconciled dates: {trailing['first_date']} to {trailing['last_date']}")
    return {"match": 0, "mismatch": 1, "unresolved": 3}[report["status"]]

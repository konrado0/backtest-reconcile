import csv
import io
from contextlib import redirect_stdout
from datetime import date
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from backtest_reconcile import InputError, reconcile, reconcile_records
from backtest_reconcile.cli import main


EXAMPLES = Path(__file__).resolve().parents[1] / "examples"
DAY = "2025-01-02"


def csv_rows(path):
    with path.open(newline="", encoding="utf-8") as stream:
        yield from csv.DictReader(stream)


def csv_file(path, header, *rows):
    with path.open("w", newline="", encoding="utf-8") as stream:
        writer = csv.writer(stream)
        writer.writerow(header.split(","))
        writer.writerows(rows)


def check(**changes):
    args = dict(initial_cash="100", trades=[], actions=[], snapshots=[{"date": DAY, "cash": 100}])
    args.update(changes)
    return reconcile_records(**args)


def flow(ident, kind, amount, on=DAY):
    return {"date": on, "flow_id": ident, "kind": kind, "amount": amount}


class RecordsTests(unittest.TestCase):
    def test_generators_and_csv_are_identical_for_shipped_examples(self):
        for name in ("dividend", "backtrader"):
            path = EXAMPLES / name
            report = reconcile_records(initial_cash=10000, trades=csv_rows(path / "trades.csv"),
                                       actions=csv_rows(path / "corporate_actions.csv"), prices=csv_rows(path / "prices.csv"),
                                       snapshots=csv_rows(path / "reported_snapshots.csv"))
            self.assertEqual(report, reconcile(path, initial_cash=10000))

    def test_window_with_dividend_flows_and_sale(self):
        report = check(initial_cash=5, opening_positions={"ABC": Decimal("2.5")},
                       actions=[dict(action_id="D", symbol="ABC", kind="cash_dividend", ex_date=DAY,
                                     pay_date="2025-01-03", cash_per_share=2)],
                       cash_flows=[flow("W", "withdrawal", 8, "2025-01-03"), flow("I", "interest", "0.25", "2025-01-03"),
                                   flow("F", "fee", 1, "2025-01-03")],
                       trades=[dict(date=DAY, trade_id="S", symbol="ABC", quantity="-1.5", price=10, fee=0)],
                       prices=[dict(date=DAY, symbol="ABC", close=10), dict(date="2025-01-03", symbol="ABC", close=10)],
                       price_basis="raw", snapshots=[dict(date=date.fromisoformat(DAY), cash=20, receivables=5, equity=35),
                                                   dict(date="2025-01-03", cash="16.25", receivables=0, equity="26.25")])
        self.assertEqual(report["status"], "match")
        self.assertEqual([e["kind"] for e in report["snapshots"][1]["events"]], ["dividend_payment","withdrawal","interest","fee"])

    def test_record_validation_retains_row_labels_and_rejects_floats(self):
        for bad in ([dict(date=DAY, cash=0.1)], [dict(date=DAY, cash="1", unexpected=1)], [1], [dict(date=DAY)]):
            with self.subTest(row=bad), self.assertRaisesRegex(InputError, "snapshots:1"):
                check(snapshots=iter(bad))
        for opening in ([dict(symbol="A", quantity=-1)], [dict(symbol="A", quantity=1)] * 2):
            with self.assertRaisesRegex(InputError, "opening_positions"):
                check(opening_positions=opening)
        with self.assertRaisesRegex(InputError, "cash_flows:2"):
            check(cash_flows=[flow("D", "deposit", 1), flow("D", "withdrawal", 1)])

    def test_failures_and_coverage_for_flows(self):
        report = check(cash_flows=[flow("I", "interest", -1), flow("W", "withdrawal", 100)])
        self.assertEqual(report["status"], "mismatch")
        self.assertEqual(report["first_invalid_cash_flow"]["cash_if_applied"], "-1")
        self.assertEqual(report["first_invalid_cash_flow"]["events"][0]["id"], "I")
        report = check(cash_flows=[flow("D", "deposit", 10, "2025-01-03")])
        self.assertEqual(report["status"], "unresolved")
        self.assertEqual(report["trailing_cash_flows"]["count"], 1)

    def test_csv_shortcuts_and_explicit_price_basis(self):
        with TemporaryDirectory() as temp:
            directory = Path(temp)
            csv_file(directory/"trades.csv", "date,trade_id,symbol,quantity,price,fee", (DAY,"B","ABC",2,10,0))
            csv_file(directory/"reported_snapshots.csv", "date,cash", (DAY,0))
            csv_file(directory/"cash_flows.csv", "date,flow_id,kind,amount", (DAY,"D","deposit",20))
            csv_file(directory/"opening_positions.csv", "symbol,quantity", ("ABC",3))
            with self.assertRaisesRegex(InputError, "corporate_actions.csv"):
                reconcile(directory, initial_cash=0)
            report = reconcile(directory, initial_cash=0, no_corporate_actions=True)
            self.assertEqual(report["status"], "match")
            self.assertEqual(report["snapshots"][0]["positions"], {"ABC": "5"})
            self.assertIsNone(report["snapshots"][0]["reconstructed"]["equity"])
            csv_file(directory/"reported_snapshots.csv", "date,cash,equity", (DAY,0,50))
            with self.assertRaisesRegex(InputError, "prices.csv"):
                reconcile(directory, initial_cash=0, no_corporate_actions=True)
            csv_file(directory/"prices.csv", "date,symbol,close", (DAY,"ABC",10))
            with self.assertRaisesRegex(InputError, "basis"):
                reconcile(directory, initial_cash=0, no_corporate_actions=True)
            with redirect_stdout(io.StringIO()):
                self.assertEqual(main([temp,"--initial-cash","0","--no-corporate-actions","--price-basis","raw"]), 0)
            csv_file(directory/"prices.csv", "date,symbol,close,basis", (DAY,"ABC",10,"adjusted"))
            with self.assertRaisesRegex(InputError, "raw"):
                reconcile(directory, initial_cash=0, no_corporate_actions=True, price_basis="raw")
            csv_file(directory/"corporate_actions.csv","action_id,symbol,kind,effective_date,ratio",("S","XYZ","split",DAY,2))
            with self.assertRaisesRegex(InputError, "conflicts"):
                reconcile(directory, initial_cash=0, no_corporate_actions=True, price_basis="raw")

    def test_invalid_fill_lists_prior_session_events_in_json_and_cli(self):
        with TemporaryDirectory() as temp:
            directory = Path(temp)
            csv_file(directory/"opening_positions.csv","symbol,quantity",("ABC",100))
            csv_file(directory/"corporate_actions.csv","action_id,symbol,kind,effective_date,ratio",("R1","ABC","reverse_split",DAY,"0.5"))
            csv_file(directory/"trades.csv","date,trade_id,symbol,quantity,price,fee",(DAY,"S","ABC",-100,2,0))
            csv_file(directory/"reported_snapshots.csv","date,cash",(DAY,200))
            bad = reconcile(directory, initial_cash=0)["first_invalid_fill"]
            self.assertEqual(Decimal(bad["quantity_before"]), 50)
            self.assertEqual(bad["events"], [dict(kind="reverse_split",id="R1",symbol="ABC")])
            out = io.StringIO()
            with redirect_stdout(out):
                self.assertEqual(main([temp,"--initial-cash","0"]), 1)
            self.assertIn("reverse_split R1 (ABC)", out.getvalue())

    def test_merger_cli_identifies_successor(self):
        with TemporaryDirectory() as temp:
            directory = Path(temp)
            csv_file(directory/"opening_positions.csv","symbol,quantity",("ABC",3))
            csv_file(directory/"corporate_actions.csv","action_id,symbol,kind,effective_date,ratio,successor",
                     ("D","XYZ","delisting","2025-01-01","",""), ("M","ABC","merger",DAY,1,"XYZ"))
            csv_file(directory/"trades.csv","date,trade_id,symbol,quantity,price,fee")
            csv_file(directory/"reported_snapshots.csv","date,cash",(DAY,20))
            out = io.StringIO()
            with redirect_stdout(out):
                self.assertEqual(main([temp,"--initial-cash","20"]), 3)
            self.assertIn("merger M (ABC -> XYZ)", out.getvalue())

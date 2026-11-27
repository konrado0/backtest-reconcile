import csv
import io
import json
import shutil
import tempfile
import unittest
from decimal import Decimal, Inexact, localcontext
from contextlib import redirect_stdout, redirect_stderr
from pathlib import Path

from backtest_reconcile import InputError, reconcile
from backtest_reconcile.cli import main

EXAMPLES = Path(__file__).resolve().parents[1] / "examples"


def write(path, content):
    path.write_text(content.strip() + "\n", encoding="utf-8")


class ReconciliationTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.case = Path(temp.name) / "bundle"
        shutil.copytree(EXAMPLES / "dividend", self.case)

    def run_case(self, **kwargs):
        return reconcile(self.case, initial_cash="10000", **kwargs)

    def test_actual_backtrader_export_and_one_damaged_snapshot(self):
        case = EXAMPLES / "backtrader"
        reference = reconcile(case, initial_cash="10000", money_tolerance=0)
        self.assertEqual(reference["status"], "match")
        self.assertEqual(reference["snapshot_count"], 4)
        self.assertEqual(Decimal(reference["snapshots"][-1]["reconstructed"]["cash"]), Decimal("10037.96"))
        with (case / "reported_snapshots.csv").open() as file:
            rows = list(csv.DictReader(file))
        rows[2]["cash"] = "9004.00"
        changed = self.case / "external_modified.csv"
        with changed.open("w", newline="") as file:
            writer = csv.DictWriter(file, fieldnames=rows[0])
            writer.writeheader()
            writer.writerows(rows)
        first = reconcile(case, initial_cash="10000", snapshots_path=changed)["first_divergence"]
        self.assertEqual(first["date"], "2024-06-05")
        self.assertEqual(Decimal(first["fields"]["cash"]["delta"]), 5)
        self.assertEqual(first["fields"]["equity"]["status"], "match")
        self.assertEqual(first["events"], [])

    def test_dividend_survives_sale_on_ex_date_and_settles_on_pay_date(self):
        report = self.run_case(money_tolerance=0)
        self.assertEqual(report["status"], "match")
        claims = [r["reconstructed"]["receivables"] for r in report["snapshots"]]
        self.assertEqual(claims, ["0", "100", "100", "0"])

    def test_optional_field_and_unchanged_equity(self):
        file = self.case / "early_cash.csv"
        first = self.run_case(snapshots_path=file)["first_divergence"]
        self.assertEqual(first["date"], "2024-06-04")
        self.assertEqual(first["fields"]["cash"]["delta"], "100")
        self.assertEqual(first["fields"]["equity"]["delta"], "0")
        self.assertNotIn("receivables", first["fields"])
        self.assertEqual(first["reconstructed"]["receivables"], "100")
        self.assertEqual([e["kind"] for e in first["events"]], ["cash_dividend", "fill"])
        write(file, "date,cash,equity,receivables\n2024-06-04,10000,10000,0")
        first = self.run_case(snapshots_path=file)["first_divergence"]
        self.assertEqual(first["fields"]["receivables"]["delta"], "-100")

    def test_known_withholding_is_accrued_net_and_equity_is_stable_at_payment(self):
        write(self.case / "trades.csv", """date,trade_id,symbol,quantity,price,fee
2024-06-03,B1,ABC,100,10,0
2024-06-04,B2,ABC,50,9,0""")
        write(self.case / "corporate_actions.csv", """action_id,symbol,kind,ex_date,pay_date,cash_per_share,withholding_rate
D1,ABC,cash_dividend,2024-06-04,2024-06-07,1,0.15""")
        write(self.case / "prices.csv", "date,symbol,close,basis\n2024-06-04,ABC,9,raw\n2024-06-07,ABC,9,raw")
        write(self.case / "reported_snapshots.csv", """date,cash,receivables,equity
2024-06-04,8550,85,9985
2024-06-07,8635,0,9985""")
        self.assertEqual(self.run_case(money_tolerance=0)["status"], "match")

    def test_same_day_entitlement_then_payment_then_trade(self):
        file = self.case / "corporate_actions.csv"
        write(file, file.read_text().replace("2024-06-07", "2024-06-04"))
        write(self.case / "reported_snapshots.csv", "date,cash,equity,receivables\n2024-06-04,10000,10000,0")
        self.assertEqual(self.run_case()["status"], "match")

    def test_inclusive_money_tolerance_and_strict_mode(self):
        file = self.case / "reported_snapshots.csv"
        write(file, "date,cash\n2024-06-03,9000.01\n2024-06-07,10000")
        self.assertEqual(self.run_case()["status"], "match")
        self.assertEqual(self.run_case(money_tolerance="0")["status"], "mismatch")
        write(file, "date,cash\n2024-06-03,9000.011\n2024-06-07,10000")
        self.assertEqual(self.run_case()["status"], "mismatch")

    def test_equity_only_cannot_detect_cash_error(self):
        write(self.case / "reported_snapshots.csv", "date,equity\n2024-06-04,10000")
        record, = self.run_case()["snapshots"]
        self.assertEqual(set(record["fields"]), {"equity"})
        self.assertEqual(record["fields"]["equity"]["status"], "match")

    def test_missing_quote_keeps_position_without_carrying_a_price(self):
        write(self.case / "trades.csv", "date,trade_id,symbol,quantity,price,fee\n2024-06-03,B1,ABC,100,10,0")
        write(self.case / "reported_snapshots.csv", "date,cash,equity\n2024-06-05,9000,10000")
        report = self.run_case()
        self.assertEqual(report["status"], "unresolved")
        record = report["first_unresolved"]
        self.assertEqual(record["unpriced"], ["ABC"])
        self.assertIsNone(record["reconstructed"]["equity"])
        self.assertEqual(record["fields"]["cash"]["status"], "match")
        write(self.case / "reported_snapshots.csv", "date,cash,equity\n2024-06-05,9010,10000")
        report = self.run_case()
        self.assertEqual(report["status"], "mismatch")
        self.assertEqual(report["first_unresolved"]["date"], report["first_divergence"]["date"])

    def test_split_merger_then_cash_takeover(self):
        write(self.case / "trades.csv", "date,trade_id,symbol,quantity,price,fee\n2024-06-03,B1,ABC,10,10,1")
        write(self.case / "corporate_actions.csv", """action_id,symbol,kind,effective_date,ratio,successor,cash_per_share
A,ABC,split,2024-06-04,2,,
B,ABC,merger,2024-06-05,0.5,XYZ,
C,XYZ,cash_takeover,2024-06-06,,,12""")
        write(self.case / "prices.csv", "date,symbol,close,basis\n2024-06-04,ABC,5,raw\n2024-06-05,XYZ,11,raw")
        write(self.case / "reported_snapshots.csv", "date,equity\n2024-06-04,9999\n2024-06-05,10009\n2024-06-06,10019")
        self.assertEqual(self.run_case(money_tolerance=0)["status"], "match")

    def test_delisting_ignores_quotes_until_explicit_payout(self):
        write(self.case / "trades.csv", "date,trade_id,symbol,quantity,price,fee\n2024-06-03,B1,ABC,100,10,0")
        write(self.case / "corporate_actions.csv", """action_id,symbol,kind,effective_date,cash_per_share
D,ABC,delisting,2024-06-04,
P,ABC,cash_takeover,2024-06-07,5""")
        write(self.case / "reported_snapshots.csv", "date,equity\n2024-06-04,9000\n2024-06-07,9500")
        report = self.run_case()
        self.assertEqual(report["first_unresolved"]["positions"], {"ABC": "100"})
        self.assertEqual(report["snapshots"][-1]["fields"]["equity"]["status"], "match")

    def test_clock_and_arithmetic_independent_of_callers_decimal_context(self):
        with localcontext() as caller:
            caller.prec = 2
            caller.traps[Inexact] = True
            self.assertEqual(self.run_case(money_tolerance=0)["status"], "match")
            self.assertEqual(caller.prec, 2)
            self.assertTrue(caller.traps[Inexact])

    def test_unsupported_or_incomplete_inputs(self):
        variants = [
            ("prices.csv", "date,symbol,close,basis\n2024-06-03,ABC,10,adjusted"),
            ("reported_snapshots.csv", "date,cash\n2024-06-03,NaN"),
            ("reported_snapshots.csv", "date,cash\n2024-06-03,"),
            ("reported_snapshots.csv", "date,cash\n2024-06-03,1\n2024-06-03,2"),
            ("corporate_actions.csv", "action_id,symbol,kind,ex_date,pay_date,cash_per_share\nD,ABC,cash_dividend,2024-06-04,2024-06-03,1"),
            ("corporate_actions.csv", "action_id,symbol,kind,effective_date,ratio\nA,ABC,split,2024-06-04,2\nB,ABC,split,2024-06-04,3"),
            ("trades.csv", "date,trade_id,symbol,quantity,price,fee\n2024-06-03,F,ABC,1,10,0\n2024-06-04,F,ABC,2,10,0"),
        ]
        for filename, body in variants:
            with self.subTest(filename=filename, contents=body):
                path = self.case / filename
                old = path.read_bytes()
                try:
                    write(path, body)
                    with self.assertRaises(InputError):
                        self.run_case()
                finally:
                    path.write_bytes(old)

    def test_spending_pending_dividend_preserves_prior_divergence_and_cli_evidence(self):
        with (self.case / "trades.csv").open("a") as file:
            file.write("2024-06-05,B2,XYZ,1,9950,0\n")
        args = [str(self.case), "--initial-cash", "10000", "--snapshots", str(self.case / "early_cash.csv")]
        output = io.StringIO()
        with redirect_stdout(output):
            self.assertEqual(main(args + ["--json"]), 1)
        report = json.loads(output.getvalue())
        self.assertEqual(report["status"], "mismatch")
        self.assertEqual(report["first_divergence"]["date"], "2024-06-04")
        self.assertEqual([r["date"] for r in report["snapshots"]], ["2024-06-03", "2024-06-04"])
        self.assertEqual((report["snapshot_count"], report["reported_snapshot_count"]), (2, 4))
        self.assertEqual(report["first_invalid_fill"], {
            "date": "2024-06-05", "trade_id": "B2", "symbol": "XYZ", "reasons": ["insufficient_cash"],
            "cash_before": "9900", "cash_if_applied": "-50", "quantity_before": "0",
            "quantity_if_applied": "1", "receivables_before": "100", "events": []})
        output = io.StringIO()
        with redirect_stdout(output):
            self.assertEqual(main(args), 1)
        self.assertIn("fill S1 (ABC)", output.getvalue())
        self.assertIn("B2 (XYZ)", output.getvalue())

    def test_first_trade_oversell_is_a_mismatch_without_any_snapshot(self):
        write(self.case / "trades.csv", "date,trade_id,symbol,quantity,price,fee\n2024-06-03,F,ABC,-1,10,0")
        report = self.run_case()
        self.assertEqual(report["status"], "mismatch")
        self.assertEqual(report["snapshots"], [])
        self.assertIsNone(report["first_divergence"])
        self.assertEqual(report["first_invalid_fill"]["reasons"], ["insufficient_position"])

    def test_terminal_state_before_first_purchase_across_an_irrelevant_event(self):
        write(self.case / "corporate_actions.csv", """action_id,symbol,kind,effective_date,ratio
A,ABC,delisting,2024-06-03,
B,UNHELD,split,2024-06-03,2""")
        fill = self.run_case()["first_invalid_fill"]
        self.assertEqual((fill["date"], fill["trade_id"], fill["reasons"]), ("2024-06-03", "B1", ["terminal_security"]))

    def test_market_wide_actions_and_zero_entitlements(self):
        write(self.case / "corporate_actions.csv", """action_id,symbol,kind,ex_date,pay_date,cash_per_share
D1,ABC,cash_dividend,2024-06-04,2024-06-07,1
D2,OTHER,cash_dividend,2024-06-04,2024-06-07,1
D3,OTHER,cash_dividend,2024-06-04,2024-06-07,2
D4,ABC,cash_dividend,2024-06-05,2024-06-07,3""")
        report = self.run_case()
        self.assertEqual(report["status"], "match")
        action_ids = [e["id"] for row in report["snapshots"] for e in row["events"] if e["kind"] != "fill"]
        self.assertEqual(action_ids, ["D1", "D1"])

    def test_successor_chain_keeps_actions_without_direct_fills(self):
        write(self.case / "trades.csv", "date,trade_id,symbol,quantity,price,fee\n2024-06-03,B,ABC,10,10,0")
        write(self.case / "corporate_actions.csv", """action_id,symbol,kind,effective_date,ratio,successor,cash_per_share
C,ZZZ,cash_takeover,2024-06-07,,,20
B,XYZ,merger,2024-06-06,2,ZZZ,
A,ABC,merger,2024-06-04,1,XYZ,""")
        write(self.case / "reported_snapshots.csv", "date,cash,equity\n2024-06-07,10300,10300")
        self.assertEqual(self.run_case(money_tolerance=0)["status"], "match")

    def test_bad_csv_still_returns_cli_exit_two(self):
        write(self.case / "trades.csv", "date,trade_id,symbol,quantity,price,fee\n2024-06-03,F,ABC,nan,10,0")
        with redirect_stderr(io.StringIO()):
            self.assertEqual(main([str(self.case), "--initial-cash", "10000"]), 2)


if __name__ == "__main__":
    unittest.main()

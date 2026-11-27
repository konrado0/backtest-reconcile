import subprocess
import sys
import unittest
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory

from backtest_reconcile import InputError, __version__, reconcile


class ReviewCases(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.trades = ["date,trade_id,symbol,quantity,price,fee", "2024-06-03,F1,ABC,1,10,0"]
        self.actions = ["action_id,symbol,kind,effective_date,ratio,cash_per_share"]
        self.marks = ["date,symbol,close,basis", "2024-06-03,ABC,10,raw"]
        self.nav = ["date,cash,equity", "2024-06-03,90,100"]
        self.save()

    def save(self):
        for name, rows in (("trades", self.trades), ("corporate_actions", self.actions),
                           ("prices", self.marks), ("reported_snapshots", self.nav)):
            (self.root / f"{name}.csv").write_text("\n".join(rows) + "\n", encoding="utf-8")

    def replay(self):
        return reconcile(self.root, initial_cash="100")

    def test_fill_beyond_last_snapshot_has_coverage_and_is_checked(self):
        self.trades.append("2024-06-04,F2,ABC,1,10,0")
        self.save()
        report = self.replay()
        self.assertEqual(report["status"], "unresolved")
        self.assertEqual(report["trailing_fills"], {"count": 1, "first_date": "2024-06-04", "last_date": "2024-06-04"})
        self.assertEqual(report["snapshot_count"], 1)
        self.trades[-1] = "2024-06-04,F2,ABC,100000,10,0"
        self.save()
        report = self.replay()
        self.assertEqual(report["status"], "mismatch")
        self.assertEqual(report["first_invalid_fill"]["trade_id"], "F2")

    def test_future_pay_date_alone_leaves_completed_window_matched(self):
        self.actions = ["action_id,symbol,kind,ex_date,pay_date,cash_per_share",
                        "D1,ABC,cash_dividend,2024-06-04,2024-06-10,1"]
        self.marks.append("2024-06-04,ABC,9,raw")
        self.nav.append("2024-06-04,90,100")
        self.save()
        report = self.replay()
        self.assertEqual(report["status"], "match")
        self.assertEqual(Decimal(report["snapshots"][-1]["reconstructed"]["receivables"]), 1)

    def test_external_input_exceptions_have_location(self):
        prices = self.root / "prices.csv"
        for value, location in (("date,symbol,close,basis\n2024-02-30,ABC,10,raw\n", "prices.csv:2"),
                                ('date,symbol,close,basis\n"broken', "prices.csv:2"),
                                (None, "prices.csv")):
            with self.subTest(value=value):
                if value is None:
                    prices.unlink()
                else:
                    prices.write_text(value, encoding="utf-8")
                with self.assertRaisesRegex(InputError, location):
                    self.replay()

    def test_confirmed_zero_settlement_releases_unpriced_shares(self):
        self.actions.extend(["D1,ABC,delisting,2024-06-04,,", "Z1,ABC,cash_takeover,2024-06-05,,0"])
        self.nav.extend(["2024-06-04,90,90", "2024-06-05,90,90"])
        self.save()
        report = self.replay()
        self.assertEqual(report["first_unresolved"]["date"], "2024-06-04")
        self.assertEqual(report["snapshots"][-1]["fields"]["equity"]["status"], "match")
        self.assertEqual(report["snapshots"][-1]["positions"], {})

    def test_action_conflict_preserves_earlier_results(self):
        self.actions.extend(["D1,ABC,delisting,2024-06-04,,", "S1,ABC,split,2024-06-05,2,"])
        self.nav.extend(["2024-06-04,90,90", "2024-06-05,90,90"])
        self.save()
        for day_one_cash, status in [("90", "unresolved"), ("91", "mismatch")]:
            with self.subTest(day_one_cash=day_one_cash):
                self.nav[1] = f"2024-06-03,{day_one_cash},100"
                self.save()
                report = self.replay()
                self.assertEqual(report["status"], status)
                self.assertEqual(report["first_invalid_action"]["action_id"], "S1")
                self.assertEqual(report["first_unresolved"]["date"], "2024-06-04")
                self.assertEqual(report["snapshot_count"], 2)
                self.assertEqual(report["reported_snapshot_count"], 3)
                if status == "mismatch":
                    self.assertEqual(report["first_divergence"]["date"], "2024-06-03")

    def test_reverse_split_direction_and_quantity(self):
        self.actions.append("S,ABC,reverse_split,2024-06-04,0.25,")
        self.marks.append("2024-06-04,ABC,40,raw")
        self.nav.append("2024-06-04,90,100")
        self.save()
        report = self.replay()
        self.assertEqual(report["status"], "match")
        self.assertEqual(Decimal(report["snapshots"][-1]["positions"]["ABC"]), Decimal("0.25"))
        for ratio in ("1", "4"):
            with self.subTest(ratio=ratio):
                self.actions[-1] = f"S,ABC,reverse_split,2024-06-04,{ratio},"
                self.save()
                with self.assertRaises(InputError):
                    self.replay()

    def test_stale_action_after_sale_keeps_dividend_and_terminal_state(self):
        self.trades.append("2024-06-04,S1,ABC,-1,9,0")
        self.actions = ["action_id,symbol,kind,effective_date,ex_date,pay_date,cash_per_share,ratio",
                        "DIV,ABC,cash_dividend,,2024-06-04,2024-06-07,1,",
                        "END,ABC,delisting,2024-06-05,,,,",
                        "OLD,ABC,split,2024-06-06,,,,2"]
        self.nav.extend(["2024-06-04,99,100", "2024-06-06,99,100", "2024-06-07,100,100"])
        self.save()
        report = self.replay()
        self.assertEqual((report["status"], report["snapshot_count"]), ("match", 4))
        self.assertIsNone(report["first_invalid_action"])
        self.assertEqual(report["snapshots"][2]["events"], [])
        self.assertEqual(report["snapshots"][3]["events"][0]["kind"], "dividend_payment")
        self.trades.append("2024-06-07,B2,ABC,1,10,0")
        self.save()
        self.assertEqual(self.replay()["first_invalid_fill"]["reasons"], ["terminal_security"])

    def test_merger_into_terminal_successor_respects_source_exposure(self):
        self.actions = ["action_id,symbol,kind,effective_date,ratio,successor",
                        "D,XYZ,delisting,2024-06-04,,", "M,ABC,merger,2024-06-05,1,XYZ"]
        self.nav.append("2024-06-05,100,100")
        self.save()
        self.assertEqual(self.replay()["first_invalid_action"]["action_id"], "M")
        self.trades.extend(["2024-06-04,S,ABC,-1,10,0", "2024-06-05,B,ABC,1,10,0"])
        self.save()
        report = self.replay()
        self.assertIsNone(report["first_invalid_action"])
        self.assertEqual(report["first_invalid_fill"]["reasons"], ["terminal_security"])

    def test_numeric_separators_rejected_in_csv_and_initial_cash(self):
        self.trades[1] = "2024-06-03,F1,ABC,1,1_0,0"
        self.save()
        with self.assertRaisesRegex(InputError, "trades.csv:2"):
            self.replay()
        with self.assertRaisesRegex(InputError, "9_000"):
            reconcile(self.root, initial_cash="9_000")

    def test_module_version_uses_public_command_name(self):
        command = [sys.executable, "-m", "backtest_reconcile", "--version"]
        self.assertEqual(subprocess.check_output(command, text=True).strip(), f"backtest-reconcile {__version__}")

import unittest
from datetime import date, timedelta
from decimal import Decimal

from hypothesis import given, strategies as st

from backtest_reconcile import reconcile_records


units = st.decimals(min_value=1, max_value=100, places=3, allow_nan=False, allow_infinity=False)
prices = st.decimals(min_value=1, max_value=200, places=2, allow_nan=False, allow_infinity=False)
fees = st.decimals(min_value=0, max_value=10, places=2, allow_nan=False, allow_infinity=False)


class AccountingProperties(unittest.TestCase):
    @given(quantity=units, price=prices, dividend=prices, cash=fees)
    def test_equity_includes_cash_claims_and_every_marked_position(self, quantity, price, dividend, cash):
        today = "2025-01-02"
        actions = [dict(action_id="DIV", symbol="A", kind="cash_dividend", ex_date=today,
                        pay_date="2025-01-07", cash_per_share=dividend)]
        marks = [dict(date=today, symbol="A", close=price), dict(date=today, symbol="B", close=2*price)]
        claim = quantity * dividend
        equity = cash + claim + quantity * price + 3 * 2 * price
        report = reconcile_records(initial_cash=cash, opening_positions={"A": quantity, "B": 3},
                                   trades=[], actions=actions, prices=marks, price_basis="raw",
                                   snapshots=[dict(date=today, cash=cash, receivables=claim, equity=equity)], money_tolerance=0)
        self.assertEqual(report["status"], "match")
        balances = report["snapshots"][0]["reconstructed"]
        self.assertEqual(Decimal(balances["equity"]), equity)

    @given(fills=st.lists(st.tuples(st.booleans(), units, prices, fees), min_size=1, max_size=12))
    def test_replay_of_feasible_fills_matches_every_reported_balance(self, fills):
        cash, quantity = Decimal(300000), Decimal(1500)
        trades, marks, snapshots = [], [], []
        for i, (buy, amount, price, fee) in enumerate(fills):
            on = date(2025, 1, 1) + timedelta(days=i)
            signed = amount if buy else -amount
            trades.append(dict(date=on, symbol="A", trade_id=str(i), quantity=signed, price=price, fee=fee))
            quantity += signed
            cash -= signed * price + fee
            close = price + 1
            marks.append(dict(date=on, symbol="A", close=close, basis="raw"))
            snapshots.append(dict(date=on, cash=cash, equity=cash + quantity * close))
        report = reconcile_records(initial_cash=300000, opening_positions={"A": 1500}, trades=trades,
                                   actions=[], prices=marks, snapshots=snapshots, money_tolerance=0)
        self.assertEqual((report["status"], report["snapshot_count"]), ("match", len(fills)))
        replayed = [dict(date=r["date"], **r["reconstructed"]) for r in report["snapshots"]]
        second = reconcile_records(initial_cash=300000, opening_positions={"A": 1500}, trades=trades,
                                   actions=[], prices=marks, snapshots=replayed, money_tolerance=0)
        self.assertEqual(second["status"], "match")

    @given(quantity=units, ratio=st.sampled_from([2, 4, 5, 8, 10, 16, 20, 25, 40, 50, 100, 125]))
    def test_split_and_exact_inverse_restore_quantity(self, quantity, ratio):
        actions = [dict(action_id="A", symbol="X", kind="split", effective_date="2025-01-02", ratio=ratio),
                   dict(action_id="B", symbol="X", kind="reverse_split", effective_date="2025-01-03",
                        ratio=Decimal(1) / ratio)]
        report = reconcile_records(initial_cash=0, opening_positions={"X": quantity}, trades=[], actions=actions,
                                   snapshots=[dict(date="2025-01-02", cash=0), dict(date="2025-01-03", cash=0)])
        self.assertEqual(report["status"], "match")
        self.assertEqual([Decimal(r["positions"]["X"]) for r in report["snapshots"]], [quantity * ratio, quantity])

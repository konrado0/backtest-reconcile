# backtest-reconcile

Reconstruct portfolio balances from executed trades and corporate actions, and find the first snapshot where your backtest disagrees.

A backtest can report the right equity every day and still spend a dividend before it is paid. This offline Python library accepts iterables of records or CSV files, computes cash, positions and dividend receivables independently, and compares the balances your backtester exported. Python 3.11+; standard library at runtime.

## Install

```sh
python -m pip install backtest-reconcile
```

## Find a mismatch in Python

Run this example in a Python session. The account holds 100 shares on the ex-date and earns $1 per share. Its backtester reports the right total equity but makes the dividend available as cash three days early.

```python
from backtest_reconcile import reconcile_records

report = reconcile_records(
    initial_cash=0,
    opening_positions={"ABC": 100},
    trades=[],
    actions=[{"action_id": "D1", "symbol": "ABC", "kind": "cash_dividend",
              "ex_date": "2024-06-04", "pay_date": "2024-06-07", "cash_per_share": "1"}],
    prices=[{"date": "2024-06-04", "symbol": "ABC", "close": "9", "basis": "raw"}],
    snapshots=[{"date": "2024-06-04", "cash": "100", "equity": "1000"}],
)

first = report["first_divergence"]
print(first["date"], first["fields"]["cash"]["delta"], first["fields"]["equity"]["status"])
# 2024-06-04 100 match
```

On June 4, the account has $900 in stock, a $100 dividend receivable and $0 in cash. The $100 cash discrepancy would be invisible in its equity curve.

## Try the CLI on CSV files

For your own export, run `backtest-reconcile path/to/export --initial-cash 10000`. The [example CSV files](https://github.com/konrado0/backtest-reconcile/tree/v0.2.0/examples) are in the repository. To run the two examples after installing with pip, clone their version and run the CLI from the checkout.

```sh
git clone --depth 1 --branch v0.2.0 https://github.com/konrado0/backtest-reconcile.git
cd backtest-reconcile
backtest-reconcile examples/backtrader --initial-cash 10000 --strict
backtest-reconcile examples/dividend --initial-cash 10000 --snapshots examples/dividend/early_cash.csv
```

The Backtrader example matches four actual Backtrader snapshots, including both trading commissions. The dividend example finds this discrepancy in a hand-calculated example:

```text
First observed mismatch: 2024-06-04
  cash: mismatch | expected 9900, reported 10000, delta 100
  equity: match | expected 10000, reported 10000, delta 0
  Reconstructed: cash=9900, receivables=100, equity=10000
  Session events: cash_dividend D1 (ABC), fill S1 (ABC)
```

The account held 100 shares before the ex-date and sold them on the ex-date. It earned $100. Those dollars become available on the pay date. Use the default snapshots in the same directory to see the correct balances match. Supplying reported receivables would allow the verifier to compare that field too.

## Start with holdings and a cash deposit

Pass lists or single-pass iterables of mappings directly. This example starts with three shares, deposits cash and buys two more shares that day.

```python
from backtest_reconcile import reconcile_records

report = reconcile_records(
    initial_cash="0",
    opening_positions={"ABC": 3},
    cash_flows=[{"date": "2025-01-02", "flow_id": "D1", "kind": "deposit", "amount": "20"}],
    trades=[{"date": "2025-01-02", "trade_id": "F1", "symbol": "ABC",
             "quantity": 2, "price": "10", "fee": "0"}],
    actions=[],
    prices=[{"date": "2025-01-02", "symbol": "ABC", "close": "11"}],
    price_basis="raw",
    snapshots=[{"date": "2025-01-02", "cash": 0, "equity": "55"}],
)
assert report["status"] == "match"
```

Record keys follow the CSV schemas below. Use decimal strings, integers or `Decimal` for numeric inputs and ISO dates or Python `date` objects for session dates. An empty `actions=[]` explicitly declares an empty action history. When checking only cash or receivables, omit `prices`. The report compares each supplied field and lists any holdings with missing marks.

## Supply an export

Use one directory per account and currency. Opening cash and quantities apply immediately before the first event in the supplied window. Include only events for that window and start with zero outstanding claims. To check a quarter starting with an unpaid dividend, start the export before its ex-date. Fills immediately debit or credit trade-date cash. The account supports long-only, fully funded fractional shares. FX, margin, settlement delays and cash in lieu of fractions are outside this model.

| CSV | Columns and meaning |
| --- | --- |
| `trades.csv` | `date,trade_id,symbol,quantity,price,fee`. Use one row per fill in execution order within the session. Sales have negative quantity. Fees are nonnegative total amounts. |
| `corporate_actions.csv` | `action_id,symbol,kind` and the terms below. Use a header-only file or pass `--no-corporate-actions` to declare an empty history. The flag rejects a nonempty file. |
| `prices.csv` | `date,symbol,close,basis`. Supply a positive, unadjusted closing price for each open position on snapshot dates. Set `basis` to `raw` per row, or use `--price-basis raw` and omit the column. An explicit conflicting basis is rejected. The file is optional if no snapshot reports equity. |
| `reported_snapshots.csv` | `date` plus any of `cash,equity,receivables`. Every row needs at least one reported balance. Empty optional fields are omitted from comparison. |
| `opening_positions.csv` (optional) | `symbol,quantity`. One nonnegative opening quantity per security. Omit for a flat start. In Python use the same records or a symbol-to-quantity mapping. |
| `cash_flows.csv` (optional) | `date,flow_id,kind,amount`. Deposits, withdrawals and standalone fees use positive magnitudes. Interest accepts a signed, nonzero amount. Use kinds `deposit`, `withdrawal`, `fee`, `interest`. Leave trading commissions in the fill fee field. |

Dates are local session dates in `YYYY-MM-DD` format. Use stable security identifiers in the `symbol` field across files, unique fill and action IDs, and decimal text without thousands separators or underscores. Use one currency per account. The verifier uses the price-basis declaration and the supplied event history. A missing event shared by both inputs can go undetected.

| Action kind | Required extra columns | Accounting |
| --- | --- | --- |
| `cash_dividend` | `ex_date,pay_date,cash_per_share` | Shares held entering the ex-date earn a receivable net of the supplied `withholding_rate` (fraction, default zero). The pay date transfers that exact amount from receivables to cash. |
| `split`, `reverse_split` | `effective_date,ratio` | Multiply shares by the new-shares-per-old-share ratio. A labeled reverse split requires a ratio strictly between zero and one. |
| `merger` | `effective_date,ratio,successor` | Convert into successor shares at the supplied ratio. |
| `cash_takeover` | `effective_date,cash_per_share` | Exchange shares for the stated nonnegative amount credited that day. Enter an explicit zero only for a confirmed cancellation with zero proceeds. |
| `delisting` | `effective_date` | Keep the unpriced position visible. A later explicit cash takeover or stock merger can resolve it. |

Different kinds can share a file. Leave other kinds' terms blank. Supply the declared ex-date and payment date for an ordinary cash dividend. Special distributions with due bills require a different entitlement model.

## Timing and comparison

1. Apply effective actions and dividend entitlements before the session's fills. Action rows and IDs are validated across the input feed. Replay considers traded securities and their merger successors. Overlapping effective actions within that set require explicit ordering and raise an input error. Session event lists include actions affecting holdings and payments of existing claims.
2. Settle dividends due that day, apply booked cash flows in their input order, then apply fills in their input order. An unaffordable debit stops replay at the flow and is identified in `first_invalid_cash_flow`.
3. Mark holdings at the raw close. Reconstructed equity equals cash plus receivables plus the marked positions. A missing close or an unresolved delisting makes equity unknown. Cash and receivables can still be compared.
4. Compare the fields actually reported at end of day. Delta equals reported minus reconstructed. The absolute tolerance is inclusive and defaults to `0.01` in account currency. Use `--money-tolerance` or `--strict` for exact equality. The replay uses a local 38-digit decimal context.

The first balance discrepancy is dated to the earliest **reported snapshot** with a known mismatch. The report includes every compared field, fills and portfolio events from that session. It also identifies the first unresolved comparison independently. A cash-only match describes cash. An equity-only match cannot verify whether a dividend was spendable.

A fill that would require borrowing, selling more shares than held, or trading a terminal security stops replay before that fill. `first_invalid_fill` records the session, fill, symbol, reasons, pre-fill cash and shares, hypothetical post-fill amounts outstanding receivables and the earlier events already applied that session. Earlier comparisons remain available. `first_divergence` still refers to a compared end-of-day snapshot. `snapshot_count` counts completed comparisons and `reported_snapshot_count` counts all supplied snapshots.

The report records the last snapshot date. If later fills or cash flows exist, replay checks their feasibility, including intervening corporate actions and payments. An infeasible fill or cash flow produces a mismatch. Feasible trailing transactions leave the comparison unresolved until an end-of-day snapshot covers them. A scheduled dividend payment beyond the last snapshot alone can leave a legitimate outstanding claim.

A state conflict affecting shares still held, such as a split after an unresolved delisting, stops replay before the action. `first_invalid_action` identifies it and the report retains earlier comparisons. Status is unresolved unless a mismatch is already known. Once the account holds zero shares of a terminal security, stale actions on it are ignored. Previously earned dividends remain payable and the security remains closed to new fills. Malformed CSV or a missing input file raises `InputError` in Python (CLI exit 2).

Since version 0.1.1, dividend accrual is net when a withholding rate is supplied. Version 0.1.0 accrued a gross claim and recognized tax on payment. An export using gross accounting needs to be interpreted under that convention.

The CSV contract compares monetary balances. Reconstructed quantities appear in JSON for inspection. Matching balances can coexist with different per-security quantities. Share quantities are kept at the supplied precision, so even a fractional residual requires a price to value it.

```python
from backtest_reconcile import reconcile

report = reconcile("examples/backtrader", initial_cash="10000", money_tolerance="0")
print(report["status"], report["snapshot_count"])
```

Use `--json` for per-session results and `--version` for the installed version. CLI exit codes are 0 for a match, 1 for a balance mismatch or an infeasible fill or cash flow, 2 for invalid input, and 3 for an unresolved comparison.

## Reproduce the external export and tests

The four CSVs under `examples/backtrader` came from Backtrader 1.9.78.123 running the included strategy on synthetic daily bars. Fills, fees and snapshots come from its order and broker APIs. This example has no corporate actions. The dividend fixture is a separate hand-calculated example. Both ship without vendor data.

```sh
# Optional, in a separate environment used solely to regenerate the export
python -m pip install backtrader==1.9.78.123
python examples/export_backtrader.py ./reproduced-backtrader

# From the project root, install the test extra (Hypothesis) and run all tests
python -m pip install ".[test]"
python -m unittest discover -s tests -v
```

To build a wheel from source, run `python -m pip wheel --no-deps --wheel-dir dist .`. The package uses the MIT license.

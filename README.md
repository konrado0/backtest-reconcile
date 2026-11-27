# backtest-reconcile

Reconstruct portfolio balances from executed trades and corporate actions, and find the first snapshot where your backtest disagrees.

A backtest can report the right equity every day and still spend a dividend before it is paid. This Python library reads CSVs offline, computes cash, positions and dividend receivables independently, and compares the balances your backtester exported. Python 3.11+; standard library at runtime.

## Try the two examples

Clone the repository and install it in a Python environment:

```sh
git clone https://github.com/konrado0/backtest-reconcile.git
cd backtest-reconcile
python -m pip install .
backtest-reconcile examples/backtrader --initial-cash 10000 --strict
backtest-reconcile examples/dividend --initial-cash 10000 --snapshots examples/dividend/early_cash.csv
```

The first command matches four actual Backtrader snapshots, including both trading commissions. The second finds this discrepancy in a hand-calculated example:

```text
First observed mismatch: 2024-06-04
  cash: mismatch | expected 9900, reported 10000, delta 100
  equity: match | expected 10000, reported 10000, delta 0
  Reconstructed: cash=9900, receivables=100, equity=10000
  Session events: cash_dividend D1 (ABC), fill S1 (ABC)
```

The account held 100 shares before the ex-date and sold them on the ex-date. It earned $100. Those dollars become available on the pay date. Use the default snapshots in the same directory to see the correct balances match. Supplying reported receivables would allow the verifier to compare that field too.

## Supply an export

Use one directory per account and currency. Provide the starting cash before all input events, with zero starting shares and zero outstanding claims. Fills immediately debit or credit trade-date cash. The prototype supports long-only, fully funded accounts with fractional shares. External deposits, withdrawals, FX, margin, settlement delays and cash in lieu of fractions are outside this model.

| CSV | Columns and meaning |
| --- | --- |
| `trades.csv` | `date,trade_id,symbol,quantity,price,fee`. Use one row per fill in execution order within the session. Sales have negative quantity. Fees are nonnegative total amounts. |
| `corporate_actions.csv` | `action_id,symbol,kind` and the terms below. Use a header-only file for an independently established empty action history. |
| `prices.csv` | `date,symbol,close,basis`. Supply a positive, unadjusted closing price for each open position on snapshot dates. Set `basis` to `raw`. |
| `reported_snapshots.csv` | `date` plus any of `cash,equity,receivables`. Every row needs at least one reported balance. Empty optional fields are omitted from comparison. |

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
2. Settle dividends due that day. Process fills in their order within the CSV.
3. Mark holdings at the raw close. Reconstructed equity equals cash plus receivables plus the marked positions. A missing close or an unresolved delisting makes equity unknown. Cash and receivables can still be compared.
4. Compare the fields actually reported at end of day. Delta equals reported minus reconstructed. The absolute tolerance is inclusive and defaults to `0.01` in account currency. Use `--money-tolerance` or `--strict` for exact equality. The replay uses a local 38-digit decimal context.

The first balance discrepancy is dated to the earliest **reported snapshot** with a known mismatch. The report includes every compared field, fills and portfolio events from that session. It also identifies the first unresolved comparison independently. A cash-only match describes cash. An equity-only match cannot verify whether a dividend was spendable.

A fill that would require borrowing, selling more shares than held, or trading a terminal security stops replay before that fill. `first_invalid_fill` records the session, fill, symbol, reasons, pre-fill cash and shares, hypothetical post-fill amounts and outstanding receivables. Earlier comparisons remain available. `first_divergence` still refers to a compared end-of-day snapshot. `snapshot_count` counts completed comparisons and `reported_snapshot_count` counts all supplied snapshots.

The report records the last snapshot date. If later fills exist, replay checks their feasibility, including intervening corporate actions and payments. An infeasible fill produces a mismatch. Feasible trailing fills leave the comparison unresolved until an end-of-day snapshot covers them. A scheduled dividend payment beyond the last snapshot alone can leave a legitimate outstanding claim.

A state conflict affecting shares still held, such as a split after an unresolved delisting, stops replay before the action. `first_invalid_action` identifies it and the report retains earlier comparisons. Status is unresolved unless a mismatch is already known. Once the account holds zero shares of a terminal security, stale actions on it are ignored. Previously earned dividends remain payable and the security remains closed to new fills. Malformed CSV or a missing input file raises `InputError` in Python (CLI exit 2).

Since version 0.1.1, dividend accrual is net when a withholding rate is supplied. Version 0.1.0 accrued a gross claim and recognized tax on payment. An export using gross accounting needs to be interpreted under that convention.

The CSV contract compares monetary balances. Reconstructed quantities appear in JSON for inspection. Matching balances can coexist with different per-security quantities. Share quantities are kept at the supplied precision, so even a fractional residual requires a price to value it.

```python
from backtest_reconcile import reconcile

report = reconcile("examples/backtrader", initial_cash="10000", money_tolerance="0")
print(report["status"], report["snapshot_count"])
```

Use `--json` for per-session results and `--version` for the installed version. CLI exit codes are 0 for a match, 1 for a balance mismatch or infeasible fill, 2 for invalid input, and 3 for an unresolved comparison.

## Reproduce the external export and tests

The four CSVs under `examples/backtrader` came from Backtrader 1.9.78.123 running the included strategy on synthetic daily bars. Fills, fees and snapshots come from its order and broker APIs. This example has no corporate actions. The dividend fixture is a separate hand-calculated example. Both ship without vendor data.

```sh
# Optional, in a separate environment used solely to regenerate the export
python -m pip install backtrader==1.9.78.123
python examples/export_backtrader.py ./reproduced-backtrader

# Run with the installed verifier, from the source directory
python -m unittest discover -s tests -v
```

To build a wheel from source, run `python -m pip wheel --no-deps --wheel-dir dist .`. The package uses the MIT license.

"""CSV input contract for single-currency equity accounts."""
import csv
from collections import defaultdict
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, InvalidOperation
from pathlib import Path


class InputError(ValueError):
    """The supplied evidence is malformed or outside the supported model."""


ZERO = Decimal("0")
BALANCES = ("cash", "equity", "receivables")


def number(value):
    if isinstance(value, (bool, float)):
        raise InputError(f"Use decimal text for {value!r}")
    if isinstance(value, str) and "_" in value:
        raise InputError(f"Underscores are not allowed in decimal values: {value!r}")
    try:
        result = Decimal(value)
    except (TypeError, InvalidOperation) as error:
        raise InputError(f"Invalid decimal: {value!r}") from error
    if not result.is_finite():
        raise InputError(f"Non-finite decimal: {value!r}")
    return result


def day(value):
    result = date.fromisoformat(value)
    if result.isoformat() != value:
        raise InputError(f"Expected YYYY-MM-DD: {value!r}")
    return result


@dataclass(frozen=True)
class Trade:
    id: str
    symbol: str
    qty: Decimal
    price: Decimal
    fee: Decimal


@dataclass(frozen=True)
class Action:
    id: str
    symbol: str
    kind: str
    on: date
    pay: date | None
    amount: Decimal
    ratio: Decimal
    successor: str
    withholding: Decimal


def validated_rows(reader, required, optional):
    columns = reader.fieldnames or []
    missing = set(required) - set(columns)
    extra = set(columns) - set(required) - set(optional)
    if missing or extra or len(columns) != len(set(columns)):
        raise InputError(f"invalid header {columns!r}; missing={sorted(missing)}, extra={sorted(extra)}")
    for row in reader:
        if None in row or None in row.values():
            raise InputError("wrong number of cells")
        row = {key: value.strip() for key, value in row.items()}
        if any(not row[key] for key in required):
            raise InputError("required field is blank")
        yield row


@contextmanager
def read_rows(path, required, optional=()):
    # Keep conversion and row-level validation inside this context so API and CLI
    # errors identify the same input record, including malformed quoted CSV.
    reader = None
    try:
        with path.open(encoding="utf-8-sig", newline="") as stream:
            reader = csv.DictReader(stream, strict=True)
            yield validated_rows(reader, required, optional)
    except OSError as error:
        raise InputError(f"{path.name}: {error}") from error
    except (ValueError, csv.Error) as error:
        line = max(1, reader.reader.line_num) if reader is not None else 1
        raise InputError(f"{path.name}:{line}: {error}") from error


def unique(seen, key):
    if key in seen:
        raise InputError(f"Duplicate input: {key}")
    seen.add(key)


def parse_action(row):
    kind = row["kind"]
    policy = {
        "cash_dividend": ({"ex_date", "pay_date", "cash_per_share"}, {"withholding_rate"}),
        "split": ({"effective_date", "ratio"}, set()),
        "reverse_split": ({"effective_date", "ratio"}, set()),
        "merger": ({"effective_date", "ratio", "successor"}, set()),
        "cash_takeover": ({"effective_date", "cash_per_share"}, set()),
        "delisting": ({"effective_date"}, set()),
    }
    if kind not in policy:
        raise InputError(f"Unsupported corporate action: {kind}")
    required, optional = policy[kind]
    provided = {key for key, val in row.items() if val} - {"action_id", "kind", "symbol"}
    if not required <= provided <= required | optional:
        raise InputError(f"{row['action_id']}: invalid terms for {kind}: {sorted(provided)}")
    on = day(row.get("ex_date") or row["effective_date"])
    pay = day(row["pay_date"]) if row.get("pay_date") else None
    amount = number(row.get("cash_per_share") or "0")
    ratio = number(row.get("ratio") or "1")
    rate = number(row.get("withholding_rate") or "0")
    successor = row.get("successor", "")
    if (pay and pay < on) or amount < 0 or ratio <= 0:
        raise InputError(f"{row['action_id']}: invalid dates, cash per share or ratio")
    if kind == "cash_dividend" and amount == 0:
        raise InputError(f"{row['action_id']}: dividend per share must be positive")
    if kind == "reverse_split" and ratio >= 1:
        raise InputError(f"{row['action_id']}: reverse_split requires a ratio strictly below one")
    if not ZERO <= rate <= 1 or successor == row["symbol"]:
        raise InputError(f"{row['action_id']}: invalid withholding rate or successor")
    return Action(row["action_id"], row["symbol"], kind, on, pay, amount, ratio, successor, rate)


def portfolio_symbols(trades, actions):
    successors = defaultdict(set)
    for action in actions:
        if action.successor:
            successors[action.symbol].add(action.successor)
    symbols = {trade.symbol for fills in trades.values() for trade in fills}
    pending = list(symbols)
    while pending:
        new = successors.get(pending.pop(), set()) - symbols
        symbols.update(new)
        pending.extend(new)
    return symbols


def load(directory, snapshots_path):
    directory = Path(directory)
    trades = defaultdict(list)
    actions = defaultdict(list)
    payments = defaultdict(list)
    prices = defaultdict(dict)
    snapshots = {}
    trade_ids, action_ids, involved = set(), set(), set()
    with read_rows(directory / "trades.csv", ("date", "trade_id", "symbol", "quantity", "price", "fee")) as records:
        for row in records:
            unique(trade_ids, row["trade_id"])
            trade = Trade(row["trade_id"], row["symbol"], number(row["quantity"]), number(row["price"]), number(row["fee"]))
            if trade.qty == 0 or trade.price <= 0 or trade.fee < 0:
                raise InputError(f"{trade.id}: invalid fill quantity, price or fee")
            trades[day(row["date"])].append(trade)
    supplied = []
    with read_rows(directory / "corporate_actions.csv", ("action_id", "symbol", "kind"),
                         ("effective_date", "ex_date", "pay_date", "cash_per_share", "ratio", "successor", "withholding_rate")) as records:
        for row in records:
            action = parse_action(row)
            unique(action_ids, action.id)
            supplied.append(action)
    relevant = portfolio_symbols(trades, supplied)
    for action in supplied:
        if action.symbol not in relevant:
            continue
        for symbol in filter(None, (action.symbol, action.successor)):
            if (action.on, symbol) in involved:
                raise InputError(f"corporate_actions.csv: {action.on} {symbol}: overlapping pre-open actions need explicit ordering")
            involved.add((action.on, symbol))
        actions[action.on].append(action)
        if action.pay:
            payments[action.pay].append(action)
    with read_rows(directory / "prices.csv", ("date", "symbol", "close", "basis")) as records:
        for row in records:
            on = day(row["date"])
            symbol = row["symbol"]
            if row["basis"] != "raw":
                raise InputError(f"{on} {symbol}: only raw closing prices are supported")
            if symbol in prices[on]:
                raise InputError(f"{on} {symbol}: duplicate closing price")
            close = number(row["close"])
            if close <= 0:
                raise InputError(f"{on} {symbol}: closing price must be positive")
            prices[on][symbol] = close
    with read_rows(snapshots_path, ("date",), BALANCES) as records:
        for row in records:
            on = day(row["date"])
            if on in snapshots:
                raise InputError(f"{on}: duplicate reported snapshot")
            values = {key: number(row[key]) for key in BALANCES if row.get(key)}
            if not values:
                raise InputError(f"{on}: supply at least one reported balance")
            snapshots[on] = values
    if not snapshots:
        raise InputError(f"{snapshots_path.name}: at least one reported snapshot is required")
    return trades, actions, payments, prices, snapshots

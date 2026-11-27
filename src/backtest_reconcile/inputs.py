"""CSV and record inputs for single-currency equity accounts."""
import csv
from collections import defaultdict
from collections.abc import Mapping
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


@dataclass(frozen=True)
class CashFlow:
    id: str
    kind: str
    change: Decimal


@dataclass
class LedgerInputs:
    trades: dict
    actions: dict
    payments: dict
    prices: dict
    snapshots: dict
    opening: dict
    flows: dict


def check_columns(columns, required, optional):
    missing = set(required) - set(columns)
    extra = set(columns) - set(required) - set(optional)
    if missing or extra or len(columns) != len(set(columns)):
        raise InputError(f"invalid columns {list(columns)!r}; missing={missing}, extra={extra}")


def clean_row(row, required):
    if not isinstance(row, Mapping):
        raise InputError("expected a mapping of column names to values")
    cleaned = {}
    for key, value in row.items():
        if value is None:
            cleaned[key] = ""
        elif isinstance(value, (str, int, Decimal, date)) and not isinstance(value, bool):
            cleaned[key] = str(value).strip()
        else:
            raise InputError(f"{key}: expected text, integer, Decimal or date; got {type(value).__name__}")
    if any(cleaned[key] == "" for key in required):
        raise InputError("required field is blank")
    return cleaned


@contextmanager
def rows(source, name, required, optional=()):
    reader = None
    position = 0

    def normalized(items):
        nonlocal position
        for position, row in enumerate(items, 1):
            if reader is None:
                if not isinstance(row, Mapping):
                    raise InputError("expected a mapping")
                check_columns(row, required, optional)
            elif None in row or None in row.values():
                raise InputError("wrong number of cells")
            yield clean_row(row, required)

    try:
        if isinstance(source, Path):
            name = source.name
            with source.open(encoding="utf-8-sig", newline="") as stream:
                reader = csv.DictReader(stream, strict=True)
                check_columns(reader.fieldnames or (), required, optional)
                yield normalized(reader)
        else:
            if isinstance(source, (str, bytes, Mapping)) or source is None:
                raise InputError("expected an iterable of records")
            yield normalized(iter(source))
    except (ValueError, TypeError, OSError, csv.Error) as error:
        line = max(1, reader.reader.line_num) if reader is not None else position
        where = f"{name}:{line}" if line else name
        raise InputError(f"{where}: {error}") from error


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


def portfolio_symbols(trades, actions, opening):
    successors = defaultdict(set)
    for action in actions:
        if action.successor:
            successors[action.symbol].add(action.successor)
    symbols = set(opening) | {trade.symbol for fills in trades.values() for trade in fills}
    pending = list(symbols)
    while pending:
        new = successors.get(pending.pop(), set()) - symbols
        symbols.update(new)
        pending.extend(new)
    return symbols


def read_trades(source):
    trades = defaultdict(list)
    seen = set()
    with rows(source, "trades", ("date", "trade_id", "symbol", "quantity", "price", "fee")) as records:
        for row in records:
            unique(seen, row["trade_id"])
            trade = Trade(row["trade_id"], row["symbol"], number(row["quantity"]), number(row["price"]), number(row["fee"]))
            if trade.qty == 0 or trade.price <= 0 or trade.fee < 0:
                raise InputError(f"{trade.id}: invalid fill quantity, price or fee")
            trades[day(row["date"])].append(trade)
    return trades


def read_actions(source):
    actions = []
    seen = set()
    terms = ("effective_date", "ex_date", "pay_date", "cash_per_share", "ratio", "successor", "withholding_rate")
    with rows(source, "corporate_actions", ("action_id", "symbol", "kind"), terms) as records:
        for row in records:
            action = parse_action(row)
            unique(seen, action.id)
            actions.append(action)
    return actions


def schedule_actions(supplied, relevant):
    actions, payments = defaultdict(list), defaultdict(list)
    involved = set()
    for action in supplied:
        if action.symbol not in relevant:
            continue
        for symbol in filter(None, (action.symbol, action.successor)):
            if (action.on, symbol) in involved:
                raise InputError(f"corporate_actions: {action.on} {symbol}: overlapping pre-open actions need explicit ordering")
            involved.add((action.on, symbol))
        actions[action.on].append(action)
        if action.pay:
            payments[action.pay].append(action)
    return actions, payments


def read_prices(source, price_basis):
    prices = defaultdict(dict)
    required = ("date", "symbol", "close")
    if price_basis is None:
        required += ("basis",)
    elif price_basis != "raw":
        raise InputError("Only raw closing prices are supported")
    with rows(source, "prices", required, ("basis",)) as records:
        for row in records:
            on, symbol = day(row["date"]), row["symbol"]
            if (row.get("basis") or price_basis) != "raw":
                raise InputError(f"{on} {symbol}: only raw closing prices are supported")
            if symbol in prices[on]:
                raise InputError(f"{on} {symbol}: duplicate closing price")
            close = number(row["close"])
            if close <= 0:
                raise InputError(f"{on} {symbol}: closing price must be positive")
            prices[on][symbol] = close
    return prices


def read_snapshots(source):
    snapshots = {}
    with rows(source, "snapshots", ("date",), BALANCES) as records:
        for row in records:
            on = day(row["date"])
            if on in snapshots:
                raise InputError(f"{on}: duplicate reported snapshot")
            values = {key: number(row[key]) for key in BALANCES if row.get(key)}
            if not values:
                raise InputError(f"{on}: supply at least one reported balance")
            snapshots[on] = values
        if not snapshots:
            raise InputError("at least one reported snapshot is required")
    return snapshots


def read_opening_positions(source):
    if isinstance(source, Mapping):
        source = ({"symbol": s, "quantity": q} for s, q in source.items())
    opening = {}
    with rows(source, "opening_positions", ("symbol", "quantity")) as records:
        for row in records:
            symbol, quantity = row["symbol"], number(row["quantity"])
            if symbol in opening or quantity < 0:
                raise InputError(f"{symbol}: duplicate or negative opening position")
            opening[symbol] = quantity
    return opening


def read_cash_flows(source):
    flows, seen = defaultdict(list), set()
    with rows(source, "cash_flows", ("date", "flow_id", "kind", "amount")) as records:
        for row in records:
            flow_id, kind, amount = row["flow_id"], row["kind"], number(row["amount"])
            unique(seen, flow_id)
            if kind not in ("deposit", "withdrawal", "interest", "fee"):
                raise InputError(f"{flow_id}: unknown cash flow kind {kind!r}")
            if amount == 0 or (kind != "interest" and amount < 0):
                raise InputError(f"{flow_id}: expected a nonzero signed interest or a positive amount")
            change = amount.copy_negate() if kind in ("withdrawal", "fee") else amount
            flows[day(row["date"])].append(CashFlow(flow_id, kind, change))
    return flows


def prepare(trades, actions, prices, snapshots, opening_positions, cash_flows, price_basis, no_corporate_actions=False):
    reported = read_snapshots(snapshots)
    if prices is None and any("equity" in balances for balances in reported.values()):
        raise InputError("Equity snapshots require prices; supply prices.csv or explicit price records")
    fills = read_trades(trades)
    opening = read_opening_positions(opening_positions)
    supplied = read_actions(actions)
    if no_corporate_actions and supplied:
        raise InputError("--no-corporate-actions conflicts with a nonempty corporate_actions.csv")
    effective, payments = schedule_actions(supplied, portfolio_symbols(fills, supplied, opening))
    return LedgerInputs(fills, effective, payments, read_prices(() if prices is None else prices, price_basis),
                        reported, opening, read_cash_flows(cash_flows))


def load(directory, snapshots_path, price_basis=None, no_corporate_actions=False):
    directory = Path(directory)
    def optional_file(name, absent):
        path = directory / name
        return path if path.exists() else absent

    actions = directory / "corporate_actions.csv"
    if no_corporate_actions:
        actions = optional_file("corporate_actions.csv", ())
    return prepare(directory / "trades.csv", actions, optional_file("prices.csv", None), snapshots_path,
                   optional_file("opening_positions.csv", ()), optional_file("cash_flows.csv", ()),
                   price_basis, no_corporate_actions)

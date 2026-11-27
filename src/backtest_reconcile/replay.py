"""Reconstruct balances from fills, supplied actions and raw close prices."""
from collections import defaultdict
from dataclasses import dataclass, field
from decimal import Context, Decimal, DecimalException, ROUND_HALF_EVEN, localcontext
from pathlib import Path

from .inputs import InputError, ZERO, load, number, prepare


class ActionConflict(ValueError):
    """An action cannot be applied to the current security state."""


@dataclass
class Account:
    cash: Decimal
    positions: dict = field(default_factory=lambda: defaultdict(Decimal))
    claims: dict = field(default_factory=dict)
    terminal: set = field(default_factory=set)
    awaiting_terms: set = field(default_factory=set)

    def apply(self, action):
        symbol = action.symbol
        qty = self.positions.get(symbol, ZERO)
        resolves_delisting = symbol in self.awaiting_terms and action.kind in ("merger", "cash_takeover")
        source_conflict = symbol in self.terminal and not resolves_delisting
        if qty and (source_conflict or action.successor in self.terminal):
            raise ActionConflict("terminal_security")
        if source_conflict:
            return False
        if action.kind == "cash_dividend":
            if qty:
                self.claims[action.id] = qty * action.amount * (1 - action.withholding)
        elif action.kind in ("split", "reverse_split"):
            self.positions[symbol] = qty * action.ratio
        elif action.kind == "merger":
            self.positions[action.successor] += qty * action.ratio
            self.positions[symbol] = ZERO
            self.terminal.add(symbol)
            self.awaiting_terms.discard(symbol)
        elif action.kind == "cash_takeover":
            self.cash += qty * action.amount
            self.positions[symbol] = ZERO
            self.terminal.add(symbol)
            self.awaiting_terms.discard(symbol)
        elif action.kind == "delisting":
            self.terminal.add(symbol)
            self.awaiting_terms.add(symbol)
        return bool(qty)

    def fill(self, on, trade):
        before = self.positions.get(trade.symbol, ZERO)
        quantity = before + trade.qty
        cash = self.cash - (trade.qty * trade.price + trade.fee)
        reasons = []
        if trade.symbol in self.terminal:
            reasons.append("terminal_security")
        if quantity < 0:
            reasons.append("insufficient_position")
        if cash < 0:
            reasons.append("insufficient_cash")
        if reasons:
            return {"date": on.isoformat(), "trade_id": trade.id, "symbol": trade.symbol,
                    "reasons": reasons, "cash_before": str(self.cash), "cash_if_applied": str(cash),
                    "quantity_before": str(before), "quantity_if_applied": str(quantity),
                    "receivables_before": str(sum(self.claims.values(), ZERO))}
        self.cash = cash
        self.positions[trade.symbol] = quantity
        return None

    def mark(self, quotes):
        positions = {s: q for s, q in self.positions.items() if q}
        missing = sorted(s for s in positions if s in self.terminal or s not in quotes)
        receivables = sum(self.claims.values(), ZERO)
        equity = None
        if not missing:
            equity = self.cash + receivables + sum((q * quotes[s] for s, q in positions.items()), ZERO)
        return {"cash": self.cash, "receivables": receivables, "equity": equity}, positions, missing


def compare(on, account, quotes, reported, tolerance, events):
    balances, positions, missing = account.mark(quotes)
    checks = {}
    for key, value in reported.items():
        expected = balances[key]
        delta = None if expected is None else value - expected
        if delta is None:
            status = "unresolved"
        else:
            status = "match" if abs(delta) <= tolerance else "mismatch"
        checks[key] = {"status": status, "reported": str(value),
                       "expected": None if expected is None else str(expected),
                       "delta": None if delta is None else str(delta)}
    return {"date": on.isoformat(), "fields": checks, "events": events,
            "reconstructed": {k: None if v is None else str(v) for k, v in balances.items()},
            "positions": {s: str(q) for s, q in sorted(positions.items())}, "unpriced": missing}


def account_settings(initial_cash, money_tolerance):
    cash, tolerance = number(initial_cash), number(money_tolerance)
    if cash < 0 or tolerance < 0:
        raise InputError("Initial cash and tolerance must be nonnegative")
    return cash, tolerance


def reconcile(directory, *, initial_cash, money_tolerance="0.01", snapshots_path=None,
              no_corporate_actions=False, price_basis=None):
    """Reconcile a directory of CSVs against its reported end-of-day balances."""
    cash, tolerance = account_settings(initial_cash, money_tolerance)
    path = Path(snapshots_path) if snapshots_path is not None else Path(directory) / "reported_snapshots.csv"
    inputs = load(directory, path, price_basis, no_corporate_actions)
    return replay(inputs, cash, tolerance)


def reconcile_records(*, trades, actions, snapshots, initial_cash, prices=None,
                      opening_positions=(), cash_flows=(), money_tolerance="0.01", price_basis=None):
    """Reconcile iterables of row mappings. An empty actions iterable declares no actions.

    Prices may be omitted for cash/receivable-only comparisons. Opening positions
    can also be a symbol-to-quantity mapping. Fills and flows keep input order per day.
    """
    cash, tolerance = account_settings(initial_cash, money_tolerance)
    inputs = prepare(trades, actions, prices, snapshots, opening_positions, cash_flows, price_basis)
    return replay(inputs, cash, tolerance)


def trailing_activity(grouped, last_snapshot):
    dates = sorted(day for day in grouped if day > last_snapshot)
    if dates:
        return {"count": sum(len(grouped[day]) for day in dates),
                "first_date": dates[0].isoformat(), "last_date": dates[-1].isoformat()}
    return None


def replay(inputs, cash, tolerance):
    with localcontext(Context(prec=38, rounding=ROUND_HALF_EVEN)):
        try:
            account = Account(cash, positions=defaultdict(Decimal, inputs.opening))
            dates = sorted(inputs.actions.keys() | inputs.payments.keys() | inputs.trades.keys()
                           | inputs.flows.keys() | inputs.snapshots.keys())
            reports = []
            first_bad = first_unknown = invalid_fill = invalid_action = invalid_flow = None
            last = max(inputs.snapshots)
            trailing = trailing_activity(inputs.trades, last)
            trailing_flows = trailing_activity(inputs.flows, last)
            horizon = max(last, max(inputs.trades, default=last), max(inputs.flows, default=last))
            for on in dates:
                if on > horizon:
                    break
                events = []
                for action in inputs.actions.get(on, ()):
                    try:
                        affected_holdings = account.apply(action)
                    except ActionConflict as error:
                        invalid_action = {"date": on.isoformat(), "action_id": action.id, "kind": action.kind,
                                          "symbol": action.symbol, "successor": action.successor or None, "reason": str(error)}
                        break
                    if affected_holdings:
                        events.append({"kind": action.kind, "id": action.id, "symbol": action.symbol})
                if invalid_action:
                    break
                for action in inputs.payments.get(on, ()):
                    if action.id in account.claims:
                        account.cash += account.claims.pop(action.id)
                        events.append({"kind": "dividend_payment", "id": action.id, "symbol": action.symbol})
                for flow in inputs.flows.get(on, ()):
                    after = account.cash + flow.change
                    if after < 0:
                        invalid_flow = {"date": on.isoformat(), "flow_id": flow.id, "kind": flow.kind,
                                        "reason": "insufficient_cash", "cash_before": str(account.cash),
                                        "cash_if_applied": str(after), "events": events.copy()}
                        break
                    account.cash = after
                    events.append({"kind": flow.kind, "id": flow.id, "amount": str(flow.change)})
                if invalid_flow:
                    break
                for trade in inputs.trades.get(on, ()):
                    invalid_fill = account.fill(on, trade)
                    if invalid_fill:
                        invalid_fill["events"] = events.copy()
                        break
                    events.append({"kind": "fill", "id": trade.id, "symbol": trade.symbol})
                if invalid_fill:
                    break
                if on in inputs.snapshots:
                    report = compare(on, account, inputs.prices.get(on, {}), inputs.snapshots[on], tolerance, events)
                    reports.append(report)
                    statuses = {check["status"] for check in report["fields"].values()}
                    if "mismatch" in statuses and first_bad is None:
                        first_bad = report
                    if "unresolved" in statuses and first_unknown is None:
                        first_unknown = report
        except DecimalException as error:
            raise InputError(f"Decimal arithmetic outside supported range: {error}") from error
    if first_bad or invalid_fill or invalid_flow:
        status = "mismatch"
    elif first_unknown or invalid_action or trailing or trailing_flows:
        status = "unresolved"
    else:
        status = "match"
    return {"status": status, "money_tolerance": str(tolerance), "snapshot_count": len(reports),
            "first_invalid_cash_flow": invalid_flow, "trailing_cash_flows": trailing_flows,
            "reported_snapshot_count": len(inputs.snapshots), "first_invalid_fill": invalid_fill,
            "first_invalid_action": invalid_action, "last_snapshot_date": last.isoformat(), "trailing_fills": trailing,
            "first_divergence": first_bad, "first_unresolved": first_unknown, "snapshots": reports}

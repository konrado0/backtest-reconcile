"""Generate the external CSVs from Backtrader 1.9.78.123 using synthetic bars."""
import argparse
import csv
from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory

import backtrader as bt


def write(path, fields, rows):
    with path.open("w", encoding="utf-8", newline="") as out:
        writer = csv.writer(out, lineterminator="\n")
        writer.writerow(fields.split(","))
        writer.writerows(rows)


class ExportStrategy(bt.Strategy):
    def __init__(self):
        self.trades = []
        self.snapshots = []
        self.prices = []

    def notify_order(self, order):
        if order.status == order.Completed:
            fill = order.executed
            self.trades.append((bt.num2date(fill.dt).date(), f"F{len(self.trades) + 1}",
                                "ABC", fill.size, fill.price, fill.comm))

    def next(self):
        day = self.data.datetime.date()
        self.snapshots.append((day, f"{self.broker.getcash():.2f}", f"{self.broker.getvalue():.2f}"))
        self.prices.append((day, "ABC", self.data.close[0], "raw"))
        if len(self) == 1:
            self.buy(size=10)
        elif len(self) == 3:
            self.sell(size=10)


def export(output):
    output.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory() as temp:
        bars = Path(temp) / "bars.csv"
        write(bars, "date,open,high,low,close,volume", [
            (date(2024, 6, day), op, max(op, close) + 1, min(op, close) - 1, close, 500)
            for day, op, close in [(3, 99, 100), (4, 100, 102), (5, 102, 103), (6, 104, 105)]
        ])
        engine = bt.Cerebro(stdstats=False)
        engine.adddata(bt.feeds.GenericCSVData(dataname=str(bars), dtformat="%Y-%m-%d", openinterest=-1))
        engine.addstrategy(ExportStrategy)
        engine.broker.setcash(10000)
        engine.broker.setcommission(commission=0.001)
        strategy, = engine.run()
    write(output / "trades.csv", "date,trade_id,symbol,quantity,price,fee", strategy.trades)
    write(output / "prices.csv", "date,symbol,close,basis", strategy.prices)
    write(output / "reported_snapshots.csv", "date,cash,equity", strategy.snapshots)
    write(output / "corporate_actions.csv", "action_id,symbol,kind,ex_date,pay_date,cash_per_share", [])


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    export(parser.parse_args().output)

"""Offline, repeatable stress check of the production V2 backtest sandbox."""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import sys
import time

import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.services.strategy_v2.sandbox import run_strategy_backtest_isolated


SCENARIOS = {
    "cta": """
def initialize(context):
    context.set_universe(["USStock:AAPL"])
    context.subscribe(frequency="1d")
    g.n = 0

def handle_data(context, data):
    g.n += 1
    if g.n % 10 == 1:
        order_target_percent("AAPL", 0.6 if g.n % 20 == 1 else 0)
""",
    "portfolio": """
def initialize(context):
    context.set_universe(["USStock:AAPL", "USStock:MSFT"])
    context.subscribe(frequency="1d")
    g.n = 0

def on_rebalance(context, panel):
    g.n += 1
    if g.n % 10 == 1:
        weight = 0.2 if g.n % 20 == 1 else 0.6
        order_target_percent("USStock:AAPL", weight)
        order_target_percent("USStock:MSFT", 0.8 - weight)
""",
}
BARS = 1440
TIME_LIMIT = 90


def synthetic_frame(offset: int) -> pd.DataFrame:
    index = pd.bdate_range("2017-01-02", periods=BARS)
    price = pd.Series([100 + offset + i % 17 + i / 100 for i in range(BARS)], index=index)
    return pd.DataFrame({
        "open": price, "close": price + 0.25, "high": price + 1,
        "low": price - 1, "volume": 1_000_000,
    })


def run_scenario(name: str) -> dict:
    frames = {"USStock:AAPL": synthetic_frame(0)}
    if name == "portfolio":
        frames["USStock:MSFT"] = synthetic_frame(50)
    start = time.perf_counter()
    result = run_strategy_backtest_isolated(
        code=SCENARIOS[name], frames=frames, frequency_frames=None,
        initial_capital=100_000, params={}, leverage_enabled=False, leverage=1,
        commission=0.001, slippage=0.0005, timeout=TIME_LIMIT,
    )
    elapsed = time.perf_counter() - start
    return {
        "name": name, "bars": result["sampleCount"], "seconds": round(elapsed, 3),
        "orders": len({event["orderId"] for event in result["orderLedger"]}),
        "fills": result["totalExecutions"], "trades": result["totalTrades"],
        "returnPct": result["totalReturn"], "maxDrawdownPct": result["maxDrawdown"],
        "finalEquity": result["finalEquity"], "passSeconds": elapsed <= TIME_LIMIT,
        "auditPassed": result["audit"]["passed"],
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--json", action="store_true", help="print machine-readable JSON")
    parser.add_argument("--workers", type=int, choices=range(1, 9), default=1)
    parser.add_argument("--rounds", type=int, default=1)
    args = parser.parse_args()
    if args.rounds < 1:
        parser.error("--rounds must be positive")

    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        rows = list(pool.map(run_scenario, list(SCENARIOS) * args.rounds))

    baselines = {}
    for row in rows:
        signature = tuple(row[k] for k in ("orders", "fills", "trades", "finalEquity", "maxDrawdownPct"))
        row["consistent"] = baselines.setdefault(row["name"], signature) == signature
        row["passed"] = bool(
            row["passSeconds"] and row["auditPassed"] and row["consistent"]
            and row["bars"] == BARS and row["fills"] > 0 and row["trades"] > 0
        )
    if args.json:
        print(json.dumps(rows, ensure_ascii=False, indent=2))
    else:
        for row in rows:
            print(" ".join(f"{key}={value}" for key, value in row.items()))
    return 0 if all(row["passed"] for row in rows) else 1


if __name__ == "__main__":
    raise SystemExit(main())

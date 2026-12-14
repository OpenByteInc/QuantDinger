"""Reconcile a grid ledger that still shows positions after the exchange is flat.

In one-way mode, opposing initial positions may offset each other at the
exchange. A legacy neutral grid may also retain an initialPositionPct value.

Stop the strategy and confirm open orders have been canceled first.
From backend_api_python, preview the changes with:

    python -m scripts.reconcile_grid_phantom_ledger --strategy-id 123

Append --apply to update the local ledger. Use --force with --apply only
when deliberately overriding the exchange position check.
"""

from __future__ import annotations

import argparse
import json
import sys


def _print_report(report: dict) -> None:
    print(json.dumps(report, ensure_ascii=False, indent=2, default=str))


def main() -> None:
    parser = argparse.ArgumentParser(description="Reconcile grid phantom ledger vs exchange")
    parser.add_argument("--strategy-id", type=int, required=True, help="qd_strategies_trading.id")
    parser.add_argument("--apply", action="store_true", help="Actually delete phantom ledger rows")
    parser.add_argument(
        "--force",
        action="store_true",
        help="Clear ledger even when exchange still shows positions",
    )
    parser.add_argument(
        "--no-reset-initial-flag",
        action="store_true",
        help="Do not reset grid_resting.initial_market_done",
    )
    args = parser.parse_args()

    from app.services.grid.ledger_reconcile import clear_phantom_grid_ledger

    report = clear_phantom_grid_ledger(
        int(args.strategy_id),
        apply=bool(args.apply),
        force=bool(args.force),
        reset_initial_flag=not bool(args.no_reset_initial_flag),
    )
    _print_report(report)

    if not report.get("cleared") and report.get("would_delete_trade_ids"):
        print("\n[dry-run] Re-run with --apply to execute.", file=sys.stderr)
    if report.get("cleared"):
        print("\n[done] Phantom grid ledger cleared.", file=sys.stderr)


if __name__ == "__main__":
    main()

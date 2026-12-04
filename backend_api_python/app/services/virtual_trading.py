"""Isolated virtual account ledger for signal-only strategies."""

from __future__ import annotations

import json
import logging
import os
import re
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Mapping

from app.utils.db import get_db_connection
from app.services.market_schedule import is_equity_market_open
from app.services.virtual_execution_costs import (
    VIRTUAL_COMMISSION_RATE,
    resolve_virtual_execution_cost_policy,
)
from app.utils.trade_close_reason import INDICATOR_SIGNAL


_ENTRY_ACTIONS = {"open_long", "add_long", "open_short", "add_short"}
_EXIT_ACTIONS = {"reduce_long", "close_long", "reduce_short", "close_short"}

logger = logging.getLogger(__name__)

# Default maintenance-margin rate for virtual perpetual positions. 100x BTC
# accounts on major venues sit around 0.4%-0.5%; trading_config may override it
# with `maintenance_margin_rate` / `liquidation_margin_rate`.
DEFAULT_MAINTENANCE_MARGIN_RATE = 0.005
_SWAP_MARKET_TYPES = {"swap", "future", "futures", "perp", "perpetual"}
_FUNDING_SETTLEMENT_SECONDS = 8 * 60 * 60
_funding_sync_last: dict[int, float] = {}
_virtual_account_sync_last = 0.0


def canonical_symbol(value: Any) -> str:
    text = str(value or "").strip()
    if ":" in text:
        text = text.split(":", 1)[-1]
    return text.split("@", 1)[0].upper()


def _symbol_aliases(symbol: str) -> list[str]:
    key = canonical_symbol(symbol)
    if re.fullmatch(r"\d{5}\.HK", key):
        digits = key[:-3]
        return list(dict.fromkeys([key, digits, str(int(digits)), f"HK{digits}",
                                   f"HK.{digits}", f"{int(digits)}.HK", f"{digits}.XHKG"]))
    return [key]


def _price_for_symbol(prices: Mapping[str, float], symbol: str) -> float:
    key = canonical_symbol(symbol)
    direct = prices.get(key)
    if direct is not None:
        return direct
    matches = [price for instrument, price in prices.items() if key in _symbol_aliases(instrument)]
    return matches[0] if len(matches) == 1 else 0.0


def _locked_virtual_position(cur, strategy_id: int, symbol_key: str, side: str) -> dict:
    aliases = _symbol_aliases(symbol_key)
    if len(aliases) == 1:
        cur.execute("""
            SELECT * FROM qd_strategy_virtual_positions
            WHERE strategy_id = %s AND symbol_canonical = %s AND side = %s
            FOR UPDATE
        """, (strategy_id, symbol_key, side))
        return cur.fetchone() or {}
    cur.execute("""
        SELECT * FROM qd_strategy_virtual_positions
        WHERE strategy_id = %s AND symbol_canonical = ANY(%s) AND side = %s
        FOR UPDATE
    """, (strategy_id, aliases, side))
    rows = cur.fetchall() or []
    if len(rows) > 1:
        # Conflicting historical allocations must not be silently merged or dropped.
        raise ValueError("virtualTrading.invalidIdentity")
    return dict(rows[0]) if rows else {}


@dataclass(frozen=True)
class VirtualFillTransition:
    fill_quantity: float
    next_size: float
    next_entry_price: float
    gross_realized_pnl: float
    status: str


def calculate_virtual_fill(
    *,
    action: str,
    requested_quantity: float,
    fill_price: float,
    current_size: float = 0.0,
    current_entry_price: float = 0.0,
) -> VirtualFillTransition:
    """Calculate one deterministic virtual fill without external state."""
    normalized = str(action or "").strip().lower()
    requested = max(0.0, float(requested_quantity or 0.0))
    price = max(0.0, float(fill_price or 0.0))
    size = max(0.0, float(current_size or 0.0))
    entry = max(0.0, float(current_entry_price or 0.0))
    if normalized in _ENTRY_ACTIONS:
        if requested <= 0 or price <= 0:
            return VirtualFillTransition(0.0, size, entry, 0.0, "rejected")
        next_size = size + requested
        next_entry = ((size * entry) + (requested * price)) / next_size
        return VirtualFillTransition(requested, next_size, next_entry, 0.0, "filled")
    if normalized in _EXIT_ACTIONS:
        if size <= 0 or price <= 0:
            return VirtualFillTransition(0.0, size, entry, 0.0, "no_position")
        fill_quantity = size if requested <= 0 else min(size, requested)
        is_short = normalized.endswith("_short")
        gross = (entry - price) * fill_quantity if is_short else (price - entry) * fill_quantity
        return VirtualFillTransition(
            fill_quantity,
            max(0.0, size - fill_quantity),
            entry,
            gross,
            "filled",
        )
    return VirtualFillTransition(0.0, size, entry, 0.0, "rejected")


def _fill_price(action: str, reference_price: float, slippage_rate: float) -> float:
    is_buy = str(action or "").strip().lower() in {
        "open_long", "add_long", "reduce_short", "close_short",
    }
    multiplier = 1.0 + slippage_rate if is_buy else 1.0 - slippage_rate
    return max(0.0, float(reference_price or 0.0) * multiplier)


def calculate_virtual_limit_fill_price(
    *,
    action: str,
    limit_price: float,
    market_price: float,
    slippage_rate: float,
) -> float | None:
    """Return a limit-safe virtual fill price once the market reaches the order."""
    limit_value = max(0.0, float(limit_price or 0.0))
    market_value = max(0.0, float(market_price or 0.0))
    if limit_value <= 0 or market_value <= 0:
        return None
    is_buy = str(action or "").strip().lower() in {
        "open_long", "add_long", "reduce_short", "close_short",
    }
    if is_buy:
        if market_value > limit_value:
            return None
        return min(limit_value, _fill_price(action, market_value, slippage_rate))
    if market_value < limit_value:
        return None
    return max(limit_value, _fill_price(action, market_value, slippage_rate))


def reconcile_virtual_account_capital(
    cur: Any,
    *,
    strategy_id: int,
    account: Mapping[str, Any],
    strategy_initial_cash: float,
) -> dict[str, Any]:
    """Keep the virtual ledger basis aligned with the strategy sizing basis."""
    normalized = dict(account or {})
    expected = max(0.0, float(strategy_initial_cash or 0.0))
    if expected <= 0:
        return normalized
    recorded = max(0.0, float(normalized.get("initial_cash") or 0.0))
    tolerance = max(1e-8, expected * 1e-10)
    if abs(recorded - expected) <= tolerance:
        return normalized
    realized = float(normalized.get("realized_pnl") or 0.0)
    cash_balance = expected + realized
    capital_delta = expected - recorded
    cur.execute(
        """
        UPDATE qd_strategy_virtual_trades
        SET account_equity = account_equity + %s
        WHERE strategy_id = %s
        """,
        (capital_delta, int(strategy_id)),
    )
    cur.execute(
        """
        UPDATE qd_strategy_virtual_accounts
        SET initial_cash = %s,
            cash_balance = %s,
            updated_at = NOW()
        WHERE strategy_id = %s
        """,
        (expected, cash_balance, int(strategy_id)),
    )
    normalized["initial_cash"] = expected
    normalized["cash_balance"] = cash_balance
    return normalized


def execute_virtual_signal_order(order_row: Mapping[str, Any], payload: Mapping[str, Any]) -> dict[str, Any]:
    """Atomically fill a signal order in the isolated virtual ledger."""
    mode = str(order_row.get("execution_mode") or payload.get("execution_mode") or "").strip().lower()
    if mode != "signal" or str(payload.get("execution_mode") or "signal").strip().lower() != "signal":
        raise ValueError("virtualTrading.signalModeRequired")

    order_id = int(order_row.get("id") or 0)
    strategy_id = int(payload.get("strategy_id") or order_row.get("strategy_id") or 0)
    user_id = int(order_row.get("user_id") or payload.get("user_id") or 0)
    if order_id <= 0 or strategy_id <= 0 or user_id <= 0:
        raise ValueError("virtualTrading.invalidIdentity")

    action = str(payload.get("signal_type") or order_row.get("signal_type") or "").strip().lower()
    if action not in _ENTRY_ACTIONS | _EXIT_ACTIONS:
        raise ValueError("virtualTrading.unsupportedAction")
    side = "short" if action.endswith("_short") else "long"
    symbol = str(payload.get("symbol") or order_row.get("symbol") or "").strip()
    symbol_key = canonical_symbol(symbol)
    requested_quantity = float(payload.get("amount") or order_row.get("amount") or 0.0)
    reference_price = float(payload.get("ref_price") or payload.get("price") or order_row.get("price") or 0.0)
    order_type = str(payload.get("order_type") or order_row.get("order_type") or "market").strip().lower()
    limit_price = float(payload.get("limit_price") or (payload.get("price") if order_type == "limit" else 0.0) or 0.0)
    forced_fill_price = float(payload.get("_virtual_fill_price") or 0.0)
    sizing = payload.get("sizing") if isinstance(payload.get("sizing"), dict) else {}
    strategy_run_id = int(payload.get("strategy_run_id") or order_row.get("strategy_run_id") or 0)
    order_intent_id = int(payload.get("order_intent_id") or order_row.get("order_intent_id") or 0)

    with get_db_connection() as db:
        cur = db.cursor()
        cur.execute(
            """
            SELECT id, user_id, execution_mode, initial_capital, exchange_config,
                   trading_config, market_type, leverage, market_category
            FROM qd_strategies_trading
            WHERE id = %s AND user_id = %s
            FOR UPDATE
            """,
            (strategy_id, user_id),
        )
        strategy = cur.fetchone() or {}
        if int(strategy.get("id") or 0) != strategy_id:
            cur.close()
            raise ValueError("virtualTrading.strategyNotFound")
        if str(strategy.get("execution_mode") or "signal").strip().lower() != "signal":
            cur.close()
            raise ValueError("virtualTrading.liveStrategyRejected")

        def _json_mapping(value: Any) -> dict[str, Any]:
            if isinstance(value, dict):
                return value
            if isinstance(value, str) and value.strip():
                try:
                    decoded = json.loads(value)
                    return decoded if isinstance(decoded, dict) else {}
                except (TypeError, ValueError):
                    return {}
            return {}

        exchange_config = _json_mapping(strategy.get("exchange_config"))
        trading_config = _json_mapping(strategy.get("trading_config"))
        cost_policy = resolve_virtual_execution_cost_policy(
            payload=payload,
            order_row=order_row,
            strategy=strategy,
            exchange_config=exchange_config,
            trading_config=trading_config,
        )
        commission_rate = cost_policy.commission_rate
        slippage_rate = cost_policy.slippage_rate
        fill_price = forced_fill_price or _fill_price(action, reference_price, slippage_rate)
        market_type = cost_policy.market_type
        market_category = str(strategy.get("market_category") or "").strip()
        if market_category == "HKStock":
            from app.services.strategy_v2.instruments import parse_instrument

            symbol_key = parse_instrument(symbol, default_market="HKStock").symbol
        market_open = is_equity_market_open(market_category)

        cur.execute(
            """
            SELECT id, status, fill_qty, fill_price
            FROM qd_strategy_virtual_orders
            WHERE pending_order_id = %s
            FOR UPDATE
            """,
            (order_id,),
        )
        existing = cur.fetchone() or {}
        if existing and not (
            market_open
            and forced_fill_price > 0
            and str(existing.get("status") or "").strip().lower() == "open"
        ):
            cur.close()
            return {
                "virtual_order_id": int(existing.get("id") or 0),
                "status": str(existing.get("status") or "filled"),
                "fill_quantity": float(existing.get("fill_qty") or 0.0),
                "fill_price": float(existing.get("fill_price") or 0.0),
                "idempotent": True,
            }

        initial_cash = float(strategy.get("initial_capital") or sizing.get("initial_capital") or 0.0)
        cur.execute(
            """
            INSERT INTO qd_strategy_virtual_accounts
                (strategy_id, user_id, initial_cash, cash_balance, realized_pnl, total_commission)
            VALUES (%s, %s, %s, %s, 0, 0)
            ON CONFLICT (strategy_id) DO NOTHING
            """,
            (strategy_id, user_id, initial_cash, initial_cash),
        )
        cur.execute(
            "SELECT * FROM qd_strategy_virtual_accounts WHERE strategy_id = %s FOR UPDATE",
            (strategy_id,),
        )
        account = reconcile_virtual_account_capital(
            cur,
            strategy_id=strategy_id,
            account=cur.fetchone() or {},
            strategy_initial_cash=initial_cash,
        )
        if action in _ENTRY_ACTIONS:
            # After a liquidation the account has no margin left; never open a
            # new position with non-positive equity.
            cur.execute(
                "SELECT COALESCE(SUM(unrealized_pnl), 0) AS unrealized FROM qd_strategy_virtual_positions WHERE strategy_id = %s",
                (strategy_id,),
            )
            unrealized_now = float((cur.fetchone() or {}).get("unrealized") or 0.0)
            equity_now = (
                float(account.get("initial_cash") or 0.0)
                + float(account.get("realized_pnl") or 0.0)
                + unrealized_now
            )
            if equity_now <= 0:
                cur.close()
                raise ValueError("virtualTrading.insufficientMargin")
        if not market_open or (order_type == "limit" and forced_fill_price <= 0):
            immediate_fill = None
            if market_open:
                immediate_fill = calculate_virtual_limit_fill_price(
                    action=action,
                    limit_price=limit_price,
                    market_price=reference_price,
                    slippage_rate=slippage_rate,
                )
            if immediate_fill is None:
                cur.execute(
                    """
                    INSERT INTO qd_strategy_virtual_orders
                        (user_id, strategy_id, strategy_run_id, pending_order_id, order_intent_id,
                         symbol, side, action, order_type, requested_qty, fill_qty,
                         reference_price, limit_price, fill_price, exchange_id, market_type, leverage,
                         commission_rate, commission_quote, slippage_rate, slippage_quote,
                         status, reason, filled_at)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 0, %s, %s, 0,
                            %s, %s, %s, %s, 0, %s, 0, 'open', %s, NULL)
                    RETURNING id
                    """,
                    (
                        user_id, strategy_id, strategy_run_id, order_id, order_intent_id,
                        symbol, side, action, order_type, requested_quantity, reference_price, limit_price,
                        cost_policy.exchange_id, market_type, cost_policy.leverage,
                        commission_rate, slippage_rate, str(payload.get("reason") or "")[:255],
                    ),
                )
                virtual_order_id = int((cur.fetchone() or {}).get("id") or 0)
                db.commit()
                cur.close()
                return {
                    "virtual_order_id": virtual_order_id,
                    "status": "open",
                    "fill_quantity": 0.0,
                    "fill_price": 0.0,
                    "limit_price": limit_price,
                    "commission": 0.0,
                    "commission_rate": commission_rate,
                    "slippage_rate": slippage_rate,
                    "slippage_quote": 0.0,
                    "exchange_id": cost_policy.exchange_id,
                    "market_type": market_type,
                    "leverage": cost_policy.leverage,
                    "account_equity": float(account.get("initial_cash") or initial_cash),
                    "deferred_reason": "market_closed" if not market_open else "limit_not_reached",
                    "idempotent": False,
                }
            fill_price = immediate_fill
        position = _locked_virtual_position(cur, strategy_id, symbol_key, side)
        # Keep an existing allocation's storage key for updates and full exits.
        symbol_key = str(position.get("symbol_canonical") or symbol_key)
        transition = calculate_virtual_fill(
            action=action,
            requested_quantity=requested_quantity,
            fill_price=fill_price,
            current_size=float(position.get("size") or 0.0),
            current_entry_price=float(position.get("entry_price") or 0.0),
        )
        commission = cost_policy.commission_for(
            quantity=transition.fill_quantity,
            fill_price=fill_price,
        )
        slippage_quote = cost_policy.slippage_quote_for(
            quantity=transition.fill_quantity,
            reference_price=reference_price,
            fill_price=fill_price,
        )
        current_realized = float(account.get("realized_pnl") or 0.0)
        next_realized = current_realized + transition.gross_realized_pnl - commission
        total_commission = float(account.get("total_commission") or 0.0) + commission

        if existing:
            virtual_order_id = int(existing.get("id") or 0)
            cur.execute(
                """
                UPDATE qd_strategy_virtual_orders
                SET fill_qty = %s, reference_price = %s, fill_price = %s,
                    commission_quote = %s, slippage_quote = %s,
                    status = %s, filled_at = NOW()
                WHERE id = %s AND status = 'open'
                """,
                (
                    transition.fill_quantity, reference_price, fill_price,
                    commission, slippage_quote, transition.status, virtual_order_id,
                ),
            )
        else:
            cur.execute(
                """
                INSERT INTO qd_strategy_virtual_orders
                    (user_id, strategy_id, strategy_run_id, pending_order_id, order_intent_id,
                     symbol, side, action, order_type, requested_qty, fill_qty,
                     reference_price, limit_price, fill_price, exchange_id, market_type, leverage,
                     commission_rate, commission_quote, slippage_rate, slippage_quote,
                     status, reason, filled_at)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
                        %s, %s, %s, %s, %s, %s, %s, %s, %s, NOW())
                RETURNING id
                """,
                (
                    user_id, strategy_id, strategy_run_id, order_id, order_intent_id,
                    symbol, side, action, order_type, requested_quantity,
                    transition.fill_quantity, reference_price, limit_price, fill_price,
                    cost_policy.exchange_id, market_type, cost_policy.leverage,
                    commission_rate, commission, slippage_rate, slippage_quote,
                    transition.status, str(payload.get("reason") or "")[:255],
                ),
            )
            virtual_order_id = int((cur.fetchone() or {}).get("id") or 0)

        if transition.status == "filled" and transition.next_size > 1e-12:
            unrealized = (
                (transition.next_entry_price - fill_price) * transition.next_size
                if side == "short"
                else (fill_price - transition.next_entry_price) * transition.next_size
            )
            cur.execute(
                """
                INSERT INTO qd_strategy_virtual_positions
                    (user_id, strategy_id, strategy_run_id, symbol, symbol_canonical, side,
                     size, entry_price, current_price, highest_price, lowest_price,
                     unrealized_pnl, pnl_percent, market_type, updated_at)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 0, %s, NOW())
                ON CONFLICT (strategy_id, symbol_canonical, side) DO UPDATE SET
                    strategy_run_id = EXCLUDED.strategy_run_id,
                    symbol = EXCLUDED.symbol,
                    size = EXCLUDED.size,
                    entry_price = EXCLUDED.entry_price,
                    current_price = EXCLUDED.current_price,
                    highest_price = GREATEST(qd_strategy_virtual_positions.highest_price, EXCLUDED.current_price),
                    lowest_price = CASE
                        WHEN qd_strategy_virtual_positions.lowest_price <= 0 THEN EXCLUDED.current_price
                        ELSE LEAST(qd_strategy_virtual_positions.lowest_price, EXCLUDED.current_price)
                    END,
                    unrealized_pnl = EXCLUDED.unrealized_pnl,
                    market_type = EXCLUDED.market_type,
                    updated_at = NOW()
                """,
                (
                    user_id, strategy_id, strategy_run_id, symbol, symbol_key, side,
                    transition.next_size, transition.next_entry_price, fill_price, fill_price,
                    fill_price, unrealized, market_type,
                ),
            )
        elif transition.status == "filled":
            cur.execute(
                "DELETE FROM qd_strategy_virtual_positions WHERE strategy_id = %s AND symbol_canonical = %s AND side = %s",
                (strategy_id, symbol_key, side),
            )

        cur.execute(
            """
            UPDATE qd_strategy_virtual_accounts
            SET cash_balance = initial_cash + %s,
                realized_pnl = %s,
                total_commission = %s,
                updated_at = NOW()
            WHERE strategy_id = %s
            """,
            (next_realized, next_realized, total_commission, strategy_id),
        )
        cur.execute(
            "SELECT COALESCE(SUM(unrealized_pnl), 0) AS unrealized FROM qd_strategy_virtual_positions WHERE strategy_id = %s",
            (strategy_id,),
        )
        unrealized_total = float((cur.fetchone() or {}).get("unrealized") or 0.0)
        account_equity = initial_cash + next_realized + unrealized_total

        if transition.status == "filled":
            cur.execute(
                """
                INSERT INTO qd_strategy_virtual_trades
                    (user_id, strategy_id, strategy_run_id, virtual_order_id, pending_order_id,
                     order_intent_id, symbol, symbol_canonical, type, side, price, amount,
                     value, commission, commission_quote, profit, close_reason,
                     matched_entry_price, account_equity, market_type, exchange_id, leverage,
                     reference_price, commission_rate, slippage_rate, slippage_quote,
                     fill_source, created_at)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
                        %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
                        %s, 'virtual_signal', NOW())
                """,
                (
                    user_id, strategy_id, strategy_run_id, virtual_order_id, order_id,
                    order_intent_id, symbol, symbol_key, action, side, fill_price,
                    transition.fill_quantity, transition.fill_quantity * fill_price,
                    commission, commission, transition.gross_realized_pnl,
                    str(payload.get("reason") or INDICATOR_SIGNAL)[:255] if action in _EXIT_ACTIONS else "",
                    float(position.get("entry_price") or 0.0), account_equity, market_type,
                    cost_policy.exchange_id, cost_policy.leverage, reference_price,
                    commission_rate, slippage_rate, slippage_quote,
                ),
            )
            fill_side = "buy" if action in {
                "open_long", "add_long", "reduce_short", "close_short",
            } else "sell"
            virtual_fill_id = f"virtual:{virtual_order_id}"
            cur.execute(
                """
                INSERT INTO strategy_order_fills
                    (order_intent_id, strategy_run_id, strategy_id,
                     exchange_id, exchange_order_id, exchange_fill_id,
                     side, position_side, price, quantity, notional, fee, fee_ccy,
                     credential_id, commission_quote, fee_status, filled_at, raw_json)
                VALUES (%s, %s, %s, 'virtual', %s, %s, %s, %s, %s, %s, %s, %s,
                        'USDT', 0, %s, 'actual', NOW(), '{}'::jsonb)
                ON CONFLICT (exchange_id, credential_id, exchange_fill_id)
                WHERE exchange_fill_id <> '' DO NOTHING
                """,
                (
                    order_intent_id, strategy_run_id, strategy_id,
                    str(virtual_order_id), virtual_fill_id, fill_side, side,
                    fill_price, transition.fill_quantity,
                    transition.fill_quantity * fill_price, commission, commission,
                ),
            )
            cur.execute(
                """
                UPDATE pending_orders
                SET status = 'filled', filled = %s, avg_price = %s,
                    executed_at = COALESCE(executed_at, NOW()), updated_at = NOW()
                WHERE id = %s
                """,
                (transition.fill_quantity, fill_price, order_id),
            )
            if order_intent_id > 0:
                cur.execute(
                    """
                    UPDATE strategy_order_intents
                    SET status = 'filled', updated_at = NOW()
                    WHERE id = %s
                    """,
                    (order_intent_id,),
                )
        db.commit()
        cur.close()

    return {
        "virtual_order_id": virtual_order_id,
        "status": transition.status,
        "fill_quantity": transition.fill_quantity,
        "fill_price": fill_price,
        "gross_realized_pnl": transition.gross_realized_pnl,
        "commission": commission,
        "commission_rate": commission_rate,
        "slippage_rate": slippage_rate,
        "slippage_quote": slippage_quote,
        "exchange_id": cost_policy.exchange_id,
        "market_type": market_type,
        "leverage": cost_policy.leverage,
        "account_equity": account_equity,
        "idempotent": False,
    }


def settle_virtual_pending_order(pending_order_id: int) -> dict[str, Any]:
    """Fill one already-persisted signal order without waiting for the worker poll."""
    order_id = int(pending_order_id or 0)
    if order_id <= 0:
        raise ValueError("virtualTrading.invalidIdentity")
    with get_db_connection() as db:
        cur = db.cursor()
        cur.execute("SELECT * FROM pending_orders WHERE id = %s", (order_id,))
        row = dict(cur.fetchone() or {})
        cur.close()
    if not row:
        raise ValueError("virtualTrading.pendingOrderNotFound")
    raw_payload = row.get("payload_json")
    if isinstance(raw_payload, Mapping):
        payload = dict(raw_payload)
    elif isinstance(raw_payload, str) and raw_payload.strip():
        decoded = json.loads(raw_payload)
        payload = dict(decoded) if isinstance(decoded, Mapping) else {}
    else:
        payload = {}
    return execute_virtual_signal_order(row, payload)


def _cancel_virtual_order(pending_order_id: int, virtual_order_id: int, order_intent_id: int) -> None:
    with get_db_connection() as db:
        cur = db.cursor()
        cur.execute(
            """
            UPDATE qd_strategy_virtual_orders
            SET status = 'cancelled', filled_at = NULL
            WHERE id = %s AND status = 'open'
            """,
            (int(virtual_order_id),),
        )
        cur.execute(
            """
            UPDATE pending_orders
            SET status = 'cancelled', updated_at = NOW()
            WHERE id = %s AND status IN ('pending', 'processing', 'sent', 'syncing')
            """,
            (int(pending_order_id),),
        )
        if int(order_intent_id or 0) > 0:
            cur.execute(
                """
                UPDATE strategy_order_intents
                SET status = 'cancelled', updated_at = NOW()
                WHERE id = %s AND status NOT IN ('filled', 'cancelled', 'rejected', 'failed', 'expired')
                """,
                (int(order_intent_id),),
            )
        db.commit()
        cur.close()


def cancel_virtual_limit_orders(strategy_id: int, strategy_run_id: int = 0) -> int:
    """Cancel open virtual limits when a signal strategy is stopped or replaced."""
    with get_db_connection() as db:
        cur = db.cursor()
        cur.execute(
            """
            SELECT id, pending_order_id, order_intent_id
            FROM qd_strategy_virtual_orders
            WHERE strategy_id = %s AND status = 'open'
              AND (%s = 0 OR strategy_run_id = %s)
            """,
            (int(strategy_id), int(strategy_run_id), int(strategy_run_id)),
        )
        rows = [dict(row) for row in (cur.fetchall() or [])]
        cur.close()
    for row in rows:
        _cancel_virtual_order(
            int(row.get("pending_order_id") or 0),
            int(row.get("id") or 0),
            int(row.get("order_intent_id") or 0),
        )
    return len(rows)


def match_virtual_limit_orders(
    strategy_id: int,
    prices: Mapping[str, Any],
    *,
    strategy_run_id: int = 0,
) -> list[dict[str, Any]]:
    """Match open signal-mode orders against fresh in-session market prices."""
    normalized_prices = {
        canonical_symbol(symbol): float(price or 0.0)
        for symbol, price in (prices or {}).items()
        if canonical_symbol(symbol) and float(price or 0.0) > 0
    }
    if not normalized_prices:
        return []
    with get_db_connection() as db:
        cur = db.cursor()
        cur.execute(
            """
            SELECT vo.*, po.payload_json, po.execution_mode AS pending_execution_mode,
                   s.market_category AS strategy_market_category
            FROM qd_strategy_virtual_orders vo
            JOIN pending_orders po ON po.id = vo.pending_order_id
            JOIN qd_strategies_trading s ON s.id = vo.strategy_id
            WHERE vo.strategy_id = %s AND vo.status = 'open'
              AND (%s = 0 OR vo.strategy_run_id = %s)
            ORDER BY vo.id ASC
            """,
            (int(strategy_id), int(strategy_run_id), int(strategy_run_id)),
        )
        rows = [dict(row) for row in (cur.fetchall() or [])]
        cur.close()

    matched: list[dict[str, Any]] = []
    for row in rows:
        raw_payload = row.get("payload_json") or {}
        if isinstance(raw_payload, str):
            try:
                raw_payload = json.loads(raw_payload) or {}
            except (TypeError, ValueError):
                raw_payload = {}
        payload = dict(raw_payload) if isinstance(raw_payload, Mapping) else {}
        if payload.get("strategy_cancel_requested"):
            _cancel_virtual_order(
                int(row.get("pending_order_id") or 0),
                int(row.get("id") or 0),
                int(row.get("order_intent_id") or 0),
            )
            continue
        market_category = str(
            row.get("strategy_market_category") or payload.get("market_category") or ""
        ).strip()
        if not is_equity_market_open(market_category):
            continue
        market_price = _price_for_symbol(normalized_prices, row.get("symbol")) or 0.0
        order_type = str(row.get("order_type") or "limit").strip().lower()
        if order_type == "market":
            fill_price = _fill_price(
                str(row.get("action") or ""),
                market_price,
                float(row.get("slippage_rate") or 0.0),
            ) if market_price > 0 else None
        else:
            fill_price = calculate_virtual_limit_fill_price(
                action=str(row.get("action") or ""),
                limit_price=float(row.get("limit_price") or 0.0),
                market_price=market_price,
                slippage_rate=float(row.get("slippage_rate") or 0.0),
            )
        if fill_price is None:
            continue
        payload.update({
            "strategy_id": int(row.get("strategy_id") or 0),
            "strategy_run_id": int(row.get("strategy_run_id") or 0),
            "order_intent_id": int(row.get("order_intent_id") or 0),
            "execution_mode": "signal",
            "signal_type": str(row.get("action") or ""),
            "symbol": str(row.get("symbol") or ""),
            "amount": float(row.get("requested_qty") or 0.0),
            "order_type": order_type,
            "limit_price": float(row.get("limit_price") or 0.0),
            "ref_price": market_price,
            "_virtual_fill_price": fill_price,
        })
        result = execute_virtual_signal_order(
            {
                "id": int(row.get("pending_order_id") or 0),
                "user_id": int(row.get("user_id") or 0),
                "strategy_id": int(row.get("strategy_id") or 0),
                "strategy_run_id": int(row.get("strategy_run_id") or 0),
                "order_intent_id": int(row.get("order_intent_id") or 0),
                "execution_mode": "signal",
                "signal_type": str(row.get("action") or ""),
                "symbol": str(row.get("symbol") or ""),
                "amount": float(row.get("requested_qty") or 0.0),
                "order_type": order_type,
            },
            payload,
        )
        matched.append(result)
    return matched


def mark_virtual_positions(
    strategy_id: int,
    prices: Mapping[str, Any],
    *,
    strategy_run_id: int = 0,
) -> int:
    """Mark one strategy's virtual positions with its venue-scoped prices."""
    normalized_prices: dict[str, float] = {}
    ambiguous_symbols: set[str] = set()
    for instrument_key, raw_price in (prices or {}).items():
        symbol_key = canonical_symbol(instrument_key)
        try:
            price = float(raw_price or 0.0)
        except (TypeError, ValueError):
            continue
        if not symbol_key or price <= 0:
            continue
        previous = normalized_prices.get(symbol_key)
        if previous is not None and abs(previous - price) > max(1e-10, abs(previous) * 1e-10):
            ambiguous_symbols.add(symbol_key)
            continue
        normalized_prices[symbol_key] = price
    for symbol_key in ambiguous_symbols:
        normalized_prices.pop(symbol_key, None)
    if not normalized_prices:
        return 0

    updated = 0
    with get_db_connection() as db:
        cur = db.cursor()
        cur.execute(
            """
            SELECT id, symbol_canonical, side, size, entry_price
            FROM qd_strategy_virtual_positions
            WHERE strategy_id = %s
            FOR UPDATE
            """,
            (int(strategy_id),),
        )
        rows = cur.fetchall() or []
        for row in rows:
            symbol_key = canonical_symbol(row.get("symbol_canonical") or "")
            current_price = _price_for_symbol(normalized_prices, symbol_key)
            if not current_price:
                continue
            size = max(0.0, float(row.get("size") or 0.0))
            entry_price = max(0.0, float(row.get("entry_price") or 0.0))
            if size <= 1e-12 or entry_price <= 0:
                continue
            side = str(row.get("side") or "long").strip().lower()
            unrealized = (
                (entry_price - current_price) * size
                if side == "short"
                else (current_price - entry_price) * size
            )
            notional = entry_price * size
            pnl_percent = unrealized / notional * 100.0 if notional > 0 else 0.0
            cur.execute(
                """
                UPDATE qd_strategy_virtual_positions
                SET current_price = %s,
                    highest_price = GREATEST(highest_price, %s),
                    lowest_price = CASE
                        WHEN lowest_price <= 0 THEN %s
                        ELSE LEAST(lowest_price, %s)
                    END,
                    unrealized_pnl = %s,
                    pnl_percent = %s,
                    updated_at = NOW()
                WHERE id = %s
                """,
                (
                    current_price,
                    current_price,
                    current_price,
                    current_price,
                    unrealized,
                    pnl_percent,
                    int(row.get("id") or 0),
                ),
            )
            updated += int(cur.rowcount or 0)
        db.commit()
        cur.close()
    return updated


def list_virtual_limit_orders(
    strategy_id: int,
    *,
    status: str = "",
    limit: int = 200,
) -> list[dict[str, Any]]:
    """List virtual limit orders for the signal-mode operations screen."""
    normalized_status = str(status or "").strip().lower()
    row_limit = max(1, min(int(limit or 200), 500))
    with get_db_connection() as db:
        cur = db.cursor()
        if normalized_status in {"all", "any"}:
            cur.execute(
                """
                SELECT vo.*, po.client_order_id, po.payload_json
                FROM qd_strategy_virtual_orders vo
                LEFT JOIN pending_orders po ON po.id = vo.pending_order_id
                WHERE vo.strategy_id = %s AND vo.order_type = 'limit'
                ORDER BY vo.id DESC
                LIMIT %s
                """,
                (int(strategy_id), row_limit),
            )
        else:
            target_status = normalized_status or "open"
            cur.execute(
                """
                SELECT vo.*, po.client_order_id, po.payload_json
                FROM qd_strategy_virtual_orders vo
                LEFT JOIN pending_orders po ON po.id = vo.pending_order_id
                WHERE vo.strategy_id = %s AND vo.order_type = 'limit' AND vo.status = %s
                ORDER BY vo.id DESC
                LIMIT %s
                """,
                (int(strategy_id), target_status, row_limit),
            )
        rows = [dict(row) for row in (cur.fetchall() or [])]
        cur.close()
    return rows


def list_virtual_positions(strategy_id: int, symbol: str | None = None) -> list[dict[str, Any]]:
    symbol_key = canonical_symbol(symbol) if symbol else ""
    with get_db_connection() as db:
        cur = db.cursor()
        cur.execute(
            """
            SELECT id, strategy_id, symbol, symbol_canonical, side, size, entry_price,
                   current_price, highest_price, lowest_price, unrealized_pnl,
                   pnl_percent, market_type, strategy_run_id, updated_at
            FROM qd_strategy_virtual_positions
            WHERE strategy_id = %s AND (%s = '' OR symbol_canonical = ANY(%s))
            ORDER BY id DESC
            """,
            (int(strategy_id), symbol_key, _symbol_aliases(symbol_key)),
        )
        rows = cur.fetchall() or []
        cur.close()
    return [dict(row) for row in rows]


def list_virtual_trades(strategy_id: int) -> list[dict[str, Any]]:
    with get_db_connection() as db:
        cur = db.cursor()
        cur.execute(
            """
            SELECT id, strategy_id, symbol, symbol_canonical, type, side, price, amount,
                   value, commission, commission_quote, profit, close_reason,
                   matched_entry_price, market_type, strategy_run_id, pending_order_id,
                   order_intent_id, fill_source, account_equity, exchange_id, leverage,
                   reference_price, commission_rate, slippage_rate, slippage_quote, created_at
            FROM qd_strategy_virtual_trades
            WHERE strategy_id = %s
            ORDER BY id DESC
            """,
            (int(strategy_id),),
        )
        rows = cur.fetchall() or []
        cur.close()
    return [dict(row) for row in rows]


def build_virtual_equity_curve(strategy_id: int, initial_capital: float) -> list[dict[str, Any]]:
    with get_db_connection() as db:
        cur = db.cursor()
        cur.execute(
            """
            SELECT created_at, account_equity
            FROM qd_strategy_virtual_trades
            WHERE strategy_id = %s
            ORDER BY id ASC
            """,
            (int(strategy_id),),
        )
        rows = cur.fetchall() or []
        cur.execute(
            "SELECT COALESCE(SUM(unrealized_pnl), 0) AS unrealized FROM qd_strategy_virtual_positions WHERE strategy_id = %s",
            (int(strategy_id),),
        )
        unrealized = float((cur.fetchone() or {}).get("unrealized") or 0.0)
        cur.execute(
            "SELECT realized_pnl FROM qd_strategy_virtual_accounts WHERE strategy_id = %s",
            (int(strategy_id),),
        )
        account = cur.fetchone() or {}
        cur.close()
    curve: list[dict[str, Any]] = []
    if rows:
        curve.append({"time": _timestamp(rows[0].get("created_at")), "equity": round(float(initial_capital), 2)})
        curve.extend(
            {"time": _timestamp(row.get("created_at")), "equity": round(float(row.get("account_equity") or initial_capital), 2)}
            for row in rows
        )
    latest = float(initial_capital) + float(account.get("realized_pnl") or 0.0) + unrealized
    if not curve or abs(unrealized) > 1e-12:
        curve.append({"time": int(time.time()), "equity": round(latest, 2)})
    return curve


def _mapping(value: Any) -> dict[str, Any]:
    if isinstance(value, Mapping):
        return dict(value)
    if isinstance(value, str) and value.strip():
        try:
            decoded = json.loads(value)
            return decoded if isinstance(decoded, Mapping) else {}
        except (TypeError, ValueError):
            return {}
    return {}


def _naive_utc(value: datetime | None = None) -> datetime:
    moment = value or datetime.now(timezone.utc)
    if moment.tzinfo is not None:
        moment = moment.astimezone(timezone.utc).replace(tzinfo=None)
    return moment


def _virtual_strategy(cur, strategy_id: int) -> dict[str, Any]:
    cur.execute(
        """
        SELECT id, user_id, initial_capital, leverage, execution_mode,
               market_type, symbol, created_at, trading_config
        FROM qd_strategies_trading
        WHERE id = %s
        """,
        (int(strategy_id),),
    )
    return dict(cur.fetchone() or {})


def _maintenance_margin_rate(strategy: Mapping[str, Any]) -> float:
    trading_config = _mapping(strategy.get("trading_config"))
    raw = (
        trading_config.get("maintenance_margin_rate")
        or trading_config.get("liquidation_margin_rate")
    )
    try:
        rate = float(raw)
    except (TypeError, ValueError):
        rate = DEFAULT_MAINTENANCE_MARGIN_RATE
    if rate <= 0:
        rate = DEFAULT_MAINTENANCE_MARGIN_RATE
    try:
        leverage = float(trading_config.get("leverage") or strategy.get("leverage") or 1.0)
    except (TypeError, ValueError):
        leverage = 1.0
    if leverage > 0:
        # The liquidation line must sit below the initial margin requirement,
        # otherwise a position liquidates the moment it is opened.
        rate = min(rate, 0.5 / leverage)
    return max(0.0001, min(0.5, rate))


def _normalized_prices(prices: Mapping[str, Any] | None) -> dict[str, float]:
    normalized: dict[str, float] = {}
    for key, value in (prices or {}).items():
        symbol = canonical_symbol(key)
        try:
            price = float(value or 0.0)
        except (TypeError, ValueError):
            continue
        if symbol and price > 0:
            normalized[symbol] = price
    return normalized


def liquidate_virtual_positions(
    strategy_id: int,
    prices: Mapping[str, Any] | None = None,
    *,
    reason: str = "liquidation",
) -> int:
    """Force-close a virtual account once its equity reaches maintenance margin.

    Returns the number of positions closed. Losses are floored at the remaining
    equity: the account can never end up deeper than zero.
    """
    sid = int(strategy_id or 0)
    if sid <= 0:
        return 0
    marks = _normalized_prices(prices)
    closed = 0
    with get_db_connection() as db:
        cur = db.cursor()
        cur.execute(
            """
            SELECT strategy_id, user_id, initial_cash, cash_balance, realized_pnl,
                   total_commission
            FROM qd_strategy_virtual_accounts
            WHERE strategy_id = %s
            FOR UPDATE
            """,
            (sid,),
        )
        account = dict(cur.fetchone() or {})
        if not account:
            cur.close()
            return 0
        strategy = _virtual_strategy(cur, sid)
        if str(strategy.get("execution_mode") or "").strip().lower() != "signal":
            cur.close()
            return 0
        strategy_trading_config = _mapping(strategy.get("trading_config"))
        strategy_market_type = str(
            strategy_trading_config.get("market_type") or strategy.get("market_type") or ""
        ).strip().lower()
        if strategy_market_type not in _SWAP_MARKET_TYPES:
            # Spot/equity virtual holdings have no maintenance-margin line.
            cur.close()
            return 0
        cur.execute(
            """
            SELECT id, symbol, symbol_canonical, side, size, entry_price,
                   current_price, market_type, strategy_run_id
            FROM qd_strategy_virtual_positions
            WHERE strategy_id = %s AND ABS(size) > 0
            FOR UPDATE
            """,
            (sid,),
        )
        positions = [dict(row) for row in (cur.fetchall() or [])]
        if not positions:
            cur.close()
            return 0

        initial = float(account.get("initial_cash") or strategy.get("initial_capital") or 0.0)
        realized = float(account.get("realized_pnl") or 0.0)
        total_commission = float(account.get("total_commission") or 0.0)
        mmr = _maintenance_margin_rate(strategy)
        trading_config = _mapping(strategy.get("trading_config"))
        try:
            leverage = float(trading_config.get("leverage") or strategy.get("leverage") or 1.0)
        except (TypeError, ValueError):
            leverage = 1.0

        position_marks: list[tuple[dict[str, Any], float]] = []
        unrealized_total = 0.0
        maintenance = 0.0
        for position in positions:
            symbol = canonical_symbol(position.get("symbol_canonical") or position.get("symbol"))
            mark = marks.get(symbol) or float(position.get("current_price") or 0.0)
            if mark <= 0:
                mark = float(position.get("entry_price") or 0.0)
            if mark <= 0:
                # Without a usable mark we cannot judge (or settle) a forced exit.
                cur.close()
                return 0
            side = str(position.get("side") or "long").strip().lower()
            size = abs(float(position.get("size") or 0.0))
            entry = float(position.get("entry_price") or 0.0)
            unrealized = (entry - mark) * size if side == "short" else (mark - entry) * size
            unrealized_total += unrealized
            maintenance += size * mark * mmr
            position_marks.append((position, mark))

        if maintenance <= 0:
            cur.close()
            return 0
        equity = initial + realized + unrealized_total
        if equity > maintenance:
            cur.close()
            return 0

        # A forced close must not be undone by a resting virtual entry order.
        # Cancel the whole chain (virtual order + pending order + intent) like
        # the normal cancellation path does, otherwise dispatch/reconciliation
        # keeps seeing a non-terminal order after the account is liquidated.
        cur.execute(
            """
            SELECT id, pending_order_id, order_intent_id
            FROM qd_strategy_virtual_orders
            WHERE strategy_id = %s AND status = 'open'
            FOR UPDATE
            """,
            (sid,),
        )
        for open_order in [dict(row) for row in (cur.fetchall() or [])]:
            cur.execute(
                """
                UPDATE qd_strategy_virtual_orders
                SET status = 'cancelled', reason = 'liquidation', filled_at = NULL
                WHERE id = %s AND status = 'open'
                """,
                (int(open_order.get("id") or 0),),
            )
            pending_order_id = int(open_order.get("pending_order_id") or 0)
            if pending_order_id > 0:
                cur.execute(
                    """
                    UPDATE pending_orders
                    SET status = 'cancelled', updated_at = NOW()
                    WHERE id = %s AND status IN ('pending', 'processing', 'sent', 'syncing')
                    """,
                    (pending_order_id,),
                )
            order_intent_id = int(open_order.get("order_intent_id") or 0)
            if order_intent_id > 0:
                cur.execute(
                    """
                    UPDATE strategy_order_intents
                    SET status = 'cancelled', updated_at = NOW()
                    WHERE id = %s
                      AND status NOT IN ('filled', 'cancelled', 'rejected', 'failed', 'expired')
                    """,
                    (order_intent_id,),
                )
        gross_total = 0.0
        fee_total = 0.0
        for position, mark in position_marks:
            side = str(position.get("side") or "long").strip().lower()
            size = abs(float(position.get("size") or 0.0))
            entry = float(position.get("entry_price") or 0.0)
            gross = (entry - mark) * size if side == "short" else (mark - entry) * size
            fee = size * mark * VIRTUAL_COMMISSION_RATE
            gross_total += gross
            fee_total += fee
            cur.execute("SELECT -nextval('qd_strategy_virtual_orders_id_seq') AS synthetic_id")
            synthetic_id = int((cur.fetchone() or {}).get("synthetic_id") or 0)
            action = "close_short" if side == "short" else "close_long"
            market_type = str(position.get("market_type") or strategy.get("market_type") or "swap")
            cur.execute(
                """
                INSERT INTO qd_strategy_virtual_orders
                    (user_id, strategy_id, strategy_run_id, pending_order_id, order_intent_id,
                     symbol, side, action, order_type, requested_qty, fill_qty,
                     reference_price, limit_price, fill_price, exchange_id, market_type, leverage,
                     commission_rate, commission_quote, slippage_rate, slippage_quote,
                     status, reason, filled_at)
                VALUES (%s, %s, %s, %s, 0, %s, %s, %s, 'market', %s, %s,
                        %s, 0, %s, '', %s, %s, %s, %s, 0, 0, 'filled', %s, NOW())
                RETURNING id
                """,
                (
                    int(account.get("user_id") or strategy.get("user_id") or 0),
                    sid,
                    int(position.get("strategy_run_id") or 0),
                    synthetic_id,
                    str(position.get("symbol") or symbol),
                    side,
                    action,
                    size,
                    size,
                    mark,
                    mark,
                    market_type,
                    leverage,
                    VIRTUAL_COMMISSION_RATE,
                    fee,
                    reason,
                ),
            )
            virtual_order_id = int((cur.fetchone() or {}).get("id") or 0)
            cur.execute(
                """
                INSERT INTO qd_strategy_virtual_trades
                    (user_id, strategy_id, strategy_run_id, virtual_order_id, pending_order_id,
                     order_intent_id, symbol, symbol_canonical, type, side, price, amount,
                     value, commission, commission_quote, profit, close_reason,
                     matched_entry_price, account_equity, market_type, exchange_id, leverage,
                     reference_price, commission_rate, slippage_rate, slippage_quote,
                     fill_source, created_at)
                VALUES (%s, %s, %s, %s, %s, 0, %s, %s, %s, %s, %s, %s,
                        %s, %s, %s, %s, %s, %s, %s, %s, '', %s, %s, %s, 0, 0,
                        'virtual_liquidation', NOW())
                """,
                (
                    int(account.get("user_id") or strategy.get("user_id") or 0),
                    sid,
                    int(position.get("strategy_run_id") or 0),
                    virtual_order_id,
                    synthetic_id,
                    str(position.get("symbol") or symbol),
                    symbol,
                    action,
                    side,
                    mark,
                    size,
                    size * mark,
                    fee,
                    fee,
                    gross,
                    reason,
                    entry,
                    max(0.0, initial + realized + gross_total - fee_total),
                    market_type,
                    leverage,
                    mark,
                    VIRTUAL_COMMISSION_RATE,
                ),
            )
            cur.execute(
                "DELETE FROM qd_strategy_virtual_positions WHERE id = %s",
                (int(position.get("id") or 0),),
            )
            closed += 1

        realized_after = realized + gross_total - fee_total
        bad_debt = 0.0
        if realized_after < -initial:
            # Forced settlement can never leave the ledger below zero, but the
            # forgiven loss must stay visible: book it as an explicit bad-debt
            # adjustment so trade-ledger PnL keeps summing to the account's
            # realized PnL instead of silently disagreeing with it.
            bad_debt = round(-initial - realized_after, 8)
            realized_after = -initial
        equity_after = initial + realized_after
        if bad_debt > 0:
            cur.execute("SELECT -nextval('qd_strategy_virtual_orders_id_seq') AS synthetic_id")
            adjustment_pending_id = int((cur.fetchone() or {}).get("synthetic_id") or 0)
            cur.execute(
                """
                INSERT INTO qd_strategy_virtual_orders
                    (user_id, strategy_id, strategy_run_id, pending_order_id, order_intent_id,
                     symbol, side, action, order_type, requested_qty, fill_qty,
                     reference_price, limit_price, fill_price, exchange_id, market_type, leverage,
                     commission_rate, commission_quote, slippage_rate, slippage_quote,
                     status, reason, filled_at)
                VALUES (%s, %s, 0, %s, 0, '', '', 'bad_debt', 'adjustment', 0, 0,
                        0, 0, 0, '', %s, %s, 0, 0, 0, 0, 'filled', 'bad_debt', NOW())
                RETURNING id
                """,
                (
                    int(account.get("user_id") or strategy.get("user_id") or 0),
                    sid,
                    adjustment_pending_id,
                    strategy_market_type or "swap",
                    leverage,
                ),
            )
            adjustment_virtual_order_id = int((cur.fetchone() or {}).get("id") or 0)
            cur.execute(
                """
                INSERT INTO qd_strategy_virtual_trades
                    (user_id, strategy_id, strategy_run_id, virtual_order_id, pending_order_id,
                     order_intent_id, symbol, symbol_canonical, type, side, price, amount,
                     value, commission, commission_quote, profit, close_reason,
                     matched_entry_price, account_equity, market_type, exchange_id, leverage,
                     reference_price, commission_rate, slippage_rate, slippage_quote,
                     fill_source, created_at)
                VALUES (%s, %s, 0, %s, %s, 0, '', '', 'bad_debt', '', 0, 0,
                        0, 0, 0, %s, 'bad_debt',
                        0, 0, %s, '', %s, 0, 0, 0, 0,
                        'virtual_liquidation', NOW())
                """,
                (
                    int(account.get("user_id") or strategy.get("user_id") or 0),
                    sid,
                    adjustment_virtual_order_id,
                    adjustment_pending_id,
                    bad_debt,
                    strategy_market_type or "swap",
                    leverage,
                ),
            )
        total_commission += fee_total
        cur.execute(
            """
            UPDATE qd_strategy_virtual_accounts
            SET cash_balance = initial_cash + %s,
                realized_pnl = %s,
                total_commission = %s,
                updated_at = NOW()
            WHERE strategy_id = %s
            """,
            (realized_after, realized_after, total_commission, sid),
        )
        db.commit()
        cur.close()

    if closed:
        try:
            from app.utils.strategy_runtime_logs import append_strategy_log

            append_strategy_log(
                sid,
                "warning",
                f"Virtual account liquidated at maintenance margin: {closed} position(s) closed, "
                f"equity={round(equity_after, 8)}",
            )
        except Exception:  # pragma: no cover - logging must never break settlement
            logger.debug("Virtual liquidation log write failed for strategy=%s", sid)
        logger.warning(
            "Virtual strategy %s liquidated: positions=%s equity=%s",
            sid,
            closed,
            round(equity_after, 8),
        )
    return closed


def _binance_symbol(symbol: Any) -> str:
    text = str(symbol or "").upper()
    for separator in ("/", "-", "_", ":"):
        text = text.replace(separator, "")
    return "".join(ch for ch in text if ch.isalnum())


def _http_json(url: str, params: Mapping[str, Any]) -> Any:
    import requests

    response = requests.get(
        url,
        params=dict(params),
        timeout=6,
        headers={"User-Agent": "QuantDinger/1.0"},
    )
    response.raise_for_status()
    return response.json()


def _binance_funding_history(symbol: str, start_ms: int, end_ms: int) -> list[tuple[int, float]]:
    """Fetch settled funding rates from Binance's public futures endpoint."""
    url = "https://fapi.binance.com/fapi/v1/fundingRate"
    cursor = max(0, int(start_ms))
    end = int(end_ms)
    out: list[tuple[int, float]] = []
    for _ in range(20):
        if cursor > end:
            break
        data = _http_json(
            url,
            {"symbol": symbol, "startTime": cursor, "endTime": end, "limit": 1000},
        )
        if not isinstance(data, list) or not data:
            break
        for item in data:
            try:
                funding_time = int(item.get("fundingTime") or 0)
                rate = float(item.get("fundingRate") or 0.0)
            except (TypeError, ValueError):
                continue
            if funding_time > 0:
                out.append((funding_time, rate))
        if len(data) < 1000:
            break
        cursor = int(data[-1].get("fundingTime") or cursor) + 1
    return out


def _binance_close_map(symbol: str, start_ms: int, end_ms: int) -> dict[int, float]:
    """Hourly close prices keyed by candle open time (ms) for settlement marks."""
    url = "https://fapi.binance.com/fapi/v1/klines"
    cursor = max(0, int(start_ms))
    end = int(end_ms)
    closes: dict[int, float] = {}
    range_ms = max(0, end - cursor)
    limit = max(2, min(1500, int(range_ms // (60 * 60 * 1000)) + 2))
    for _ in range(10):
        if cursor > end:
            break
        data = _http_json(
            url,
            {
                "symbol": symbol,
                "interval": "1h",
                "startTime": cursor,
                "endTime": end,
                "limit": limit,
            },
        )
        if not isinstance(data, list) or not data:
            break
        for item in data:
            try:
                opened = int(item[0])
                close = float(item[4])
            except (TypeError, ValueError, IndexError):
                continue
            if close > 0:
                closes[opened] = close
        if len(data) < limit:
            break
        cursor = int(data[-1][0]) + 60 * 60 * 1000
        limit = 1500
    return closes


def _gate_contract(symbol: Any) -> str:
    text = str(symbol or "").upper().strip()
    text = text.split("@", 1)[0]
    if ":" in text:
        text = text.split(":", 1)[-1]
    for separator in ("/", "-", ":"):
        text = text.replace(separator, "_")
    return text


def _gate_funding_history(contract: str, start_ms: int, end_ms: int) -> list[tuple[int, float]]:
    """Gate.io public USDT-perp funding history (reachable from the Pi)."""
    url = "https://api.gateio.ws/api/v4/futures/usdt/funding_rate"
    cursor_s = max(0, int(start_ms // 1000))
    end_s = int(end_ms // 1000)
    out: list[tuple[int, float]] = []
    for _ in range(20):
        if cursor_s > end_s:
            break
        data = _http_json(
            url,
            {"contract": contract, "from": cursor_s, "to": end_s, "limit": 1000},
        )
        if not isinstance(data, list) or not data:
            break
        for item in data:
            try:
                funding_ms = int(float(item.get("t") or 0)) * 1000
                rate = float(item.get("r") or 0.0)
            except (TypeError, ValueError):
                continue
            if funding_ms > 0:
                out.append((funding_ms, rate))
        if len(data) < 1000:
            break
        cursor_s = int(float(data[-1].get("t") or cursor_s)) + 1
    return out


def _gate_close_map(contract: str, start_ms: int, end_ms: int) -> dict[int, float]:
    url = "https://api.gateio.ws/api/v4/futures/usdt/candlesticks"
    cursor_s = max(0, int(start_ms // 1000))
    end_s = int(end_ms // 1000)
    closes: dict[int, float] = {}
    # Gate rejects `limit` together with `from`/`to`; page in <=999h windows.
    for _ in range(40):
        if cursor_s > end_s:
            break
        chunk_end = min(end_s, cursor_s + 999 * 60 * 60)
        data = _http_json(
            url,
            {
                "contract": contract,
                "interval": "1h",
                "from": cursor_s,
                "to": chunk_end,
            },
        )
        if not isinstance(data, list) or not data:
            break
        for item in data:
            try:
                opened = int(float(item.get("t") or 0)) * 1000
                close = float(item.get("c") or 0.0)
            except (TypeError, ValueError):
                continue
            if close > 0:
                closes[opened] = close
        if chunk_end >= end_s:
            break
        cursor_s = chunk_end + 1
    return closes


def _funding_history(symbol: str, start_ms: int, end_ms: int) -> tuple[str, list[tuple[int, float]]]:
    """Try Binance first, then Gate.io (China-reachable fallback)."""
    attempts = (
        ("binance", lambda: _binance_funding_history(_binance_symbol(symbol), start_ms, end_ms)),
        ("gate", lambda: _gate_funding_history(_gate_contract(symbol), start_ms, end_ms)),
    )
    for source_id, fetch in attempts:
        try:
            rows = fetch()
        except Exception as exc:
            logger.debug("Funding history via %s failed: %s", source_id, exc)
            continue
        if rows:
            return source_id, rows
    return "", []


def _close_map(symbol: str, start_ms: int, end_ms: int) -> dict[int, float]:
    attempts = (
        lambda: _binance_close_map(_binance_symbol(symbol), start_ms, end_ms),
        lambda: _gate_close_map(_gate_contract(symbol), start_ms, end_ms),
    )
    for fetch in attempts:
        try:
            closes = fetch()
        except Exception as exc:
            logger.debug("Funding price history failed: %s", exc)
            continue
        if closes:
            return closes
    return {}


def _settlement_price(closes: Mapping[int, float], funding_ms: int, fallback: float) -> float:
    hour_ms = 60 * 60 * 1000
    key = (int(funding_ms) // hour_ms) * hour_ms
    if key in closes:
        return float(closes[key])
    earlier = [ts for ts in closes if ts <= funding_ms]
    if earlier:
        return float(closes[max(earlier)])
    return float(fallback or 0.0)


# A position cycle ends only when the position is fully closed. Partial
# reductions (reduce_long/reduce_short) must never restart the funding clock,
# otherwise the next sweep would back-charge the whole holding period at the
# current size.
_ZERO_POSITION_EPSILON = 1e-9


def _position_cycle_start_from_trades(
    rows: Any,
    *,
    initial_size: float = 0.0,
    initial_start: datetime | None = None,
) -> datetime | None:
    """Return the first trade timestamp after the position was last flat.

    Replays the trade ledger for one (strategy, symbol, side) so a partial
    reduction that leaves size > 0 does not look like the cycle start.
    `initial_size`/`initial_start` carry the state at the start of a bounded
    replay window (a position already open before the window). Returns None
    when the ledger is inconsistent (open position but no entry after the last
    full close); callers must then skip funding instead of guessing a start.
    """
    net_size = max(0.0, float(initial_size or 0.0))
    cycle_start: datetime | None = initial_start if net_size > _ZERO_POSITION_EPSILON else None
    for row in rows or []:
        action = str(row.get("type") or "").strip().lower()
        try:
            amount = abs(float(row.get("amount") or 0.0))
        except (TypeError, ValueError):
            amount = 0.0
        if action in _ENTRY_ACTIONS:
            if net_size <= _ZERO_POSITION_EPSILON:
                cycle_start = row.get("created_at")
            net_size += amount
        elif action in _EXIT_ACTIONS:
            net_size = max(0.0, net_size - amount)
            if net_size <= _ZERO_POSITION_EPSILON:
                cycle_start = None
    return cycle_start if hasattr(cycle_start, "timestamp") else None


def _position_cycle_start(
    cur: Any,
    strategy_id: int,
    symbol: str,
    side: str,
    *,
    window_start: datetime | None = None,
) -> datetime | None:
    """Replay the trade ledger, bounded to `window_start` when provided.

    Only the part of the cycle inside the funding backfill window can change
    the accrual start, so older trades are summarised into a carried net size
    instead of being fetched row by row.
    """
    params = (int(strategy_id), symbol, side)
    initial_size = 0.0
    if window_start is not None:
        cur.execute(
            """
            SELECT COALESCE(SUM(CASE
                       WHEN LOWER(type) IN ('open_long', 'add_long', 'open_short', 'add_short')
                           THEN amount
                       WHEN LOWER(type) IN ('close_long', 'close_short', 'reduce_long', 'reduce_short')
                           THEN -amount
                       ELSE 0
                   END), 0) AS net_size
            FROM qd_strategy_virtual_trades
            WHERE strategy_id = %s AND symbol_canonical = %s AND side = %s
              AND created_at < %s
            """,
            params + (window_start,),
        )
        try:
            initial_size = float((cur.fetchone() or {}).get("net_size") or 0.0)
        except (TypeError, ValueError):
            initial_size = 0.0
    if window_start is not None:
        cur.execute(
            """
            SELECT created_at, type, amount
            FROM qd_strategy_virtual_trades
            WHERE strategy_id = %s AND symbol_canonical = %s AND side = %s
              AND created_at >= %s
            ORDER BY created_at, id
            """,
            params + (window_start,),
        )
    else:
        cur.execute(
            """
            SELECT created_at, type, amount
            FROM qd_strategy_virtual_trades
            WHERE strategy_id = %s AND symbol_canonical = %s AND side = %s
            ORDER BY created_at, id
            """,
            params,
        )
    return _position_cycle_start_from_trades(
        cur.fetchall() or [],
        initial_size=initial_size,
        initial_start=window_start,
    )


def _funding_boundary_crossed(since: datetime, moment: datetime) -> bool:
    """True when an 8h settlement boundary (00/08/16 UTC) lies in (since, moment].

    Funding settles on fixed clock boundaries, not every 8 hours of holding
    time: a position opened at 07:59 and closed at 08:30 still pays the 08:00
    settlement. Comparing wall-clock duration would skip that settlement.
    """
    span = int(_FUNDING_SETTLEMENT_SECONDS)
    anchor = datetime(1970, 1, 1)
    since_bucket = int((since - anchor).total_seconds()) // span
    moment_bucket = int((moment - anchor).total_seconds()) // span
    return moment_bucket > since_bucket


def accrue_virtual_funding(
    strategy_id: int,
    *,
    now: datetime | None = None,
    force: bool = False,
    max_lookback_days: int = 120,
) -> float:
    """Accrue settled perpetual funding into a virtual account.

    Uses Binance/Gate.io public funding-rate history (no credentials needed),
    writes one `qd_strategy_funding_fees` row per settlement and deducts the
    payment from the virtual account's realised PnL, which is what every equity
    view reads for signal strategies.
    """
    sid = int(strategy_id or 0)
    if sid <= 0:
        return 0.0
    moment = _naive_utc(now)
    mono = time.monotonic()
    if not force and mono - float(_funding_sync_last.get(sid, 0.0)) < 300.0:
        return 0.0

    with get_db_connection() as db:
        cur = db.cursor()
        strategy = _virtual_strategy(cur, sid)
        if str(strategy.get("execution_mode") or "").strip().lower() != "signal":
            cur.close()
            return 0.0
        trading_config = _mapping(strategy.get("trading_config"))
        market_type = str(
            trading_config.get("market_type") or strategy.get("market_type") or ""
        ).strip().lower()
        if market_type not in _SWAP_MARKET_TYPES:
            cur.close()
            return 0.0
        cur.execute(
            """
            SELECT id, user_id, symbol, symbol_canonical, side, size, entry_price,
                   current_price, strategy_run_id
            FROM qd_strategy_virtual_positions
            WHERE strategy_id = %s AND ABS(size) > 0
            """,
            (sid,),
        )
        positions = [dict(row) for row in (cur.fetchall() or [])]
        if not positions:
            cur.close()
            return 0.0
        cur.execute(
            "SELECT initial_cash, realized_pnl FROM qd_strategy_virtual_accounts WHERE strategy_id = %s",
            (sid,),
        )
        account = dict(cur.fetchone() or {})
        if not account:
            cur.close()
            return 0.0

        earliest = moment - timedelta(days=max(1, int(max_lookback_days)))
        try:
            max_backfill_days = max(
                1, int(os.getenv("VIRTUAL_FUNDING_MAX_BACKFILL_DAYS", "7"))
            )
        except (TypeError, ValueError):
            max_backfill_days = 7

        jobs: list[dict[str, Any]] = []
        skipped_unknown_since = 0
        for position in positions:
            symbol = canonical_symbol(position.get("symbol_canonical") or position.get("symbol"))
            if not symbol:
                continue
            side = str(position.get("side") or "long").strip().lower()
            # Funding starts when the *current* position cycle began. A partial
            # reduction must not reset that point, and a previous cycle's
            # funding rows must not pull it backwards.
            position_since = _position_cycle_start(
                cur,
                sid,
                symbol,
                side,
                window_start=moment - timedelta(days=max_backfill_days),
            )
            cur.execute(
                """
                SELECT MAX(occurred_at) AS since
                FROM qd_strategy_funding_fees
                WHERE strategy_id = %s AND exchange_id = 'virtual' AND symbol = %s
                  AND COALESCE(raw_json->>'side', '') = %s
                """,
                (sid, symbol, side),
            )
            funding_since = (cur.fetchone() or {}).get("since")
            if not hasattr(position_since, "timestamp"):
                # An open position with no replayable entry is a ledger we
                # cannot reason about. Fail closed: never fall back to the
                # strategy creation time and back-charge at today's size.
                skipped_unknown_since += 1
                continue
            since_dt = _naive_utc(position_since)
            if hasattr(funding_since, "timestamp"):
                since_dt = max(since_dt, _naive_utc(funding_since))
            # Never back-charge more than a short window in one sweep. The
            # settlement size is today's position size, so closing a long gap
            # (first deploy, worker outage, long unaccrued cycle) would erase
            # the account and trigger a liquidation on otherwise healthy
            # positions. Undercharging a recovery gap is the safe direction.
            since_dt = max(since_dt, moment - timedelta(days=max_backfill_days))
            if since_dt < earliest:
                since_dt = earliest
            if not force and not _funding_boundary_crossed(since_dt, moment):
                # No 8h settlement boundary has passed since the last accrual.
                continue
            jobs.append(
                {"position": position, "symbol": symbol, "side": side, "since": since_dt}
            )
        if skipped_unknown_since:
            logger.warning(
                "Virtual funding skipped %s position(s) with no traceable cycle start: strategy=%s",
                skipped_unknown_since,
                sid,
            )
        cur.close()

    if not jobs:
        _funding_sync_last[sid] = mono
        return 0.0

    user_id = int(account.get("user_id") or strategy.get("user_id") or 0)
    # Network phase: resolve settlements and marks before touching a pooled
    # connection, so a slow public endpoint can never pin a DB session.
    payments: list[dict[str, Any]] = []
    for job in jobs:
        position = job["position"]
        symbol = job["symbol"]
        side = job["side"]
        size = abs(float(position.get("size") or 0.0))
        if size <= 0:
            continue
        start_ms = int(job["since"].replace(tzinfo=timezone.utc).timestamp() * 1000)
        end_ms = int(moment.replace(tzinfo=timezone.utc).timestamp() * 1000)
        source_id, settlements = _funding_history(symbol, start_ms, end_ms)
        if not settlements:
            continue
        fallback_price = float(position.get("current_price") or position.get("entry_price") or 0.0)
        closes = _close_map(symbol, start_ms, end_ms)
        for funding_ms, rate in settlements:
            if funding_ms > end_ms or rate == 0:
                continue
            price = _settlement_price(closes, funding_ms, fallback_price)
            if price <= 0:
                continue
            # Positive funding means longs pay shorts.
            direction = 1.0 if side == "long" else -1.0
            amount = -direction * size * price * rate
            if amount == 0:
                continue
            payments.append(
                {
                    "symbol": symbol,
                    "amount": amount,
                    "rate": rate,
                    "price": price,
                    "size": size,
                    "side": side,
                    "source_id": source_id,
                    "occurred_at": datetime.fromtimestamp(
                        funding_ms / 1000.0, tz=timezone.utc
                    ).replace(tzinfo=None),
                    # Source-independent identity so the unique constraint also
                    # serializes the same settlement across venues.
                    "external_id": f"virtual:{symbol}:{funding_ms}:{side}",
                }
            )

    total_payment = 0.0
    inserted = 0
    if payments:
        with get_db_connection() as db:
            cur = db.cursor()
            # Serialize accrual per strategy across processes; the duplicate
            # check below is then a true check-then-act inside one transaction.
            cur.execute(
                "SELECT pg_advisory_xact_lock(hashtext(%s))",
                (f"virtual-funding:{sid}",),
            )
            for payment in payments:
                symbol = payment["symbol"]
                occurred_at = payment["occurred_at"]
                # The trading worker (behind a proxy) and the API worker (direct)
                # may resolve the same settlement through different venues with
                # slightly different timestamps. Dedupe by settlement minute so
                # a settlement is never charged twice.
                cur.execute(
                    """
                    SELECT 1
                    FROM qd_strategy_funding_fees
                    WHERE strategy_id = %s AND exchange_id = 'virtual' AND symbol = %s
                      AND date_trunc('minute', occurred_at) = date_trunc('minute', %s::timestamp)
                      AND COALESCE(raw_json->>'side', '') = %s
                    LIMIT 1
                    """,
                    (sid, symbol, occurred_at, payment["side"]),
                )
                if cur.fetchone():
                    continue
                cur.execute(
                    """
                    INSERT INTO qd_strategy_funding_fees
                        (user_id, strategy_id, credential_id, exchange_id, symbol, asset, amount,
                         allocation_ratio, external_id, occurred_at, raw_json)
                    VALUES (%s, %s, 0, 'virtual', %s, 'USDT', %s, 1, %s, %s, %s::jsonb)
                    ON CONFLICT (credential_id, exchange_id, external_id, strategy_id) DO NOTHING
                    """,
                    (
                        user_id,
                        sid,
                        symbol,
                        payment["amount"],
                        payment["external_id"],
                        occurred_at,
                        json.dumps(
                            {
                                "funding_rate": payment["rate"],
                                "mark_price": payment["price"],
                                "size": payment["size"],
                                "side": payment["side"],
                                "source": f"{payment['source_id']}_public_funding",
                            },
                            ensure_ascii=False,
                        ),
                    ),
                )
                if int(cur.rowcount or 0) > 0:
                    total_payment += payment["amount"]
                    inserted += 1
            if inserted:
                # Relative update: another worker may have committed funding while
                # this one was fetching history, and must not be overwritten.
                cur.execute(
                    """
                    UPDATE qd_strategy_virtual_accounts
                    SET realized_pnl = GREATEST(realized_pnl + %s, -initial_cash),
                        cash_balance = GREATEST(initial_cash + realized_pnl + %s, 0),
                        updated_at = NOW()
                    WHERE strategy_id = %s
                    """,
                    (total_payment, total_payment, sid),
                )
            db.commit()
            cur.close()

    _funding_sync_last[sid] = mono
    if inserted:
        logger.info(
            "Virtual funding accrued: strategy=%s settlements=%s payment=%s",
            sid,
            inserted,
            round(total_payment, 8),
        )
    return total_payment


def _public_marks(strategy: Mapping[str, Any], symbols: list[str]) -> dict[str, float]:
    """Fetch public last prices for the strategy's crypto instruments."""
    if not symbols:
        return {}
    try:
        from app.data_sources import DataSourceFactory
    except Exception:  # pragma: no cover - import path changed upstream
        return {}
    trading_config = _mapping(strategy.get("trading_config"))
    exchange_config = _mapping(strategy.get("exchange_config"))
    exchange_id = str(
        trading_config.get("exchange_id") or exchange_config.get("exchange_id") or ""
    ).strip()
    market_type = str(
        trading_config.get("market_type") or strategy.get("market_type") or "swap"
    ).strip().lower()
    marks: dict[str, float] = {}
    try:
        quotes = DataSourceFactory.get_tickers(
            "Crypto",
            symbols,
            exchange_id=exchange_id or None,
            market_type=market_type or None,
        )
        for symbol in symbols:
            ticker = quotes.get(symbol) or quotes.get(symbol.upper()) or {}
            price = float(ticker.get("last") or ticker.get("close") or 0.0)
            if price > 0:
                marks[symbol] = price
    except Exception as exc:  # pragma: no cover - network dependent
        logger.debug("Virtual mark price fetch failed: %s", exc)
    return marks


def sync_virtual_accounts() -> dict[str, int]:
    """Mark, fund and liquidate every signal strategy holding virtual positions.

    Safe to call from a background reconciliation worker: it only touches
    `qd_strategy_virtual_*` ledgers and never the live execution path.
    """
    global _virtual_account_sync_last
    mono = time.monotonic()
    if mono - _virtual_account_sync_last < 30.0:
        return {"strategies": 0, "marked": 0, "liquidated": 0}
    _virtual_account_sync_last = mono
    try:
        with get_db_connection() as db:
            cur = db.cursor()
            cur.execute(
                """
                SELECT DISTINCT strategy_id
                FROM qd_strategy_virtual_positions
                WHERE ABS(size) > 0
                ORDER BY strategy_id
                """
            )
            strategy_ids = [int(row.get("strategy_id") or 0) for row in (cur.fetchall() or [])]
            cur.close()
    except Exception as exc:
        logger.debug("Virtual account sync query failed: %s", exc)
        return {"strategies": 0, "marked": 0, "liquidated": 0}

    try:
        max_strategies = max(1, int(os.getenv("VIRTUAL_ACCOUNT_SYNC_MAX_STRATEGIES", "50")))
    except (TypeError, ValueError):
        max_strategies = 50
    try:
        budget_seconds = max(5.0, float(os.getenv("VIRTUAL_ACCOUNT_SYNC_BUDGET_SEC", "60")))
    except (TypeError, ValueError):
        budget_seconds = 60.0
    started = time.monotonic()
    marked = 0
    liquidated = 0
    touched = 0
    for sid in strategy_ids[:max_strategies]:
        if sid <= 0:
            continue
        if time.monotonic() - started > budget_seconds:
            logger.warning(
                "Virtual account sweep budget exhausted after %s strategies",
                touched,
            )
            break
        try:
            with get_db_connection() as db:
                cur = db.cursor()
                strategy = _virtual_strategy(cur, sid)
                if str(strategy.get("execution_mode") or "").strip().lower() != "signal":
                    cur.close()
                    continue
                cur.execute(
                    """
                    SELECT DISTINCT symbol
                    FROM qd_strategy_virtual_positions
                    WHERE strategy_id = %s AND ABS(size) > 0
                    """,
                    (sid,),
                )
                symbols = [
                    str(row.get("symbol") or "")
                    for row in (cur.fetchall() or [])
                    if str(row.get("symbol") or "").strip()
                ]
                cur.close()
            marks = _public_marks(strategy, symbols)
            if marks:
                marked += int(mark_virtual_positions(sid, marks) or 0)
            accrue_virtual_funding(sid)
            liquidated += int(liquidate_virtual_positions(sid, marks) or 0)
            touched += 1
        except Exception as exc:
            logger.debug("Virtual account sync skipped for strategy=%s: %s", sid, exc)
    return {"strategies": touched, "marked": marked, "liquidated": liquidated}


def _timestamp(value: Any) -> int:
    if hasattr(value, "timestamp"):
        return int(value.timestamp())
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return int(time.time())


__all__ = [
    "VirtualFillTransition",
    "accrue_virtual_funding",
    "build_virtual_equity_curve",
    "calculate_virtual_limit_fill_price",
    "calculate_virtual_fill",
    "cancel_virtual_limit_orders",
    "canonical_symbol",
    "execute_virtual_signal_order",
    "liquidate_virtual_positions",
    "list_virtual_limit_orders",
    "list_virtual_positions",
    "list_virtual_trades",
    "mark_virtual_positions",
    "match_virtual_limit_orders",
    "settle_virtual_pending_order",
    "sync_virtual_accounts",
]

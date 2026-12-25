"""Signal-mode virtual execution and notification dispatch."""

from __future__ import annotations

import logging
import time
from typing import Any, Callable, Mapping

from app.utils.pnl import calc_notional_value
from app.services.notifications.email_templates import strategy_messages


def dispatch_virtual_signal_order(
    *,
    worker: Any,
    order_row: Mapping[str, Any],
    payload: Mapping[str, Any],
    order_id: int,
    strategy_id: Any,
    strategy_name: str,
    signal_type: Any,
    symbol: Any,
    price: float,
    amount: float,
    direction: str,
    notification_config: Any,
    append_log: Callable[..., Any],
    logger: logging.Logger,
) -> None:
    """Fill the isolated virtual ledger, then send best-effort notifications."""
    try:
        from app.services.virtual_trading import execute_virtual_signal_order

        virtual_fill = execute_virtual_signal_order(dict(order_row), dict(payload))
    except Exception as exc:
        worker._mark_failed(order_id=order_id, error=f"virtual_fill_failed:{exc}"[:500])
        logger.exception(
            "Virtual fill failed: strategy_id=%s pending_id=%s signal=%s symbol=%s",
            strategy_id,
            order_id,
            signal_type,
            symbol,
        )
        append_log(
            int(strategy_id or 0),
            "error",
            "strategyRuntime.virtualFillFailed",
        )
        return

    if virtual_fill.get("status") == "cancelled":
        return

    resolved_notification_config = notification_config
    if not resolved_notification_config and strategy_id:
        resolved_notification_config = worker._load_notification_config(int(strategy_id))
    from app.services.pending_orders.rebalance_batches import individual_notification_config

    resolved_notification_config = individual_notification_config(resolved_notification_config, payload)

    stake_quote = calc_notional_value(price, amount) or amount
    message_args = dict(
        strategy_id=int(strategy_id or 0),
        strategy_name=str(strategy_name or ""),
        symbol=str(symbol or ""),
        signal_type=str(signal_type or ""),
        price=price,
        stake_amount=float(stake_quote),
        direction=str(direction or "long"),
        notification_config=(
            resolved_notification_config
            if isinstance(resolved_notification_config, dict)
            else {}
        ),
        extra={
            "pending_order_id": order_id,
            "mode": "signal",
            "virtual_order_id": int(virtual_fill.get("virtual_order_id") or 0),
            "virtual_fill_price": float(virtual_fill.get("fill_price") or 0.0),
            "deferred_reason": str(virtual_fill.get("deferred_reason") or ""),
        },
    )
    virtual_status = str(virtual_fill.get("status") or "filled").strip().lower()
    virtual_note = f"virtual_{virtual_status}={int(virtual_fill.get('virtual_order_id') or 0)}"
    group = payload.get("rebalance_group_id")
    individual = bool(resolved_notification_config.get("channels") or not group)
    initial_note = (f"{virtual_note};notification_pending" if individual
                    else f"{virtual_note};batch_notification_pending={group}")[:200]
    worker._mark_sent(
        order_id=order_id,
        note=initial_note,
        filled=float(virtual_fill.get("fill_quantity") or 0.0),
        avg_price=float(virtual_fill.get("fill_price") or 0.0),
        executed_at=int(time.time()) if virtual_status == "filled" else None,
        final_filled=virtual_status == "filled",
        preserve_intent_terminal=True,
    )

    def deliver():
        try:
            results = worker._notifier.notify_signal(**message_args) if individual else {}
        except Exception as exc:
            logger.warning("Virtual notification failed pending_id=%s err=%s", order_id, type(exc).__name__)
            results = {}
        try:
            note, level, message = _notification_outcome(
                results or {}, virtual_fill, virtual_status, virtual_note, payload,
                resolved_notification_config, symbol, order_id,
            )
            append_log(int(strategy_id or 0), level, message)
            if individual:
                _record_delivery(order_id, initial_note, note[:200])
        except Exception:
            logger.warning("Virtual notification reporting failed pending_id=%s", order_id, exc_info=True)

    scheduler = getattr(worker, "_dispatch_scheduler", None)
    if individual and scheduler and scheduler.schedule_notice(strategy_id, deliver):
        return
    deliver()


def _record_delivery(order_id, initial_note, note):
    from app.utils.db import get_db_connection

    with get_db_connection() as db:
        cur = db.cursor()
        cur.execute(
            """UPDATE pending_orders SET dispatch_note = %s
               WHERE id = %s AND execution_mode = 'signal' AND dispatch_note = %s
                 AND status IN ('sent', 'filled')""",
            (note, order_id, initial_note),
        )
        db.commit()
        cur.close()


def _notification_outcome(results, virtual_fill, virtual_status, virtual_note, payload,
                          resolved_notification_config, symbol, order_id):

    attempted = list(results.keys())
    ok_channels = [channel for channel, result in results.items() if (result or {}).get("ok")]
    fail_channels = [channel for channel, result in results.items() if not (result or {}).get("ok")]
    deferred_reason = str(virtual_fill.get("deferred_reason") or "").strip().lower()

    if not results and payload.get("rebalance_group_id"):
        note = f"{virtual_note};batch_notification_pending={payload['rebalance_group_id']}"
        level = "signal"
        messages = strategy_messages(resolved_notification_config.get("language"))
        message = messages["rebalance"]["virtual_log"].format(symbol=symbol, id=order_id)
    elif ok_channels:
        note = f"{virtual_note};notified_ok={','.join(ok_channels)}"
        if fail_channels:
            note += f";fail={','.join(fail_channels)}"
        level = "signal"
        if deferred_reason == "market_closed":
            message = "strategyRuntime.virtualOrderDeferredMarketClosed"
        elif virtual_status == "open":
            message = "strategyRuntime.virtualLimitOrderOpened"
        else:
            message = "strategyRuntime.virtualFillCompleted"
    else:
        first_error = next(
            (
                f"{channel}:{(results.get(channel) or {}).get('error')}"
                for channel in attempted
                if (results.get(channel) or {}).get("error")
            ),
            "",
        )
        note = f"{virtual_note};notify_failed={first_error or 'no_channel'}"
        level = "warning"
        if deferred_reason == "market_closed":
            message = "strategyRuntime.virtualOrderDeferredMarketClosedNotificationFailed"
        elif virtual_status == "open":
            message = "strategyRuntime.virtualLimitOrderOpenedNotificationFailed"
        else:
            message = "strategyRuntime.virtualFillNotificationFailed"

    return note, level, message

"""Submit persisted manual protection without replaying uncertain exchange writes."""

from app.services.quick_trade import protection_journal
from app.utils.logger import get_logger
from app.services.quick_trade.orders import quick_trade_protection_status
from app.services.quick_trade.protection_policy import validate_manual_protection


def finish_recorded_protection(trade_id, metadata, client, *, submit, **kwargs):
    requested = any(float(kwargs.get(key) or 0) > 0 for key in (
        "tp_price", "sl_price", "trailing_stop_pct",
    ))
    responses, error = [], ""
    try:
        if requested and not trade_id:
            raise ValueError("quickTrade.protection.reviewRequired")
        responses = submit(client, **kwargs)
    except Exception as exc:
        responses = list(getattr(exc, "responses", []))
        get_logger(__name__).warning("Manual protection submission failed (%s)", type(exc).__name__)
        error = "quickTrade.protection.reviewRequired"
    status, error = quick_trade_protection_status(
        requested=requested, market_type=kwargs["market_type"],
        filled_qty=kwargs["filled_qty"], avg_price=kwargs["avg_price"],
        responses=responses, error=error,
    )
    metadata.update(
        native_protection=responses, native_protection_error=error,
        protection_status=status,
        protected_filled_qty=kwargs["filled_qty"] if status == "attached" else 0.0,
    )
    if requested:
        try:
            protection_journal.save_protection_metadata(trade_id, metadata)
        except Exception:
            return "failed", "quickTrade.protection.reviewRequired"
    return status, error


def reconcile_filled_protection(
    row, metadata, client, *, cumulative_filled, cumulative_avg, epsilon,
    exchange_config, market_type, margin_mode, client_order_id, submit,
):
    """Return changed/error, or None if another writer changed the claimed row."""
    delta = cumulative_filled - max(0.0, float(metadata.get("protected_filled_qty") or 0))
    previous_metadata = dict(metadata)
    error = str(metadata.get("native_protection_error") or "")
    if metadata.get("protection_status") == "dispatching":
        error = "quickTrade.protection.reviewRequired"
        metadata.update(protection_status="failed", native_protection_error=error)
        return True, error
    if metadata.get("protection_status") == "failed":
        return False, error
    requested = any(float(value or 0) > 0 for value in (
        row.get("tp_price"), row.get("sl_price"), metadata.get("trailing_stop_pct"),
    ))
    if not requested or delta <= epsilon or cumulative_avg <= 0:
        return False, error
    metadata["protection_status"] = "dispatching"
    if not protection_journal.claim_protection_submission(row["id"], previous_metadata, metadata):
        return None
    prior = metadata.get("native_protection")
    prior = list(prior) if isinstance(prior, list) else []
    try:
        validate_manual_protection(
            {**metadata, "tp_price": row.get("tp_price"), "sl_price": row.get("sl_price")},
            exchange_id=exchange_config.get("exchange_id"), market_type=market_type,
        )
        responses = submit(
            client, symbol=str(row.get("symbol") or ""), side=str(row.get("side") or ""),
            filled_qty=delta, avg_price=cumulative_avg,
            tp_price=float(row.get("tp_price") or 0), sl_price=float(row.get("sl_price") or 0),
            market_type=market_type, exchange_config=exchange_config,
            leverage=float(row.get("leverage") or 1), margin_mode=margin_mode,
            client_order_id=client_order_id,
            trailing_stop_pct=float(metadata.get("trailing_stop_pct") or 0),
            trailing_activation_pct=float(metadata.get("trailing_activation_pct") or 0),
        )
        if not responses or any(item.get("managed_by") == "strategy_runtime" for item in responses):
            raise ValueError("quickTrade.protection.reviewRequired")
        metadata.update(
            native_protection=prior + responses, protected_filled_qty=cumulative_filled,
            native_protection_error="", protection_status="attached",
        )
        error = ""
    except Exception as exc:
        get_logger(__name__).warning("Manual protection submission failed (%s)", type(exc).__name__)
        error = "quickTrade.protection.reviewRequired"
        metadata.update(
            native_protection=prior + list(getattr(exc, "responses", [])),
            native_protection_error=error, protection_status="failed",
        )
    return True, error

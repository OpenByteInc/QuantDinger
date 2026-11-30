"""Broker reconciliation status and sanitized terminal diagnostics."""

import json

from app.utils.redaction import redact_secrets


FINAL_BROKER_STATUSES = frozenset({"filled", "canceled", "cancelled", "rejected", "expired"})


def broker_queue_status(status):
    if status == "filled":
        return "filled"
    if status in {"canceled", "cancelled"}:
        return "cancelled"
    if status in {"rejected", "expired"}:
        return "failed"
    return "sent"


def broker_terminal_notice(*, exchange_id, row, payload, raw, status, filled, order_id):
    if status not in FINAL_BROKER_STATUSES or str(row.get("status") or "") in {"filled", "failed", "cancelled"}:
        return None
    broker_detail = ""
    if exchange_id == "forthright":
        raw = raw or {}
        detail = {
            key: " ".join(redact_secrets(raw[key]).split())[:500]
            for key in ("external_error_code", "message")
            if raw.get(key) is not None and str(raw[key]).strip()
        }
        if detail:
            broker_detail = f", broker_detail={json.dumps(detail, ensure_ascii=False)}"
    return (
        "warning" if broker_queue_status(status) == "failed" else "info",
        f"Broker order status: exchange={exchange_id}, symbol={row.get('symbol') or payload.get('symbol')}, "
        f"status={status}, filled={filled}, pending_id={order_id}, "
        f"cancel_requested={bool(payload.get('strategy_cancel_requested'))}{broker_detail}",
    )

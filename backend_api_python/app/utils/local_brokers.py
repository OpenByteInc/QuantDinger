"""Local desktop broker policy for IBKR / Futu OpenD."""

from __future__ import annotations

import os

from flask import g, has_request_context

from app.utils.auth import _get_user_auth_state
from app.utils.trading_venue_visibility import is_trading_venue_enabled

LOCAL_DESKTOP_BROKERS = frozenset({"ibkr", "futu"})


def _gateway_owner(user_id: int | None) -> int | None:
    """Use authenticated request identity or a trusted worker's persisted owner."""
    if has_request_context():
        request_user_id = getattr(g, "user_id", None) or getattr(g, "agent_user_id", None)
        if user_id is not None and user_id != request_user_id:
            return None
        user_id = request_user_id
    if not isinstance(user_id, int) or isinstance(user_id, bool) or user_id <= 0:
        return None
    return user_id


def futu_local_broker_allowed() -> bool:
    """Futu OpenD remains a self-hosted desktop gateway, gated by env allowlist."""
    value = os.getenv("ALLOW_LOCAL_DESKTOP_BROKERS", "true").strip().lower()
    return value in ("1", "true", "yes", "on")


def is_local_desktop_broker(exchange_id: str) -> bool:
    return str(exchange_id or "").strip().lower() in LOCAL_DESKTOP_BROKERS


def local_desktop_brokers_allowed(user_id: int | None = None) -> bool:
    """A server-side TWS session is an administrator resource, not a tenant credential."""
    if not is_trading_venue_enabled("ibkr"):
        return False
    owner_id = _gateway_owner(user_id)
    if owner_id is None:
        return False
    owner = _get_user_auth_state(owner_id)
    return bool(owner and owner.get("status") == "active" and owner.get("role") == "admin")


def desktop_broker_cloud_reject_message(exchange_id: str = "ibkr") -> str:
    if str(exchange_id or "ibkr").strip().lower() == "futu":
        return (
            "This server has disabled Futu local desktop broker access "
            "(requires FutuOpenD). Deploy QuantDinger on your own machine "
            "or private server and run FutuOpenD."
        )
    return "IBKR_GATEWAY_ACCESS_DENIED"


def require_local_desktop_brokers_allowed(user_id: int | None = None) -> int:
    """Revalidate access, including for cached clients, and return the trusted owner."""
    if not local_desktop_brokers_allowed(user_id):
        raise PermissionError(desktop_broker_cloud_reject_message())
    return _gateway_owner(user_id)

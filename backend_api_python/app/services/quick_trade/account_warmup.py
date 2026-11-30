"""Explicit order configuration and read-only transport warmup for Quick Trade."""

from __future__ import annotations

from typing import Any, Dict

from app.services.live_trading.account_configuration import configure_derivatives_account
from app.services.live_trading.ws_order_transport import warm_websocket_order_client


def configure_quick_trade_derivatives(
    client: Any,
    *,
    user_id: int,
    credential_id: int,
    exchange_id: str,
    symbol: str,
    leverage: float,
    margin_mode: str,
) -> Dict[str, Any]:
    """Apply settings on order submission; cached success is not current state."""
    return configure_derivatives_account(
        client,
        exchange_id=exchange_id,
        symbol=symbol,
        leverage=leverage,
        margin_mode=margin_mode,
    )


def warm_quick_trade_account(
    client: Any,
    *,
    exchange_id: str,
    symbol: str,
    market_type: str,
) -> None:
    """Prepare metadata and transport without changing account settings."""
    prepare_ws_order_entry = getattr(client, "prepare_ws_order_entry", None)
    if callable(prepare_ws_order_entry) and symbol:
        prepare_ws_order_entry(symbol=symbol, market_type=market_type)
    warm_websocket_order_client(
        client,
        exchange_id=exchange_id,
        market_type=market_type,
    )

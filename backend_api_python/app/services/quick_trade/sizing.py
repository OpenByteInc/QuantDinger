"""Quick Trade quote-to-base sizing helpers."""

from __future__ import annotations

import math

from app.utils.logger import get_logger
from app.services.market_data_service import market_data
from app.services.quick_trade.entry_quotes import QuoteRejected, entry_price


logger = get_logger(__name__)


class QuickTradeSizingError(ValueError):
    """The order cannot be sized safely; no submission is permitted."""

    def __init__(self):
        super().__init__("quickTrade.errorHints.sizingUnavailable")


def resolve_order_notional_usdt(amount_usdt: float, leverage: int, market_type: str) -> float:
    """Translate the page input into quote notional using one consistent contract."""
    amount = max(0.0, float(amount_usdt or 0.0))
    if str(market_type or "").strip().lower() == "swap":
        return amount * max(1, int(leverage or 1))
    return amount


def convert_usdt_to_base_qty(client, symbol: str, usdt_amount: float, market_type: str, reference_price: float = 0.0,
                             *, venue: str = "", side: str = "") -> float:
    """
    Convert USDT amount to base asset quantity for all exchanges.

    This is a unified function that works for all exchanges.
    For spot: converts USDT -> base qty (e.g., 100 USDT -> 0.033 ETH)
    For swap: converts USDT -> base qty (e.g., 100 USDT -> 0.033 ETH), which will then be converted to contracts

    Args:
        client: Exchange client instance
        symbol: Trading pair (e.g., "ETH/USDT")
        usdt_amount: USDT amount to convert
        market_type: "spot" or "swap"
        reference_price: A trusted recent price supplied by the caller (optional)

    Returns:
        Base asset quantity
    """
    try:
        usdt_amount = float(usdt_amount)
        reference_price = float(reference_price)
        if not math.isfinite(usdt_amount) or usdt_amount <= 0:
            raise QuickTradeSizingError()
        if not math.isfinite(reference_price) or reference_price < 0:
            raise QuickTradeSizingError()
        if reference_price:
            current_price = reference_price
        elif venue and side and (hasattr(client, "_public_request") or venue == "htx" and hasattr(client, "_swap_public_request")):
            current_price = entry_price(client, symbol, market_type, venue, side)
        else:
            current_price = market_data.execution_price(client, symbol, market_type)

        if math.isfinite(current_price) and current_price > 0:
            base_qty = usdt_amount / current_price
            if not math.isfinite(base_qty) or base_qty <= 0:
                raise QuickTradeSizingError()
            logger.info(f"Converted USDT amount {usdt_amount} to base qty {base_qty:.8f} using price {current_price} for {symbol}")
            return base_qty
        logger.warning("Quick Trade sizing rejected: no valid price for %s on %s", symbol, type(client).__name__)
        raise QuickTradeSizingError()
    except (QuickTradeSizingError, QuoteRejected):
        raise
    except Exception as e:
        logger.warning("Quick Trade sizing rejected for %s: %s", symbol, e)
        raise QuickTradeSizingError() from e

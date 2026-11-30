"""Round HK broker strategy instructions before they reach the order queue."""

from decimal import Decimal, ROUND_DOWN
import math

from app.services.market.hk_board_lots import board_lot_rule


def size_hk_order(*, quantity, symbol, market, broker, execution_mode):
    if (execution_mode != "live" or market != "HKStock"
            or broker not in {"forthright", "tiger"} or quantity == 0):
        return quantity, None
    if not math.isfinite(quantity) or quantity < 0:
        raise ValueError("brokerAccounts.invalidOrder")
    lot = Decimal(str(board_lot_rule(symbol)["lot_size"]))
    if not lot.is_finite() or lot <= 0 or lot != lot.to_integral_value():
        raise ValueError("brokerAccounts.forthright.lotUnavailable")
    normalized = (Decimal(str(quantity)) / lot).to_integral_value(rounding=ROUND_DOWN) * lot
    return float(normalized), int(lot)

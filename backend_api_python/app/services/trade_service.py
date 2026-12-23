"""Execution policy shared by authenticated commands and the fenced order worker."""

import math
from contextlib import contextmanager, nullcontext

from app.utils.manual_exchange_request import manual_exchange_request
from app.utils.request_priority import request_priority


class TradeService:
    @staticmethod
    @contextmanager
    def command(*, manual_crypto=False):
        # Only existing authenticated manual crypto commands bypass the background read budget.
        with request_priority(), (manual_exchange_request() if manual_crypto else nullcontext()):
            yield

    @staticmethod
    def base_quantity(*, client, symbol, market_type, quote_amount, base_amount, limit_price, convert):
        if base_amount is not None:
            return base_amount
        # Only a submitted limit is a user-defined price. Market sizing requires venue evidence.
        return convert(client, symbol, quote_amount, market_type, limit_price or 0.0)

    @staticmethod
    def spot_quote_amount(client, *, symbol, base_qty):
        from app.services.live_trading.base import LiveTradingError
        from app.services.market_data_service import market_data

        try:
            quantity = float(base_qty)
            if math.isfinite(quantity) and quantity > 0:
                price = market_data.execution_price(client, symbol, "spot")
                amount = quantity * price
                if math.isfinite(amount) and amount > 0:
                    return amount
        except Exception as exc:
            raise LiveTradingError("quickTrade.errorHints.sizingUnavailable") from exc
        raise LiveTradingError("quickTrade.errorHints.sizingUnavailable")


trade_service = TradeService()

"""Validate manual protection before submitting an entry to a broker."""

import math


ALIASES = {
    "tp_price": ("tpPrice", "take_profit_price", "takeProfitPrice"),
    "sl_price": ("slPrice", "stop_loss_price", "stopLossPrice"),
    "trailing_stop_pct": ("trailingStopPct",),
    "trailing_activation_pct": ("trailingActivationPct",),
}


def protection_error_code(error, fallback="quickTrade.protection.invalidParameters"):
    """Return public constants, never exception text, at request boundaries."""
    if str(error) == "quickTrade.protection.unsupported":
        return "quickTrade.protection.unsupported"
    if str(error) == "quickTrade.protection.invalidParameters":
        return "quickTrade.protection.invalidParameters"
    return fallback


def protection_values(body):
    values = {}
    for key, aliases in ALIASES.items():
        supplied = [body[name] for name in (key, *aliases) if body.get(name) is not None]
        try:
            numbers = [float(value) for value in supplied]
        except (TypeError, ValueError, OverflowError):
            raise ValueError("quickTrade.protection.invalidParameters") from None
        if any(isinstance(value, bool) for value in supplied) or any(
            not math.isfinite(value) or value < 0 for value in numbers
        ) or len(set(numbers)) > 1:
            raise ValueError("quickTrade.protection.invalidParameters")
        values[key] = numbers[0] if numbers else 0.0
    if values["trailing_stop_pct"] >= 1 or (
        values["trailing_activation_pct"] > 0 and values["trailing_stop_pct"] <= 0
    ):
        raise ValueError("quickTrade.protection.invalidParameters")
    return values


def validate_manual_protection(body, *, exchange_id, market_type):
    values = protection_values(body)
    if not any(values.values()):
        return values
    broker = str(exchange_id).lower()
    trailing = values["trailing_stop_pct"]
    if str(body.get("side") or "").strip().lower() == "sell" and values["trailing_activation_pct"] >= 1:
        raise ValueError("quickTrade.protection.invalidParameters")
    order_type = str(body.get("orderType") or body.get("order_type") or "market").lower()
    if broker in {"alpaca", "ibkr", "tiger", "webull"}:
        supported = str(market_type).lower() in (
            {"usstock"} if broker in {"alpaca", "webull"} else {"usstock", "hkstock"}
        )
        if broker == "tiger":
            supported = supported and order_type == "limit"
        if trailing:
            supported = supported and broker in {"ibkr", "tiger"} and order_type == "limit"
            if values["trailing_activation_pct"] or values["sl_price"]:
                raise ValueError("quickTrade.protection.invalidParameters")
    else:
        supported = market_type == "swap" and broker in {
            "binance", "okx", "bitget", "bybit", "gate", "gateio", "htx", "huobi",
        }
        if trailing:
            supported = supported and broker in {"binance", "okx", "bitget", "gate", "gateio", "htx", "huobi"}
    if not supported:
        raise ValueError("quickTrade.protection.unsupported")
    if trailing and broker == "binance" and not 0.001 <= trailing <= 0.1:
        raise ValueError("quickTrade.protection.invalidParameters")
    if trailing and broker in {"htx", "huobi"} and trailing < 0.001:
        raise ValueError("quickTrade.protection.invalidParameters")
    return values

"""Canonical optional marks and signed PnL for broker and exchange positions."""

from __future__ import annotations

import math

from app.utils.pnl import calc_unrealized_pnl


def _number(*values, positive=False):
    for value in values:
        if isinstance(value, bool):
            continue
        try:
            number = float(value)
        except (TypeError, ValueError, OverflowError):
            continue
        if math.isfinite(number) and (not positive or number > 0):
            return number
    return None


def position_valuation(row):
    nested = row.get("valuation")
    nested = nested if isinstance(nested, dict) else {}
    mark = _number(nested.get("mark"), row.get("markPx"), row.get("markPrice"),
                   row.get("mark_price"), row.get("current_price"), row.get("currentPrice"),
                   row.get("marketPrice"), positive=True)
    pnl = _number(nested.get("upl"), *(row.get(field) for field in (
        "upl", "unrealizedPL", "unrealised_pnl", "unRealizedProfit", "unrealisedPnl",
        "unrealized_pnl", "unrealizedPnl", "unrealizedPnL", "unrealized_pl", "profit_unreal",
    )))
    if mark is None and pnl is None:
        return {}
    fields = {"settlement": str(nested.get("settlement") or row.get("settlement") or row.get("marginCoin")
                                or row.get("settleCoin") or row.get("ccy") or "").upper()}
    if mark is not None:
        fields["mark"] = mark
    if pnl is not None:
        fields["upl"] = pnl
    return fields


def position_pnl(symbol, market_type, side, size, entry, valuation):
    """Only infer linear PnL for known base quantities in quote units."""
    if valuation.get("upl") is not None:
        return valuation["upl"]
    if market_type != "spot":
        quote = symbol.partition("/")[2].partition(":")[0].upper()
        if quote not in {"USDT", "USDC"} or valuation.get("settlement") not in (None, "", quote):
            return None
    mark = valuation.get("mark")
    if not mark or not _number(entry, positive=True) or not _number(size, positive=True):
        return None
    return _number(calc_unrealized_pnl(side, entry, mark, size))

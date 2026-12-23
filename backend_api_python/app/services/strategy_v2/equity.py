"""Cash-equity execution rules and point-in-time price transformations.

Numeric frame columns are part of the reproducible backtest input, including
corporate actions and effective trading rules. Live broker adapters do not use
this model.
"""

from __future__ import annotations

import math
from decimal import Decimal, ROUND_HALF_UP, ROUND_CEILING

import pandas as pd


EQUITY_MARKETS = {"USStock", "HKStock", "CNStock", "AStock"}
MODEL_COLUMNS = (
    "equity_model", "split_ratio", "cash_dividend", "signal_factor",
    "split_factor", "board_lot", "minimum_buy", "t_plus_one",
    "rules_approximate", "stamp_exempt", "dividend_pay_time",
    "suspended", "limit_up", "limit_down",
)


def market_of(symbol):
    return str(symbol).split(":", 1)[0]


def session_date(symbol, timestamp):
    zone = "America/New_York" if market_of(symbol) == "USStock" else "Asia/Shanghai"
    ts = pd.Timestamp(timestamp)
    ts = ts.tz_localize("UTC") if ts.tzinfo is None else ts
    return ts.tz_convert(zone).date()


def prepare_frame(frame, market, symbol, *, board_lot=None, rules_approximate=False):
    """Annotate *raw* OHLC. Never apply this function to qfq/adjusted prices."""
    result = frame.copy()
    if market not in EQUITY_MARKETS:
        return result
    code = str(symbol).split(".", 1)[0]
    if market == "HKStock":
        if board_lot is None or not math.isfinite(float(board_lot)) or float(board_lot) <= 0:
            raise ValueError(f"strategyV2.equityBoardLotMissing:{symbol}")
        step, minimum = float(board_lot), float(board_lot)
    elif market in {"CNStock", "AStock"}:
        # STAR and Beijing permit single-share increments above the minimum.
        star = code.startswith(("688", "689"))
        beijing = str(symbol).upper().endswith((".BJ", ".XBJS"))
        step, minimum = (1.0, 200.0) if star else (1.0, 100.0) if beijing else (100.0, 100.0)
    else:
        step, minimum = 1.0, 1.0
    defaults = {
        "equity_model": 1.0, "board_lot": step, "minimum_buy": minimum,
        "t_plus_one": float(market in {"CNStock", "AStock"}),
        "rules_approximate": float(rules_approximate), "stamp_exempt": 0.0,
        "split_ratio": 1.0, "cash_dividend": 0.0, "dividend_pay_time": 0.0,
    }
    for name, value in defaults.items():
        if name not in result:
            result[name] = value
    for name in defaults:
        result[name] = pd.to_numeric(result[name], errors="raise")
        if not result[name].map(math.isfinite).all():
            raise ValueError(f"strategyV2.equityInputInvalid:{symbol}:{name}")
    if (result["split_ratio"] <= 0).any() or (result["cash_dividend"] < 0).any():
        raise ValueError(f"strategyV2.equityInputInvalid:{symbol}:actions")
    if (result["board_lot"] <= 0).any() or (result["minimum_buy"] <= 0).any():
        raise ValueError(f"strategyV2.equityInputInvalid:{symbol}:quantity")
    if market in {"HKStock", "CNStock", "AStock"} and (result["board_lot"] % 1 != 0).any():
        raise ValueError(f"strategyV2.equityInputInvalid:{symbol}:fractional_shares")
    return signal_factors(result, symbol)


def signal_factors(frame, symbol):
    """Price transformations are independent of broker lot-size rules."""
    result = frame.copy()
    result["equity_model"] = 1.0
    factors, split_factors = [], []
    factor = split_factor = 1.0
    previous = None
    for row in result.itertuples():
        split = float(row.split_ratio)
        dividend = float(row.cash_dividend)
        # Dividend amounts are per pre-action share in this contract.
        if dividend and previous is not None:
            if dividend >= previous:
                raise ValueError(f"strategyV2.equityActionUnsupported:{symbol}")
            factor *= previous / (previous - dividend)
        factor *= split
        split_factor *= split
        if not math.isfinite(factor) or not math.isfinite(split_factor):
            raise ValueError(f"strategyV2.equityInputInvalid:{symbol}:adjustment_factor")
        factors.append(factor)
        split_factors.append(split_factor)
        previous = float(row.close)
    result["signal_factor"] = factors
    result["split_factor"] = split_factors
    return result


def adjusted_history(source, visible, timestamp):
    """Express past observations in the price units known at the event time."""
    if "equity_model" not in source or "signal_factor" not in source or timestamp is None or visible.empty:
        return visible
    anchor = int(source.index.searchsorted(timestamp, side="right")) - 1
    if anchor < 0:
        return visible
    factor = source["signal_factor"].reindex(visible.index) / float(source["signal_factor"].iloc[anchor])
    split = source["split_factor"].reindex(visible.index) / float(source["split_factor"].iloc[anchor])
    for name in ("open", "high", "low", "close"):
        if name in visible:
            visible[name] = visible[name] * factor
    if "volume" in visible:
        visible["volume"] = visible["volume"] / split
    return visible


def fees(symbol, quantity, price, timestamp, commission, *, stamp_exempt=False):
    """Ordinary cash-share fee estimate; broker commission is supplied by user."""
    value = Decimal(str(abs(quantity))) * Decimal(str(price))
    cent = lambda amount: float(Decimal(str(amount)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))
    parts = {"broker": float(value * Decimal(str(commission)))}
    market, day = market_of(symbol), session_date(symbol, timestamp).isoformat()
    if market == "HKStock":
        rate = "0.0013" if "2021-08-01" <= day < "2023-11-17" else "0.001"
        parts["stamp"] = 0.0 if stamp_exempt else float((value * Decimal(rate)).to_integral_value(rounding=ROUND_CEILING))
        parts["sfc"] = cent(value * Decimal("0.000027"))
        parts["afrc"] = cent(value * Decimal("0.0000015")) if day >= "2022-01-01" else 0.0
        parts["exchange"] = cent(value * Decimal("0.0000565" if day >= "2023-01-01" else "0.00005"))
        parts["settlement"] = cent(value * Decimal("0.000042")) if day >= "2025-06-30" else cent(min(100, max(2, value * Decimal("0.00002"))))
    elif market in {"CNStock", "AStock"}:
        parts["stamp"] = cent(value * Decimal("0.0005" if day >= "2023-08-28" else "0.001")) if quantity < 0 and not stamp_exempt else 0.0
        parts["transfer"] = cent(value * Decimal("0.00001" if day >= "2022-04-29" else "0.00002"))
    return parts

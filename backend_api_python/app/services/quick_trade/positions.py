"""Exchange position normalization for Quick Trade responses."""

from __future__ import annotations

import math
from typing import Any

from app.services.live_trading.position_row_parse import (
    extract_signed_position_qty,
    infer_position_side_from_row,
)
from app.utils.logger import get_logger


logger = get_logger(__name__)


def _position_leverage(item: dict) -> float:
    for key in ("leverage", "lever", "lever_rate", "cross_leverage_limit"):
        try:
            value = float(item.get(key))
        except (TypeError, ValueError):
            continue
        # Gate reports string "0" for cross margin; its limit holds the leverage.
        if math.isfinite(value) and value > 0:
            return value
    return 1.0


def normalize_okx_positions_raw(raw: Any, *, client: Any = None) -> Any:
    """Attach explicit sides to signed OKX net-mode position rows."""
    if not isinstance(raw, dict):
        return raw
    data = raw.get("data")
    if not isinstance(data, list):
        return raw
    out_rows = []
    for item in data:
        if not isinstance(item, dict):
            out_rows.append(item)
            continue
        row = dict(item)
        if client is not None:
            from app.services.live_trading.fill_accounting import base_quantity, contract_multiplier

            contracts = float(row.get("pos") or 0)
            if not math.isfinite(contracts):
                raise ValueError("Invalid OKX position quantity")
            if contracts:
                symbol = str(row.get("instId") or "").removesuffix("-SWAP").replace("-", "/")
                row["positionAmt"] = base_quantity(abs(contracts), contract_multiplier(client, "okx", symbol))
        position_side = str(row.get("posSide") or "").strip().lower()
        if position_side in ("long", "short"):
            row.setdefault("positionSide", position_side.upper())
        elif position_side == "net":
            signed = None
            for key in ("pos", "availPos", "posAmt"):
                try:
                    value = float(row.get(key) or 0)
                except (TypeError, ValueError):
                    continue
                if abs(value) > 1e-10:
                    signed = value
                    break
            if signed is not None:
                row["positionSide"] = "SHORT" if signed < 0 else "LONG"
        out_rows.append(row)
    out = dict(raw)
    out["data"] = out_rows
    return out


def parse_positions(raw: Any, *, strict: bool = False) -> list:
    """Best-effort parse positions from normalized or venue-native responses."""
    result = []
    if not raw:
        return result
    try:
        items = []
        if isinstance(raw, list):
            items = raw
        elif isinstance(raw, dict):
            if isinstance(raw.get("raw"), list):
                items = raw["raw"]
            else:
                data = raw.get("data") or raw.get("result") or raw.get("positions") or []
                if isinstance(data, list):
                    items = data
                elif isinstance(data, dict):
                    items = data.get("list", []) if "list" in data else [data]

        for item in items:
            if not isinstance(item, dict):
                if strict:
                    raise ValueError("Invalid position row")
                continue
            if strict:
                # The permissive shared extractor skips invalid numbers; closing
                # must not interpret a malformed quantity as an empty position.
                for key in (
                    "pos", "size", "positionAmt", "position_amt", "posAmt", "currentQty",
                    "volume", "contracts", "total", "current_qty", "availPos", "bal",
                    "balance", "walletBalance", "equity", "cashBal", "qty", "quantity",
                    "position", "availBal", "free", "available",
                ):
                    value = item.get(key)
                    if value in (None, ""):
                        continue
                    if isinstance(value, bool) or not math.isfinite(float(value)):
                        raise ValueError("Invalid position quantity")
            symbol = str(
                item.get("symbol")
                or item.get("instId")
                or item.get("contract")
                or item.get("contract_code")
                or ""
            ).strip()
            display_symbol = symbol
            if symbol and "/" not in symbol:
                for separator in ("_", "-"):
                    if separator in symbol:
                        parts = symbol.split(separator, 1)
                        if len(parts) == 2 and parts[0] and parts[1]:
                            display_symbol = f"{parts[0]}/{parts[1]}"
                        break

            size = extract_signed_position_qty(item)
            if not math.isfinite(size):
                raise ValueError("Invalid position quantity")
            explicit_side = str(
                item.get("positionSide") or item.get("position_side") or ""
            ).strip().upper()
            if explicit_side in ("LONG", "SHORT"):
                try:
                    amount = abs(float(item.get("positionAmt") or item.get("position_amt") or 0.0))
                except (TypeError, ValueError):
                    amount = 0.0
                if amount > 0:
                    size = amount if explicit_side == "LONG" else -amount
            if abs(size) < 1e-10:
                continue

            notional_usdt = 0.0
            for key in (
                "notionalUsd",
                "notional_usd",
                "notional",
                "positionValue",
                "position_value",
                "value",
            ):
                try:
                    candidate = abs(float(item.get(key) or 0.0))
                except (TypeError, ValueError):
                    candidate = 0.0
                if candidate > 0:
                    notional_usdt = candidate
                    break

            available = None
            for key in (
                "available",
                "free",
                "availBal",
                "availableBalance",
                "available_balance",
            ):
                if item.get(key) is None:
                    continue
                try:
                    available = max(0.0, float(item.get(key)))
                except (TypeError, ValueError):
                    continue
                break

            normalized = {
                    "symbol": display_symbol,
                    "side": infer_position_side_from_row(item),
                    "size": abs(size),
                    "entry_price": float(
                        item.get("entryPrice")
                        or item.get("entry_price")
                        or item.get("openPriceAvg")
                        or item.get("openAvgPrice")
                        or item.get("open_avg_price")
                        or item.get("avgEntryPrice")
                        or item.get("avgPrice")
                        or item.get("avgCost")
                        or item.get("avgPx")
                        or item.get("openAvgPx")
                        or item.get("accAvgPx")
                        or item.get("cost_open")
                        or item.get("trade_avg_price")
                        or 0
                    ),
                    "unrealized_pnl": float(
                        item.get("unRealizedProfit")
                        or item.get("unrealizedProfit")
                        or item.get("unrealizedPnl")
                        or item.get("unrealizedPL")
                        or item.get("unrealized_pnl")
                        or item.get("unrealized_profit")
                        or item.get("unrealised_pnl")
                        or item.get("upl")
                        or item.get("unrealisedPnl")
                        or item.get("profit_unreal")
                        or item.get("pnl")
                        or 0
                    ),
                    "leverage": _position_leverage(item),
                    "initial_margin": float(
                        item.get("initialMargin")
                        or item.get("initial_margin")
                        or item.get("positionInitialMargin")
                        or item.get("position_initial_margin")
                        or item.get("positionIM")
                        or item.get("positionIMByMp")
                        or item.get("marginSize")
                        or item.get("position_margin")
                        or item.get("imr")
                        or item.get("isolatedMargin")
                        or item.get("margin")
                        or 0
                    ),
                    "mark_price": float(
                        item.get("markPrice")
                        or item.get("mark_price")
                        or item.get("markPx")
                        or item.get("last_price")
                        or item.get("last")
                        or item.get("indexPrice")
                        or 0
                    ),
                    "notional_usdt": notional_usdt,
                }
            if available is not None:
                normalized["available"] = available
            margin_mode = str(item.get("mgnMode") or item.get("marginMode") or item.get("margin_mode") or "").lower()
            if margin_mode in ("isolated", "cross", "crossed"):
                normalized["margin_mode"] = "cross" if margin_mode == "crossed" else margin_mode
            result.append(normalized)
    except Exception as exc:
        logger.warning("Quick Trade position parse failed: %s", exc)
        if strict:
            raise
    return result


__all__ = [
    "extract_signed_position_qty",
    "infer_position_side_from_row",
    "normalize_okx_positions_raw",
    "parse_positions",
]

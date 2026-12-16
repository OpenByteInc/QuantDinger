"""
Live account snapshot for a saved credential: swap/spot positions + open orders.
Used by broker-accounts UI (not strategy L3 ledger).
"""

from __future__ import annotations

import math
import re
import time
from typing import Any, Dict, List, Tuple

from app.services.exchange_execution import resolve_exchange_config
from app.services.live_trading.factory import create_client
from app.services.live_trading.records import normalize_strategy_symbol
from app.services.live_trading.spot_wallet_snapshot import list_spot_wallet_positions
from app.utils.logger import get_logger

logger = get_logger(__name__)

_REGION_ERROR = "Service unavailable in this region (HTTP 451)."
_AUTH_ERROR = "Exchange authentication failed. Check the saved credentials."
_RATE_ERROR = "Rate limit reached. Try again later."


def _position_valuation(row):
    """Keep optional exchange marks separate from normalized execution fields."""
    fields = {}
    for key, aliases in (
        ("mark", ("markPx", "markPrice", "mark_price")),
        ("upl", ("upl", "unrealizedPL", "unrealised_pnl", "unRealizedProfit", "unrealisedPnl")),
    ):
        for alias in aliases:
            try:
                value = float(row.get(alias))
            except (TypeError, ValueError, OverflowError):
                continue
            if math.isfinite(value) and (key != "mark" or value > 0):
                fields[key] = value
                break
    if not fields:
        return {}
    fields["settlement"] = str(row.get("marginCoin") or row.get("settleCoin") or row.get("ccy") or "").upper()
    return {"valuation": fields}


def _user_facing_exchange_error(exc: Exception, *, context: str) -> str:
    """Map raw exchange exception to a short UI message."""
    low = str(exc or "").lower()
    codes = set(re.findall(r"\b[0-9]{3,5}\b", low))
    if "451" in codes or "restricted location" in low:
        return f"{context}: {_REGION_ERROR}"
    if "50119" in codes or "api key doesn't exist" in low:
        return f"{context}: API key not found. Reconnect the account."
    if "50111" in codes or "invalid ok-access-key" in low:
        return f"{context}: Invalid API key. Check the saved credentials."
    if "50113" in codes or "invalid sign" in low:
        return f"{context}: Invalid signature. Check the secret key and passphrase."
    if codes.intersection({"401", "403"}):
        return f"{context}: {_AUTH_ERROR}"
    if codes.intersection({"418", "429"}) or "rate limit" in low or "too many requests" in low:
        return f"{context}: {_RATE_ERROR}"
    return f"{context}: Unable to retrieve data."


def _error_fingerprint(line: str) -> str:
    """Group account-wide failures across spot and swap requests."""
    for reason in (_REGION_ERROR, _AUTH_ERROR, _RATE_ERROR):
        if line.endswith(reason):
            return reason
    return line.strip()


def _append_snapshot_error(errors: List[str], exc: Exception, *, context: str) -> None:
    line = _user_facing_exchange_error(exc, context=context)
    if line not in errors:
        errors.append(line)
    logger.warning("%s (%s)", line, type(exc).__name__)


def _parse_okx_positions(
    data: List[Dict[str, Any]],
    *,
    market_type: str,
    client: Any = None,
) -> List[Dict[str, Any]]:
    from app.services.grid.fill_units import okx_swap_position_base_size

    okx_client = client if client is not None and hasattr(client, "get_instrument") else None
    out: List[Dict[str, Any]] = []
    for p in data or []:
        if not isinstance(p, dict):
            continue
        inst_id = str(p.get("instId") or "")
        pos_side = str(p.get("posSide") or "").lower()
        try:
            pos = float(p.get("pos") or 0.0)
        except Exception:
            pos = 0.0
        if not inst_id or abs(pos) <= 0:
            continue
        hb_sym = inst_id.replace("-SWAP", "").replace("-", "/")
        if pos_side == "long":
            side = "long"
        elif pos_side == "short":
            side = "short"
        elif pos_side == "net":
            side = "long" if pos > 0 else "short"
        else:
            side = "long" if pos > 0 else "short"
        try:
            entry = float(p.get("avgPx") or 0.0)
        except Exception:
            entry = 0.0
        if str(market_type or "").strip().lower() == "swap" and okx_client is not None:
            qty_base = okx_swap_position_base_size(p, client=okx_client)
        else:
            qty_base = abs(float(pos))
        if qty_base <= 0:
            continue
        out.append(
            {
                "symbol": normalize_strategy_symbol(hb_sym) or hb_sym,
                "side": side,
                "size": qty_base,
                **_position_valuation(p),
                "entry_price": entry,
                "market_type": market_type,
                "inst_id": inst_id,
            }
        )
    return out


def _parse_okx_spot_balances(balance_resp: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Backward-compatible wrapper; prefer ``list_spot_wallet_positions(OkxClient)``."""
    from app.services.live_trading.spot_wallet_snapshot import _from_okx_balance

    return _from_okx_balance(balance_resp)


def _symbol_from_position_item(item: Dict[str, Any]) -> str:
    sym_raw = str(
        item.get("instId")
        or item.get("symbol")
        or item.get("contract")
        or item.get("contract_code")
        or ""
    ).strip()
    if not sym_raw:
        return ""
    hb = sym_raw.replace("-SWAP", "").replace("_", "/").replace("-", "/")
    if hb.endswith("USDT") and "/" not in hb and len(hb) > 4:
        hb = f"{hb[:-4]}/USDT"
    return normalize_strategy_symbol(hb) or hb


def _parse_swap_position_items(items: List[Dict[str, Any]], *, market_type: str = "swap") -> List[Dict[str, Any]]:
    from app.services.live_trading.position_row_parse import (
        extract_signed_position_qty,
        infer_position_side_from_row,
    )

    out: List[Dict[str, Any]] = []
    for item in items or []:
        if not isinstance(item, dict):
            continue
        side = infer_position_side_from_row(item)
        qty = abs(extract_signed_position_qty(item))
        if qty <= 1e-10:
            continue
        sym = _symbol_from_position_item(item)
        if not sym:
            continue
        try:
            entry = float(
                item.get("avgPx")
                or item.get("avgPrice")
                or item.get("entry_price")
                or item.get("entryPrice")
                or item.get("openPriceAvg")
                or item.get("avgEntryPrice")
                or 0.0
            )
        except (TypeError, ValueError):
            entry = 0.0
        inst_id = str(item.get("instId") or item.get("symbol") or item.get("contract") or sym)
        out.append(
            {
                "symbol": sym,
                "side": side,
                "size": qty,
                **_position_valuation(item),
                "entry_price": entry,
                "market_type": market_type,
                "inst_id": inst_id,
            }
        )
    return out


def _fetch_spot_wallet(client: Any, errors: List[str], *, label: str) -> List[Dict[str, Any]]:
    if client is None:
        return []
    try:
        return list_spot_wallet_positions(client)
    except Exception as e:
        _append_snapshot_error(errors, e, context=label)
        return []


def _fetch_swap_positions_snapshot(client: Any, exchange_id: str, errors: List[str]) -> List[Dict[str, Any]]:
    if client is None:
        return []
    ex = str(exchange_id or "").strip().lower()
    label = f"{ex.upper() or 'EXCHANGE'} swap positions"
    try:
        from app.services.live_trading.binance import BinanceFuturesClient
        from app.services.live_trading.bitget import BitgetMixClient
        from app.services.live_trading.bybit import BybitClient
        from app.services.live_trading.gate import GateUsdtFuturesClient
        from app.services.live_trading.htx import HtxClient
        from app.services.live_trading.okx import OkxClient

        if isinstance(client, OkxClient):
            resp = client.get_positions(inst_type="SWAP") or {}
            data = (resp.get("data") or []) if isinstance(resp, dict) else []
            return _parse_okx_positions(data, market_type="swap", client=client)
        if isinstance(client, BinanceFuturesClient):
            rows = client.get_positions() or []
            if isinstance(rows, dict) and "raw" in rows:
                rows = rows["raw"]
            return _parse_binance_futures_positions(rows if isinstance(rows, list) else [])
        if isinstance(client, BybitClient):
            resp = client.get_positions() or {}
            items = ((resp.get("result") or {}).get("list") or []) if isinstance(resp, dict) else []
            return _parse_swap_position_items(items if isinstance(items, list) else [], market_type="swap")
        if isinstance(client, BitgetMixClient):
            resp = client.get_positions(product_type="USDT-FUTURES") or {}
            items = (resp.get("data") or []) if isinstance(resp, dict) else []
            return _parse_swap_position_items(items if isinstance(items, list) else [], market_type="swap")
        if isinstance(client, GateUsdtFuturesClient):
            resp = client.get_positions()
            items = resp if isinstance(resp, list) else []
            parsed: List[Dict[str, Any]] = []
            for item in items:
                if not isinstance(item, dict):
                    continue
                contract = str(item.get("contract") or "").strip()
                try:
                    sz_ct = float(item.get("size") or 0.0)
                except (TypeError, ValueError):
                    sz_ct = 0.0
                if abs(sz_ct) <= 0:
                    continue
                row = dict(item)
                row["size"] = sz_ct
                row["symbol"] = contract
                from app.services.live_trading.fill_accounting import contract_multiplier
                qm = contract_multiplier(client, 'gate', contract.replace('_', '/'))
                for leg in _parse_swap_position_items([row], market_type="swap"):
                    leg["size"] = float(leg.get("size") or 0) * qm
                    parsed.append(leg)
            return parsed
        if isinstance(client, HtxClient):
            resp = client.get_positions() or {}
            data = (resp.get("data") or []) if isinstance(resp, dict) else []
            from app.services.live_trading.fill_accounting import contract_multiplier
            parsed = []
            for row in data if isinstance(data, list) else []:
                symbol = str(row.get('contract_code') or '').replace('-', '/')
                multiplier = contract_multiplier(client, 'htx', symbol)
                for leg in _parse_swap_position_items([row], market_type='swap'):
                    leg['size'] = float(leg.get('size') or 0) * multiplier
                    parsed.append(leg)
            return parsed
        if hasattr(client, "get_positions"):
            resp = client.get_positions() or {}
            if isinstance(resp, list):
                return _parse_swap_position_items(resp, market_type="swap")
            data = resp.get("data") if isinstance(resp, dict) else resp
            if isinstance(data, dict):
                data = data.get("list") or [data]
            if isinstance(data, list):
                return _parse_swap_position_items(data, market_type="swap")
    except Exception as e:
        _append_snapshot_error(errors, e, context=label)
    return []


def _holdings_balance(client, venue, positions):
    from app.services.live_trading.spot_wallet_snapshot import _from_bitget_assets, _from_okx_balance

    if venue in ("okx", "okex"):
        raw = client.get_balance()
        account = raw["data"][0]
        positions["equityUSD"] = account.get("totalEq")
        return _from_okx_balance(raw)
    if venue == "bitget":
        raw = client.get_assets()
        positions["equityUSD"] = raw.get("accountEquity")
        return _from_bitget_assets(raw)
    return list_spot_wallet_positions(client)


def _classic_margin(client, venue):
    if venue in ("gate", "gateio"):
        wallet = client.get_accounts()
        if str(wallet.get("margin_mode")) == "0" and wallet.get("currency") == "USDT":
            return float(wallet["total"]) + float(wallet["unrealised_pnl"])
    if venue == "bitget" and getattr(client, "bitget_account_mode", "") == "classic":
        wallet = client.get_accounts(product_type="USDT-FUTURES")
        balances = [r.get("accountEquity") for r in wallet["data"] if r.get("marginCoin") == "USDT"]
        if len(balances) == 1:
            return balances[0]
    return None


def _margin_amount(value):
    amount = float(value)
    if isinstance(value, bool) or not math.isfinite(amount):
        raise ValueError("invalid_margin_balance")
    return amount


def _binance_margin(account, positions):
    """USD-M account v2 totals include unrealized P&L, but not the spot wallet."""
    mode = account["multiAssetsMargin"]
    if mode is True:
        return {"marginUSD": _margin_amount(account["totalMarginBalance"])}
    if mode is not False:
        raise ValueError("unknown_margin_mode")

    # In single-asset mode the top-level total covers only USDT.
    balances = {}
    for row in account.get("assets", []):
        coin = row["asset"]
        amount = _margin_amount(row["marginBalance"])
        if coin in balances or (amount and coin not in ("USDT", "USDC")):
            raise ValueError("unverified_margin_asset")
        balances[coin] = amount
    if "USDC" not in balances and any(p["symbol"].endswith("/USDC") for p in positions):
        raise ValueError("missing_usdc_margin")
    total = _margin_amount(account.get("totalMarginBalance", balances.get("USDT")))
    if "USDT" in balances and not math.isclose(total, balances["USDT"], rel_tol=0, abs_tol=1e-8):
        raise ValueError("inconsistent_usdt_margin")
    result = {"marginUSDT": total}
    if balances.get("USDC"):
        result["marginUSDC"] = balances["USDC"]
    return result


def _read_swap_holdings(client, venue, scope, positions, errors):
    positions["swap_positions"] = _fetch_swap_positions_snapshot(client, venue, errors)
    if venue in ("binance", "binanceusdm", "binancefutures") and not errors:
        positions.update(_binance_margin(client.get_account(), positions["swap_positions"]))
    elif venue in ("gate", "gateio", "bitget"):
        positions["marginUSDT"] = _classic_margin(client, venue)
    elif scope == "swap" and venue in ("okx", "okex"):
        positions["equityUSD"] = client.get_balance()["data"][0].get("totalEq")


def fetch_crypto_holdings(config, exchange_id, scope, user_id):
    """Read only the configured holdings. Portfolio refreshes do not require open orders."""
    errors = []
    positions = {"spot_positions": [], "swap_positions": []}
    for market in ("swap", "spot"):
        if scope in ("spot", "swap") and market != scope:
            continue
        try:
            client = create_client(config, market_type=market, user_id=user_id)
            if client is None:
                raise ValueError("missing_exchange_client")
            if market == "swap":
                _read_swap_holdings(client, exchange_id, scope, positions, errors)
            else:
                positions["spot_positions"] = _holdings_balance(client, exchange_id, positions)
        except Exception as exc:
            _append_snapshot_error(errors, exc, context=market)
    if errors:
        positions["partial"] = True
        if not (positions["spot_positions"] or positions["swap_positions"]):
            positions["error"] = "HTTP 451" if any("451" in e for e in errors) else "syncFailed"
    return positions


def _fetch_multi_crypto_snapshot(
    exchange_config: Dict[str, Any],
    exchange_id: str,
    errors: List[str],
) -> Tuple[List[Dict], List[Dict], List[Dict]]:
    ex = str(exchange_id or "").strip().lower()
    swap_pos: List[Dict[str, Any]] = []
    spot_pos: List[Dict[str, Any]] = []
    orders: List[Dict[str, Any]] = []

    swap_client = None
    try:
        swap_client = create_client(exchange_config, market_type="swap")
        swap_pos = _fetch_swap_positions_snapshot(swap_client, ex, errors)
    except Exception as e:
        _append_snapshot_error(errors, e, context=f"{ex.upper()} swap connection")

    spot_client = None
    try:
        spot_client = create_client(exchange_config, market_type="spot")
    except Exception:
        spot_client = swap_client
    spot_pos = _fetch_spot_wallet(spot_client, errors, label=f"{ex.upper()} spot positions")
    if not spot_pos and swap_client is not None and spot_client is not swap_client:
        spot_pos = _fetch_spot_wallet(swap_client, errors, label=f"{ex.upper()} spot positions")

    if ex in ("gate", "gateio"):
        orders.extend(_fetch_gate_open_orders(swap_client, spot_client, errors))
    elif ex in ("bybit", "bitget"):
        from app.services.live_trading.open_orders import fetch_exchange_open_orders

        for mt, order_client in (("spot", spot_client), ("swap", swap_client)):
            try:
                if order_client is None:
                    raise ValueError("missing_exchange_client")
                orders.extend(fetch_exchange_open_orders(order_client, exchange_id=ex, market_type=mt))
            except Exception:
                logger.warning("%s %s open orders failed", ex, mt, exc_info=True)
                errors.append(
                    "brokerAccounts.snapshotSpotOrdersFailed"
                    if mt == "spot"
                    else "brokerAccounts.snapshotSwapOrdersFailed"
                )

    return swap_pos, spot_pos, orders


def _gate_symbol(raw: Any) -> str:
    native = str(raw or "").strip().upper()
    if not native:
        return ""
    symbol = native.replace("-", "/").replace("_", "/")
    return normalize_strategy_symbol(symbol) or symbol


def _parse_gate_spot_orders(payload: Any) -> List[Dict[str, Any]]:
    """Flatten Gate's account-wide spot open-order groups."""
    rows: List[Dict[str, Any]] = []
    raw_groups = payload if isinstance(payload, list) else []
    for group in raw_groups:
        if not isinstance(group, dict):
            continue
        grouped_orders = group.get("orders")
        if isinstance(grouped_orders, list):
            native_pair = str(group.get("currency_pair") or "")
            candidates = [
                (order, native_pair)
                for order in grouped_orders
                if isinstance(order, dict)
            ]
        else:
            candidates = [(group, str(group.get("currency_pair") or ""))]
        for order, fallback_pair in candidates:
            native_pair = str(order.get("currency_pair") or fallback_pair).strip()
            symbol = _gate_symbol(native_pair)
            if not symbol:
                continue
            try:
                amount = abs(float(order.get("amount") or 0.0))
                raw_left = order.get("left")
                remaining = abs(
                    float(amount if raw_left is None or raw_left == "" else raw_left)
                )
                price = float(order.get("price") or 0.0)
            except (TypeError, ValueError):
                amount, remaining, price = 0.0, 0.0, 0.0
            rows.append(
                {
                    "symbol": symbol,
                    "side": str(order.get("side") or "").strip().lower(),
                    "market_type": "spot",
                    "order_type": str(order.get("type") or "limit").strip().lower(),
                    "price": price,
                    "amount": amount,
                    "filled": max(0.0, amount - remaining),
                    "exchange_order_id": str(order.get("id") or order.get("id_string") or ""),
                    "status": str(order.get("status") or "open"),
                    "inst_id": native_pair,
                }
            )
    return rows


def _parse_gate_futures_orders(payload: Any, *, client: Any = None) -> List[Dict[str, Any]]:
    """Normalize Gate futures contracts to the account snapshot order schema."""
    rows: List[Dict[str, Any]] = []
    multiplier_cache: Dict[str, float] = {}
    for order in payload if isinstance(payload, list) else []:
        if not isinstance(order, dict):
            continue
        contract = str(order.get("contract") or "").strip()
        symbol = _gate_symbol(contract)
        if not symbol:
            continue
        try:
            raw_size = order.get("amount")
            if raw_size is None or raw_size == "":
                raw_size = order.get("size")
            signed_size = float(raw_size or 0.0)
            raw_left = order.get("left")
            signed_left = float(
                signed_size if raw_left is None or raw_left == "" else raw_left
            )
            price = float(order.get("price") or 0.0)
        except (TypeError, ValueError):
            signed_size, signed_left, price = 0.0, 0.0, 0.0

        multiplier = multiplier_cache.get(contract)
        if multiplier is None:
            from app.services.live_trading.fill_accounting import contract_multiplier
            multiplier = contract_multiplier(client, 'gate', contract.replace('_', '/'))
            multiplier_cache[contract] = multiplier
        amount = abs(signed_size) * multiplier
        remaining = abs(signed_left) * multiplier
        rows.append(
            {
                "symbol": symbol,
                "side": "buy" if signed_size > 0 else "sell" if signed_size < 0 else "",
                "market_type": "swap",
                "order_type": "market" if price <= 0 else "limit",
                "price": price,
                "amount": amount,
                "filled": max(0.0, amount - remaining),
                "exchange_order_id": str(order.get("id_string") or order.get("id") or ""),
                "status": str(order.get("status") or "open"),
                "inst_id": contract,
            }
        )
    return rows


def _fetch_gate_open_orders(
    swap_client: Any,
    spot_client: Any,
    errors: List[str],
) -> List[Dict[str, Any]]:
    from app.services.live_trading.gate import GateSpotClient, GateUsdtFuturesClient
    from app.services.live_trading.open_orders import fetch_exchange_open_orders

    orders: List[Dict[str, Any]] = []
    if isinstance(swap_client, GateUsdtFuturesClient):
        try:
            orders.extend(fetch_exchange_open_orders(swap_client, exchange_id="gate", market_type="swap"))
        except Exception as e:
            _append_snapshot_error(errors, e, context="GATE swap open orders")
    if isinstance(spot_client, GateSpotClient):
        try:
            orders.extend(fetch_exchange_open_orders(spot_client, exchange_id="gate", market_type="spot"))
        except Exception as e:
            _append_snapshot_error(errors, e, context="GATE spot open orders")
    return orders


def _parse_binance_futures_positions(rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    for p in rows or []:
        if not isinstance(p, dict):
            continue
        sym = str(p.get("symbol") or "").strip().upper()
        try:
            amt = float(p.get("positionAmt") or 0.0)
            ep = float(p.get("entryPrice") or 0.0)
        except Exception:
            amt = 0.0
            ep = 0.0
        if not sym or abs(amt) <= 0:
            continue
        hb_sym = sym
        if hb_sym.endswith("USDT") and len(hb_sym) > 4 and "/" not in hb_sym:
            hb_sym = f"{hb_sym[:-4]}/USDT"
        side = "long" if amt > 0 else "short"
        out.append(
            {
                "symbol": normalize_strategy_symbol(hb_sym) or hb_sym,
                "side": side,
                "size": abs(float(amt)),
                **_position_valuation(p),
                "entry_price": ep,
                "market_type": "swap",
                "inst_id": sym,
            }
        )
    return out


def _parse_okx_orders(data: List[Dict[str, Any]], *, market_type: str) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    for o in data or []:
        if not isinstance(o, dict):
            continue
        inst_id = str(o.get("instId") or "")
        if not inst_id:
            continue
        sym = inst_id.replace("-SWAP", "").replace("-", "/")
        try:
            px = float(o.get("px") or 0.0)
            sz = float(o.get("sz") or 0.0)
            filled = float(o.get("accFillSz") or 0.0)
        except Exception:
            px, sz, filled = 0.0, 0.0, 0.0
        side_raw = str(o.get("side") or "").lower()
        side = "buy" if side_raw == "buy" else "sell" if side_raw == "sell" else side_raw
        out.append(
            {
                "symbol": normalize_strategy_symbol(sym) or sym,
                "side": side,
                "market_type": market_type,
                "order_type": str(o.get("ordType") or ""),
                "price": px,
                "amount": sz,
                "filled": filled,
                "exchange_order_id": str(o.get("ordId") or ""),
                "status": str(o.get("state") or "live"),
                "inst_id": inst_id,
            }
        )
    return out


def _parse_binance_orders(rows: List[Dict[str, Any]], *, market_type: str) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    for o in rows or []:
        if not isinstance(o, dict):
            continue
        sym = str(o.get("symbol") or "")
        if not sym:
            continue
        hb = sym
        if hb.endswith("USDT") and "/" not in hb and len(hb) > 4:
            hb = f"{hb[:-4]}/USDT"
        try:
            px = float(o.get("price") or 0.0)
            sz = float(o.get("origQty") or 0.0)
            filled = float(o.get("executedQty") or 0.0)
        except Exception:
            px, sz, filled = 0.0, 0.0, 0.0
        side = str(o.get("side") or "").lower()
        out.append(
            {
                "symbol": normalize_strategy_symbol(hb) or hb,
                "side": side,
                "market_type": market_type,
                "order_type": str(o.get("type") or ""),
                "price": px,
                "amount": sz,
                "filled": filled,
                "exchange_order_id": str(o.get("orderId") or ""),
                "status": str(o.get("status") or "NEW"),
                "inst_id": sym,
            }
        )
    return out


def _fetch_okx_snapshot(
    client, exchange_id: str, errors: List[str]
) -> Tuple[List[Dict], List[Dict], List[Dict]]:
    from app.services.live_trading.okx import OkxClient
    from app.services.live_trading.open_orders import fetch_exchange_open_orders

    if not isinstance(client, OkxClient):
        return [], [], []
    swap_pos: List[Dict[str, Any]] = []
    spot_pos: List[Dict[str, Any]] = []
    orders: List[Dict[str, Any]] = []
    try:
        resp = client.get_positions(inst_type="SWAP")
        data = (resp.get("data") or []) if isinstance(resp, dict) else []
        swap_pos = _parse_okx_positions(data, market_type="swap", client=client)
    except Exception as e:
        _append_snapshot_error(errors, e, context="OKX swap positions")
    try:
        spot_pos = _fetch_spot_wallet(client, errors, label="OKX spot positions")
    except Exception as e:
        _append_snapshot_error(errors, e, context="OKX spot positions")
    for inst_type, mt, label in (
        ("SWAP", "swap", "OKX swap open orders"),
        ("SPOT", "spot", "OKX spot open orders"),
    ):
        try:
            orders.extend(fetch_exchange_open_orders(client, exchange_id="okx", market_type=mt))
        except Exception as e:
            _append_snapshot_error(errors, e, context=label)
    return swap_pos, spot_pos, orders


def _as_list_payload(data: Any) -> List[Dict[str, Any]]:
    if isinstance(data, list):
        return [x for x in data if isinstance(x, dict)]
    if isinstance(data, dict):
        raw = data.get("raw")
        if isinstance(raw, list):
            return [x for x in raw if isinstance(x, dict)]
        inner = data.get("data")
        if isinstance(inner, list):
            return [x for x in inner if isinstance(x, dict)]
    return []


def _fetch_binance_snapshot(
    client, market_type: str, errors: List[str]
) -> Tuple[List[Dict], List[Dict], List[Dict]]:
    from app.services.live_trading.binance import BinanceFuturesClient
    from app.services.live_trading.binance_spot import BinanceSpotClient

    swap_pos: List[Dict[str, Any]] = []
    spot_pos: List[Dict[str, Any]] = []
    orders: List[Dict[str, Any]] = []
    if isinstance(client, BinanceFuturesClient):
        try:
            rows = client.get_positions() or []
            if isinstance(rows, dict) and "raw" in rows:
                rows = rows["raw"]
            swap_pos = _parse_binance_futures_positions(rows if isinstance(rows, list) else [])
        except Exception as e:
            _append_snapshot_error(errors, e, context="Binance swap positions")
        try:
            rows = client._signed_request("GET", "/fapi/v1/openOrders", params={})
            orders = _parse_binance_orders(_as_list_payload(rows), market_type="swap")
        except Exception as e:
            _append_snapshot_error(errors, e, context="Binance swap open orders")
    elif isinstance(client, BinanceSpotClient):
        try:
            spot_pos = _fetch_spot_wallet(client, errors, label="Binance spot positions")
        except Exception as e:
            _append_snapshot_error(errors, e, context="Binance spot positions")
        try:
            rows = client._signed_request("GET", "/api/v3/openOrders", params={})
            orders = _parse_binance_orders(_as_list_payload(rows), market_type="spot")
        except Exception as e:
            _append_snapshot_error(errors, e, context="Binance spot open orders")
    return swap_pos, spot_pos, orders


def _fetch_alpaca_snapshot(exchange_config: Dict[str, Any], errors: List[str]) -> Tuple[List[Dict], List[Dict], List[Dict]]:
    from app.services.alpaca_trading.symbols import parse_symbol

    positions: List[Dict[str, Any]] = []
    orders: List[Dict[str, Any]] = []
    try:
        client = create_client(exchange_config, market_type="spot")
    except Exception:
        logger.warning("Alpaca snapshot connection failed", exc_info=True)
        errors.append("brokerAccounts.snapshotConnectionFailed")
        return [], positions, orders

    def instrument(item):
        asset_class = str(item.get("asset_class") or "").lower()
        hint = "Crypto" if asset_class == "crypto" else "USStock" if asset_class == "us_equity" else None
        symbol, asset_class = parse_symbol(str(item.get("symbol") or ""), market_hint=hint)
        return {"symbol": symbol, "inst_id": str(item.get("symbol") or ""), "market_type": "spot",
                "market": "Crypto" if asset_class == "crypto" else "USStock", "asset_class": asset_class}

    try:
        for item in client.get_positions(raise_on_error=True):
            quantity = float(item.get("qty") or item.get("quantity") or 0)
            if not math.isfinite(quantity):
                raise ValueError("invalid_position_quantity")
            if not quantity:
                continue
            positions.append({
                **instrument(item),
                "side": "short" if quantity < 0 or str(item.get("side")).lower() == "short" else "long",
                "size": abs(quantity),
                "entry_price": float(item.get("avg_entry_price") or item.get("avgCost") or 0),
                "mark_price": float(item.get("current_price") or item.get("currentPrice") or 0),
                "market_value": float(item.get("market_value") or item.get("marketValue") or 0),
                "unrealized_pnl": float(item.get("unrealized_pnl") or item.get("unrealizedPnL") or 0),
            })
    except Exception:
        logger.warning("Alpaca snapshot positions failed", exc_info=True)
        errors.append("brokerAccounts.snapshotPositionsFailed")
    try:
        for item in client.get_orders(status="open", limit=500, raise_on_error=True):
            orders.append({
                **instrument(item),
                "exchange_order_id": str(item.get("id") or item.get("orderId") or ""),
                "side": str(item.get("side") or "").lower(),
                "order_type": str(item.get("order_type") or item.get("orderType") or "").lower(),
                "price": float(item.get("limit_price") or item.get("limitPrice") or 0),
                "amount": abs(float(item.get("qty") or item.get("quantity") or 0)),
                "filled": abs(float(item.get("filled_qty") or item.get("filled") or 0)),
                "notional": float(item.get("notional") or 0),
                "status": str(item.get("status") or ""),
            })
    except Exception:
        logger.warning("Alpaca snapshot orders failed", exc_info=True)
        errors.append("brokerAccounts.snapshotOrdersFailed")
    return [], positions, orders


def _fetch_equity_broker_snapshot(exchange_config, errors, *, user_id=None):
    from app.services.live_trading.broker_snapshot import broker_position_maps
    positions, orders = [], []
    try:
        client = create_client(exchange_config, market_type="spot", user_id=user_id)
        if getattr(client, "is_futures", False):
            raise ValueError("Futures require the dedicated account endpoint")
    except Exception:
        errors.append("brokerAccounts.snapshotConnectionFailed")
        return [], positions, orders
    try:
        raw_positions = client.get_positions(raise_on_error=True)
        sizes, prices, instruments = broker_position_maps(raw_positions)
        marks = {}
        for row in raw_positions:
            symbol = normalize_strategy_symbol(row.get("symbol"))
            quantity = float(row.get("quantity", row.get("qty")))
            side = str(row.get("side") or ("short" if quantity < 0 else "long")).lower()
            try:
                mark = float(row.get("mark_price") or row.get("current_price") or 0)
            except (TypeError, ValueError):
                continue
            if math.isfinite(mark) and mark > 0:
                marks[(symbol, side)] = mark
        for symbol, sides in sizes.items():
            for side, size in sides.items():
                if size > 0:
                    positions.append({"symbol": symbol, "side": side, "size": size,
                                      "entry_price": prices[symbol][side], "inst_id": instruments[symbol][side],
                                      "mark_price": marks.get((symbol, side), 0.0),
                                      "market_type": "spot"})
    except Exception:
        errors.append("brokerAccounts.snapshotPositionsFailed")
    try:
        rows = (client.get_open_orders(raise_on_error=True) if exchange_config.get("exchange_id") == "ibkr"
                else client.get_orders(status="open", limit=500, raise_on_error=True))
        for item in rows:
            orders.append({
                "symbol": normalize_strategy_symbol(item.get("symbol")), "market_type": "spot",
                "exchange_order_id": str(item.get("id") or item.get("orderId") or ""),
                "side": str(item.get("side") or item.get("action") or "").lower(),
                "order_type": str(item.get("order_type") or item.get("orderType") or "").lower(),
                "price": float(item.get("limit_price") or item.get("limitPrice") or 0),
                "amount": abs(float(item.get("qty") or item.get("quantity") or 0)),
                "filled": abs(float(item.get("filled_qty") or item.get("filled") or 0)),
                "status": str(item.get("status") or ""),
            })
    except Exception:
        orders = []
        errors.append("brokerAccounts.snapshotOrdersFailed")
    return [], positions, orders


def fetch_account_snapshot(*, user_id: int, credential_id: int) -> Dict[str, Any]:
    """Live fetch swap/spot legs + open orders for one credential."""
    cred = int(credential_id or 0)
    errors: List[str] = []
    if cred <= 0:
        return {
            "swap_positions": [],
            "spot_positions": [],
            "open_orders": [],
            "fetched_at": int(time.time()),
            "error": "missing_credential_id",
            "warnings": ["Missing credential_id."],
        }
    exchange_config = resolve_exchange_config({"credential_id": cred}, user_id=int(user_id))
    exchange_id = str(exchange_config.get("exchange_id") or "").strip().lower()
    if not exchange_id:
        return {
            "swap_positions": [],
            "spot_positions": [],
            "open_orders": [],
            "fetched_at": int(time.time()),
            "error": "missing_exchange_id",
            "warnings": ["The credential has no exchange_id."],
        }

    swap_all: List[Dict[str, Any]] = []
    spot_all: List[Dict[str, Any]] = []
    orders_all: List[Dict[str, Any]] = []

    if exchange_id == "alpaca":
        sp, st, od = _fetch_alpaca_snapshot(exchange_config, errors)
        swap_all.extend(sp)
        spot_all.extend(st)
        orders_all.extend(od)
    elif exchange_id in {"tiger", "webull", "forthright", "ibkr"}:
        sp, st, od = _fetch_equity_broker_snapshot(exchange_config, errors, user_id=int(user_id))
        swap_all.extend(sp)
        spot_all.extend(st)
        orders_all.extend(od)
    elif exchange_id in ("okx", "okex"):
        try:
            client = create_client(exchange_config, market_type="swap")
            sp, st, od = _fetch_okx_snapshot(client, exchange_id, errors)
            swap_all.extend(sp)
            spot_all.extend(st)
            orders_all.extend(od)
        except Exception as e:
            _append_snapshot_error(errors, e, context="OKX account connection")
    elif exchange_id in ("binance", "binanceusdm", "binancefutures"):
        for market_type in ("swap", "spot"):
            try:
                client = create_client(exchange_config, market_type=market_type)
            except Exception as e:
                _append_snapshot_error(errors, e, context=f"Binance {market_type} connection")
                continue
            sp, st, od = _fetch_binance_snapshot(client, market_type, errors)
            swap_all.extend(sp)
            spot_all.extend(st)
            orders_all.extend(od)
    elif exchange_id in (
        "bitget",
        "bybit",
        "gate",
        "gateio",
        "htx",
    ):
        sp, st, od = _fetch_multi_crypto_snapshot(exchange_config, exchange_id, errors)
        swap_all.extend(sp)
        spot_all.extend(st)
        orders_all.extend(od)
    else:
        try:
            client = create_client(exchange_config, market_type="swap")
            from app.services.live_trading.binance import BinanceFuturesClient

            if isinstance(client, BinanceFuturesClient):
                sp, st, od = _fetch_binance_snapshot(client, "swap", errors)
                swap_all.extend(sp)
                spot_all.extend(st)
                orders_all.extend(od)
            else:
                sp, st, od = _fetch_multi_crypto_snapshot(exchange_config, exchange_id, errors)
                swap_all.extend(sp)
                spot_all.extend(st)
                orders_all.extend(od)
        except Exception as e:
            _append_snapshot_error(errors, e, context=f"{exchange_id} account connection")

    # Order IDs can be instrument-scoped. Price and side alone do not identify an order.
    seen: set = set()
    deduped_orders: List[Dict[str, Any]] = []
    for o in orders_all:
        oid = str(o.get("exchange_order_id") or "").strip()
        market_type = str(o.get("market_type") or "").strip().lower()
        instrument = str(o.get("inst_id") or o.get("symbol") or "").strip()
        if oid and instrument:
            key = (market_type, instrument, oid)
            if key in seen:
                continue
            seen.add(key)
        deduped_orders.append(o)

    has_data = bool(swap_all or spot_all or deduped_orders)
    uniq_errors: List[str] = []
    seen_fp: set = set()
    for e in errors:
        fp = _error_fingerprint(e)
        if fp in seen_fp:
            continue
        seen_fp.add(fp)
        uniq_errors.append(e)

    out: Dict[str, Any] = {
        "swap_positions": swap_all,
        "spot_positions": spot_all,
        "open_orders": deduped_orders,
        "fetched_at": int(time.time()),
        "exchange_id": exchange_id,
        "warnings": uniq_errors,
        "partial": bool(uniq_errors) and has_data,
    }
    if uniq_errors and not has_data:
        out["error"] = uniq_errors[0]
    elif uniq_errors:
        out["error"] = ""
    return out

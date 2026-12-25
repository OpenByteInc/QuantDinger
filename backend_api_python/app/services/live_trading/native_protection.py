"""Exchange-native protective orders for filled derivative entries."""

from __future__ import annotations

import hashlib
import math
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Dict, List, Mapping, Tuple

from app.services.live_trading.base import LiveTradingError
from app.services.live_trading.symbols import (
    to_binance_futures_symbol,
    to_bitget_um_symbol,
    to_bybit_symbol,
    to_gate_currency_pair,
    to_htx_contract_code,
    to_okx_swap_inst_id,
)


def _response_data(response: Mapping[str, Any]) -> Mapping[str, Any]:
    data = response.get("data")
    if isinstance(data, list) and data and isinstance(data[0], Mapping):
        return data[0]
    if isinstance(data, Mapping):
        return data
    result = response.get("result")
    if isinstance(result, Mapping):
        return result
    return response


def _annotate_protection_response(
    response: Mapping[str, Any],
    *,
    role: str,
    identifiers: List[Tuple[str, Any]],
) -> Dict[str, Any]:
    """Attach canonical identifiers without altering the exchange payload."""
    annotated = dict(response)
    canonical = []
    seen = set()
    for identifier_type, value in identifiers:
        normalized = str(value or "").strip()
        key = (str(identifier_type or "").strip(), normalized)
        if not key[0] or not normalized or key in seen:
            continue
        seen.add(key)
        canonical.append({"type": key[0], "value": normalized})
    annotated["_qd_protection"] = {
        "role": str(role or "protection"),
        "identifiers": canonical,
    }
    return annotated


@dataclass(frozen=True)
class NativeProtectionRequest:
    symbol: str
    pos_side: str
    quantity: float
    entry_price: float
    stop_loss_price: float = 0.0
    take_profit_price: float = 0.0
    trailing_stop_pct: float = 0.0
    trailing_activation_pct: float = 0.0
    margin_mode: str = "cross"
    leverage: float = 1.0
    product_type: str = "USDT-FUTURES"
    margin_coin: str = "USDT"
    client_order_id: str = ""


def protection_prices_from_payload(
    payload: Mapping[str, Any],
    *,
    entry_price: float,
    pos_side: str,
) -> Tuple[float, float, float, float]:
    """Project only rules that native full-quantity orders can represent exactly."""
    protection = payload.get("protection")
    spec = protection if isinstance(protection, Mapping) else {}
    entry = max(0.0, float(entry_price or 0.0))
    side = str(pos_side or "").strip().lower()

    def number(*values: Any) -> float:
        for value in values:
            try:
                result = float(value or 0.0)
            except Exception:
                continue
            if math.isfinite(result) and result > 0:
                return result
        return 0.0

    def full_exit(override: str) -> bool:
        for name in (override, "exit_fraction"):
            for raw in (spec.get(name), payload.get(name)):
                if raw is None:
                    continue
                try:
                    fraction = Decimal(str(raw))
                except (ArithmeticError, ValueError):
                    return False
                if not fraction.is_finite() or not 0 <= fraction <= 1:
                    return False
                if fraction > 0 or name == "exit_fraction":
                    return fraction == Decimal("1")
        return True

    stop = number(payload.get("stop_loss_price"), payload.get("stopLossPrice"), spec.get("stop_loss_price"))
    take = number(payload.get("take_profit_price"), payload.get("takeProfitPrice"), spec.get("take_profit_price"))
    stop_pct = number(spec.get("stop_loss_pct"), payload.get("stop_loss_pct"))
    take_pct = number(spec.get("take_profit_pct"), payload.get("take_profit_pct"))
    trailing_pct = number(spec.get("trailing_stop_pct"), payload.get("trailing_stop_pct"))
    activation_pct = number(
        spec.get("trailing_activation_pct"), payload.get("trailing_activation_pct")
    )
    if entry > 0:
        if stop > 0 and (stop >= entry if side == "long" else stop <= entry):
            stop = 0.0
        if take > 0 and (take <= entry if side == "long" else take >= entry):
            take = 0.0
    if entry > 0 and stop <= 0 and stop_pct > 0:
        stop = entry * (1.0 - stop_pct if side == "long" else 1.0 + stop_pct)
    if entry > 0 and take <= 0 and take_pct > 0:
        take = entry * (1.0 + take_pct if side == "long" else 1.0 - take_pct)
    # Partial exits stay runtime-owned; a full-quantity native order would
    # change their meaning and race the runtime's one-shot target.
    if not full_exit("stop_loss_exit_fraction"):
        stop = 0.0
    if not full_exit("take_profit_exit_fraction"):
        take = 0.0
    if (
        not full_exit("trailing_exit_fraction")
        or number(spec.get("trailing_stop_points"), payload.get("trailing_stop_points"))
        or number(spec.get("trailing_activation_points"), payload.get("trailing_activation_points"))
    ):
        trailing_pct = activation_pct = 0.0
    return stop, take, trailing_pct, activation_pct


def place_native_protection_orders(
    client: Any,
    request: NativeProtectionRequest,
) -> List[Dict[str, Any]]:
    """Place reduce-only native protection and return exchange responses."""
    side = str(request.pos_side or "").strip().lower()
    qty = float(request.quantity or 0.0)
    numbers = (qty, request.entry_price, request.stop_loss_price, request.take_profit_price,
               request.trailing_stop_pct, request.trailing_activation_pct)
    if side not in ("long", "short") or qty <= 0 or any(not math.isfinite(v) or v < 0 for v in numbers):
        raise LiveTradingError("invalid_native_protection_request")
    if request.trailing_stop_pct >= 1 or (side == "short" and request.trailing_activation_pct >= 1):
        raise LiveTradingError("invalid_native_protection_request")
    if request.stop_loss_price <= 0 and request.take_profit_price <= 0 and request.trailing_stop_pct <= 0:
        return []

    from app.services.live_trading.binance import BinanceFuturesClient
    from app.services.live_trading.bitget import BitgetMixClient
    from app.services.live_trading.bitget_classic import BitgetClassicMixClient
    from app.services.live_trading.bybit import BybitClient
    from app.services.live_trading.gate import GateUsdtFuturesClient
    from app.services.live_trading.htx import HtxClient
    from app.services.live_trading.okx import OkxClient

    if isinstance(client, BinanceFuturesClient):
        return _place_binance(client, request)
    if isinstance(client, OkxClient):
        return _place_okx(client, request)
    if isinstance(client, (BitgetMixClient, BitgetClassicMixClient)):
        return _place_bitget(client, request)
    if isinstance(client, BybitClient):
        return _place_bybit(client, request)
    if isinstance(client, GateUsdtFuturesClient):
        return _place_gate(client, request)
    if isinstance(client, HtxClient):
        return _place_htx(client, request)
    raise LiveTradingError(f"native_protection_not_supported:{type(client).__name__}")


def _place_binance(client: Any, request: NativeProtectionRequest) -> List[Dict[str, Any]]:
    close_side = "SELL" if request.pos_side == "long" else "BUY"
    broker_id = str(client.broker_id or "").strip()
    id_budget = 36 - (len(f"x-{broker_id}") if broker_id else 0)
    if id_budget < 24:
        raise LiveTradingError("binance_native_protection_client_id_budget_invalid")
    dual = client.get_dual_side_position()
    if dual is None:
        raise LiveTradingError("binance_position_mode_unknown")
    quantity, quantity_precision = client._normalize_quantity(
        symbol=request.symbol,
        quantity=request.quantity,
        for_market=True,
    )
    if quantity <= 0:
        raise LiveTradingError("binance_native_protection_quantity_below_minimum")
    base: Dict[str, Any] = {
        "algoType": "CONDITIONAL",
        "symbol": to_binance_futures_symbol(request.symbol),
        "side": close_side,
        "positionSide": request.pos_side.upper() if dual else "BOTH",
        "quantity": client._dec_str(quantity, strict_precision=quantity_precision),
        "workingType": "MARK_PRICE",
    }
    if not dual:
        base["reduceOnly"] = "true"
    responses: List[Dict[str, Any]] = []
    for kind, price, suffix in (
        ("STOP_MARKET", request.stop_loss_price, "sl"),
        ("TAKE_PROFIT_MARKET", request.take_profit_price, "tp"),
    ):
        if price <= 0:
            continue
        trigger_price = client._normalize_price(symbol=request.symbol, price=price)
        if trigger_price <= 0:
            raise LiveTradingError("binance_native_protection_price_below_minimum")
        body = dict(
            base,
            type=kind,
            triggerPrice=client._dec_str(trigger_price),
        )
        client_algo_id = client._format_client_order_id(
            _protection_client_id(request.client_order_id, suffix, max_length=id_budget)
        )
        if client_algo_id:
            body["clientAlgoId"] = client_algo_id
        raw = client._signed_request("POST", "/fapi/v1/algoOrder", params=body)
        data = _response_data(raw)
        responses.append(_annotate_protection_response(
            raw,
            role="stop_loss" if suffix == "sl" else "take_profit",
            identifiers=[
                ("algo_id", data.get("algoId")),
                ("algo_client_id", data.get("clientAlgoId") or client_algo_id),
            ],
        ))
    if request.trailing_stop_pct > 0:
        callback = request.trailing_stop_pct * 100.0
        if not 0.1 <= callback <= 10.0:
            responses.append({"managed_by": "strategy_runtime", "type": "trailing_stop"})
            return responses
        body = dict(base, type="TRAILING_STOP_MARKET", callbackRate=str(callback))
        activation = _activation_price(request)
        if activation > 0:
            activation_price = client._normalize_price(
                symbol=request.symbol,
                price=activation,
            )
            if activation_price <= 0:
                raise LiveTradingError("binance_native_protection_price_below_minimum")
            body["activatePrice"] = client._dec_str(activation_price)
        client_algo_id = client._format_client_order_id(
            _protection_client_id(request.client_order_id, "trail", max_length=id_budget)
        )
        if client_algo_id:
            body["clientAlgoId"] = client_algo_id
        raw = client._signed_request("POST", "/fapi/v1/algoOrder", params=body)
        data = _response_data(raw)
        responses.append(_annotate_protection_response(
            raw,
            role="trailing_stop",
            identifiers=[
                ("algo_id", data.get("algoId")),
                ("algo_client_id", data.get("clientAlgoId") or client_algo_id),
            ],
        ))
    return responses


def _protection_client_id(entry_id: str, role: str, *, max_length: int = 32) -> str:
    if not entry_id:
        return ""
    # Hash the full entry identity so truncation cannot merge entries or roles.
    prefix = f"qd{role}"
    digest = hashlib.sha256(f"{role}\0{entry_id}".encode("utf-8")).hexdigest()
    return prefix + digest[:max_length - len(prefix)]


def _place_okx(client: Any, request: NativeProtectionRequest) -> List[Dict[str, Any]]:
    inst_id = to_okx_swap_inst_id(request.symbol)
    size, precision = client._normalize_order_size(
        inst_id=inst_id, market_type="swap", size=request.quantity
    )
    if size <= 0:
        raise LiveTradingError("okx_native_protection_quantity_below_minimum")
    pos_side = client._resolve_pos_side(
        requested_pos_side=request.pos_side, market_type="swap"
    )
    base: Dict[str, Any] = {
        "instId": inst_id,
        "tdMode": "isolated" if request.margin_mode == "isolated" else "cross",
        "side": "sell" if request.pos_side == "long" else "buy",
        "posSide": pos_side,
        "ordType": "conditional",
        "sz": client._dec_str(size, strict_precision=precision),
    }
    if pos_side == "net":
        base["reduceOnly"] = "true"
    if client.broker_code:
        base["tag"] = str(client.broker_code)
    responses: List[Dict[str, Any]] = []
    for prefix, price in (("sl", request.stop_loss_price), ("tp", request.take_profit_price)):
        if price <= 0:
            continue
        trigger_price, price_precision = client._normalize_price(
            inst_id=inst_id,
            market_type="swap",
            price=price,
        )
        if trigger_price <= 0:
            raise LiveTradingError("okx_native_protection_price_below_minimum")
        body = dict(base)
        body[f"{prefix}TriggerPx"] = client._dec_str(
            trigger_price,
            strict_precision=price_precision,
        )
        body[f"{prefix}OrdPx"] = "-1"
        body[f"{prefix}TriggerPxType"] = "mark"
        algo_client_id = _protection_client_id(request.client_order_id, prefix)
        if algo_client_id:
            body["algoClOrdId"] = algo_client_id
        raw = client._signed_request("POST", "/api/v5/trade/order-algo", json_body=body)
        data = _response_data(raw)
        responses.append(_annotate_protection_response(
            raw,
            role="stop_loss" if prefix == "sl" else "take_profit",
            identifiers=[
                ("algo_id", data.get("algoId")),
                ("algo_client_id", data.get("algoClOrdId") or algo_client_id),
            ],
        ))
    if request.trailing_stop_pct > 0:
        body = dict(base, ordType="move_order_stop", callbackRatio=str(request.trailing_stop_pct))
        activation = _activation_price(request)
        if activation > 0:
            activation_price, price_precision = client._normalize_price(
                inst_id=inst_id,
                market_type="swap",
                price=activation,
            )
            if activation_price <= 0:
                raise LiveTradingError("okx_native_protection_price_below_minimum")
            body["activePx"] = client._dec_str(
                activation_price,
                strict_precision=price_precision,
            )
        algo_client_id = _protection_client_id(request.client_order_id, "trail")
        if algo_client_id:
            body["algoClOrdId"] = algo_client_id
        raw = client._signed_request("POST", "/api/v5/trade/order-algo", json_body=body)
        data = _response_data(raw)
        responses.append(_annotate_protection_response(
            raw,
            role="trailing_stop",
            identifiers=[
                ("algo_id", data.get("algoId")),
                ("algo_client_id", data.get("algoClOrdId") or algo_client_id),
            ],
        ))
    return responses


def _place_bitget(client: Any, request: NativeProtectionRequest) -> List[Dict[str, Any]]:
    resolver = getattr(client, "_resolve_bitget_client", None)
    if callable(resolver):
        client = resolver()
    from app.services.live_trading.bitget_classic import BitgetClassicMixClient

    if isinstance(client, BitgetClassicMixClient):
        return _place_bitget_classic(client, request)

    size, precision = client._normalize_size(
        symbol=request.symbol,
        product_type=request.product_type,
        base_size=request.quantity,
    )
    if size <= 0:
        raise LiveTradingError("bitget_native_protection_quantity_below_minimum")
    close_side = "sell" if request.pos_side == "long" else "buy"
    base = {
        "category": request.product_type.upper(),
        "symbol": to_bitget_um_symbol(request.symbol),
        "type": "tpsl",
        "side": close_side,
        "posSide": request.pos_side,
        "marginMode": "isolated" if request.margin_mode == "isolated" else "crossed",
        "tpslMode": "partial",
        "reduceOnly": "yes",
        "qty": client._dec_str(size, strict_precision=precision),
    }
    responses: List[Dict[str, Any]] = []
    if request.stop_loss_price > 0 or request.take_profit_price > 0:
        body = dict(base)
        if request.stop_loss_price > 0:
            stop_loss, price_precision = client._normalize_price(
                symbol=request.symbol,
                product_type=request.product_type,
                price=request.stop_loss_price,
            )
            if stop_loss <= 0:
                raise LiveTradingError("bitget_native_protection_price_below_minimum")
            body.update(
                stopLoss=client._dec_str(stop_loss, strict_precision=price_precision),
                slTriggerBy="mark",
                slOrderType="market",
            )
        if request.take_profit_price > 0:
            take_profit, price_precision = client._normalize_price(
                symbol=request.symbol,
                product_type=request.product_type,
                price=request.take_profit_price,
            )
            if take_profit <= 0:
                raise LiveTradingError("bitget_native_protection_price_below_minimum")
            body.update(
                takeProfit=client._dec_str(take_profit, strict_precision=price_precision),
                tpTriggerBy="mark",
                tpOrderType="market",
            )
        if request.client_order_id:
            body["clientOid"] = _protection_client_id(request.client_order_id, "tpsl")
        raw = client._signed_request("POST", "/api/v3/trade/place-strategy-order", json_body=body)
        data = _response_data(raw)
        responses.append(_annotate_protection_response(
            raw,
            role="stop_take_profit",
            identifiers=[
                ("parent_order_id", data.get("orderId") or data.get("strategyOrderId")),
                ("client_order_id", data.get("clientOid") or body.get("clientOid")),
            ],
        ))
    if request.trailing_stop_pct > 0:
        activation_price, price_precision = client._normalize_price(
            symbol=request.symbol,
            product_type=request.product_type,
            price=_activation_price(request) or request.entry_price,
        )
        if activation_price <= 0:
            raise LiveTradingError("bitget_native_protection_price_below_minimum")
        body = {
            "category": request.product_type.upper(),
            "symbol": to_bitget_um_symbol(request.symbol),
            "type": "trailing_stop",
            "side": close_side,
            "posSide": request.pos_side,
            "marginMode": "isolated" if request.margin_mode == "isolated" else "crossed",
            "reduceOnly": "yes",
            "qty": client._dec_str(size, strict_precision=precision),
            "trailingStopParams": {
                "activationPrice": client._dec_str(activation_price, strict_precision=price_precision),
                "activationType": "mark",
                "trailType": "ratio",
                "trailVariance": str(request.trailing_stop_pct * 100.0),
                "preOrderType": "market",
            },
        }
        if request.client_order_id:
            body["clientOid"] = _protection_client_id(request.client_order_id, "trail")
        raw = client._signed_request("POST", "/api/v3/trade/place-strategy-order", json_body=body)
        data = _response_data(raw)
        responses.append(_annotate_protection_response(
            raw,
            role="trailing_stop",
            identifiers=[
                ("parent_order_id", data.get("orderId") or data.get("strategyOrderId")),
                ("client_order_id", data.get("clientOid") or body.get("clientOid")),
            ],
        ))
    return responses


def _place_bitget_classic(client: Any, request: NativeProtectionRequest) -> List[Dict[str, Any]]:
    size, precision = client._normalize_size(
        symbol=request.symbol,
        product_type=request.product_type,
        base_size=request.quantity,
    )
    if size <= 0:
        raise LiveTradingError("bitget_native_protection_quantity_below_minimum")
    mode = client.get_account_pos_mode(
        symbol=request.symbol, product_type=request.product_type, margin_coin=request.margin_coin,
    )
    # Classic TPSL identifies the held position, not the closing order side.
    hold_side = request.pos_side.strip().lower()
    if mode == "one_way_mode":
        hold_side = "buy" if hold_side == "long" else "sell"
    base = {
        "marginCoin": request.margin_coin.upper(),
        "productType": request.product_type.upper(),
        "symbol": to_bitget_um_symbol(request.symbol),
        "triggerType": "mark_price",
        "executePrice": "0",
        "holdSide": hold_side,
        "size": client._dec_str(size, strict_precision=precision),
    }
    responses: List[Dict[str, Any]] = []
    for plan_type, price, suffix in (
        ("loss_plan", request.stop_loss_price, "sl"),
        ("profit_plan", request.take_profit_price, "tp"),
    ):
        if price <= 0:
            continue
        trigger_price, price_precision = client._normalize_price(
            symbol=request.symbol,
            product_type=request.product_type,
            price=price,
        )
        if trigger_price <= 0:
            raise LiveTradingError("bitget_native_protection_price_below_minimum")
        body = dict(
            base,
            planType=plan_type,
            triggerPrice=client._dec_str(trigger_price, strict_precision=price_precision),
        )
        if request.client_order_id:
            body["clientOid"] = _protection_client_id(request.client_order_id, suffix)
        raw = client._signed_request(
            "POST",
            "/api/v2/mix/order/place-tpsl-order",
            json_body=body,
        )
        data = _response_data(raw)
        responses.append(_annotate_protection_response(
            raw,
            role="stop_loss" if suffix == "sl" else "take_profit",
            identifiers=[
                ("parent_order_id", data.get("orderId") or data.get("planOrderId")),
                ("client_order_id", data.get("clientOid") or body.get("clientOid")),
            ],
        ))
    if request.trailing_stop_pct > 0:
        activation_price, price_precision = client._normalize_price(
            symbol=request.symbol,
            product_type=request.product_type,
            price=_activation_price(request) or request.entry_price,
        )
        if activation_price <= 0:
            raise LiveTradingError("bitget_native_protection_price_below_minimum")
        body = dict(
            base,
            planType="moving_plan",
            triggerPrice=client._dec_str(activation_price, strict_precision=price_precision),
            rangeRate=str(request.trailing_stop_pct * 100.0),
        )
        body.pop("executePrice", None)
        if request.client_order_id:
            body["clientOid"] = _protection_client_id(request.client_order_id, "trail")
        raw = client._signed_request(
            "POST",
            "/api/v2/mix/order/place-tpsl-order",
            json_body=body,
        )
        data = _response_data(raw)
        responses.append(_annotate_protection_response(
            raw,
            role="trailing_stop",
            identifiers=[
                ("parent_order_id", data.get("orderId") or data.get("planOrderId")),
                ("client_order_id", data.get("clientOid") or body.get("clientOid")),
            ],
        ))
    return responses


def _place_bybit(client: Any, request: NativeProtectionRequest) -> List[Dict[str, Any]]:
    close_side = "Sell" if request.pos_side == "long" else "Buy"
    size, precision = client._normalize_qty(symbol=request.symbol, qty=request.quantity)
    if size <= 0:
        raise LiveTradingError("bybit_native_protection_quantity_below_minimum")
    base: Dict[str, Any] = {
        "category": "linear",
        "symbol": to_bybit_symbol(request.symbol),
        "side": close_side,
        "orderType": "Market",
        "qty": client._dec_str(size, strict_precision=precision),
        "positionIdx": client._resolve_position_idx(request.pos_side, symbol=request.symbol),
        "triggerBy": "MarkPrice",
        "reduceOnly": True,
        "closeOnTrigger": True,
    }
    responses: List[Dict[str, Any]] = []
    for kind, price, suffix in (
        ("sl", request.stop_loss_price, "sl"),
        ("tp", request.take_profit_price, "tp"),
    ):
        if price <= 0:
            continue
        rises = (kind == "tp" and request.pos_side == "long") or (
            kind == "sl" and request.pos_side == "short"
        )
        trigger_price, price_precision = client._normalize_price(symbol=request.symbol, price=price)
        if trigger_price <= 0:
            raise LiveTradingError("bybit_native_protection_price_below_minimum")
        body = dict(
            base,
            triggerPrice=client._dec_str(trigger_price, strict_precision=price_precision),
            triggerDirection=1 if rises else 2,
        )
        if request.client_order_id:
            body["orderLinkId"] = _protection_client_id(request.client_order_id, suffix)
        raw = client._signed_request("POST", "/v5/order/create", json_body=body)
        data = _response_data(raw)
        responses.append(_annotate_protection_response(
            raw,
            role="stop_loss" if suffix == "sl" else "take_profit",
            identifiers=[
                ("exchange_order_id", data.get("orderId")),
                ("parent_order_id", data.get("orderId")),
                ("client_order_id", data.get("orderLinkId") or body.get("orderLinkId")),
            ],
        ))
    if request.trailing_stop_pct > 0:
        # Bybit accepts a fixed price distance for the whole position, not a
        # percentage of the running extreme for this entry's quantity.
        responses.append({"managed_by": "strategy_runtime", "type": "trailing_stop"})
    return responses


def _place_gate(client: Any, request: NativeProtectionRequest) -> List[Dict[str, Any]]:
    contract = to_gate_currency_pair(request.symbol)
    close_side = "sell" if request.pos_side == "long" else "buy"
    size, extra_headers = client._resolve_order_size(
        contract=contract, side=close_side, base_size=request.quantity
    )
    if str(size or "").strip() in ("", "0", "-0", "+0"):
        raise LiveTradingError("gate_native_protection_quantity_below_minimum")
    initial: Dict[str, Any] = {
        "contract": contract,
        "price": "0",
        "tif": "ioc",
        "reduce_only": True,
    }
    # Gate's price-order schema is stricter than the regular futures-order
    # schema: ``initial.size`` is int64. Fractional-contract orders use the
    # string-typed ``initial.amount`` field instead.
    decimal_size = bool(extra_headers and extra_headers.get("X-Gate-Size-Decimal") == "1")
    if decimal_size:
        initial["amount"] = str(size)
    else:
        try:
            initial["size"] = int(Decimal(str(size)))
        except (ArithmeticError, TypeError, ValueError) as exc:
            raise LiveTradingError(f"Gate native protection resolved an invalid size: {size}") from exc
    responses: List[Dict[str, Any]] = []
    for role, suffix, price in (
        ("stop_loss", "sl", request.stop_loss_price),
        ("take_profit", "tp", request.take_profit_price),
    ):
        if price <= 0:
            continue
        rises = (role == "take_profit" and request.pos_side == "long") or (
            role == "stop_loss" and request.pos_side == "short"
        )
        rule = 1 if rises else 2
        trigger_price, _price_precision = client._normalize_price(
            contract=contract,
            price=price,
        )
        if trigger_price <= 0:
            raise LiveTradingError("gate_native_protection_price_below_minimum")
        order_initial = dict(initial)
        if request.client_order_id:
            order_initial["text"] = "t-" + _protection_client_id(request.client_order_id, suffix, max_length=28)
        body = {
            "initial": order_initial,
            "trigger": {
                "strategy_type": 0,
                "price_type": 1,
                "price": format(trigger_price, "f"),
                "rule": rule,
                "expiration": 2_592_000,
            },
            "order_type": f"plan-close-{request.pos_side}-position",
        }
        raw = client._signed_request(
            "POST",
            "/api/v4/futures/usdt/price_orders",
            json_body=body,
            extra_headers=extra_headers,
        )
        data = _response_data(raw)
        responses.append(_annotate_protection_response(
            raw,
            role=role,
            identifiers=[
                ("parent_order_id", data.get("id") or data.get("order_id")),
                ("client_order_id", order_initial.get("text")),
                ("child_order_id", data.get("suborder_id") or data.get("trade_id")),
                ("child_client_order_id", data.get("suborder_text")),
            ],
        ))
    if request.trailing_stop_pct > 0:
        activation = _activation_price(request)
        if activation:
            activation, _ = client._normalize_price(contract=contract, price=activation)
            if activation <= 0:
                raise LiveTradingError("gate_native_protection_price_below_minimum")
        body = {
            "contract": contract, "amount": str(size), "price_type": 1,
            "activation_price": str(activation), "is_gte": request.pos_side == "long",
            "price_offset": f"{Decimal(str(request.trailing_stop_pct)) * 100:f}%",
            "reduce_only": True,
        }
        if request.client_order_id:
            body["text"] = "t-" + _protection_client_id(request.client_order_id, "trail", max_length=28)
        raw = client._signed_request(
            "POST", "/api/v4/futures/usdt/autoorder/v1/trail/create", json_body=body,
        )
        data = _response_data(raw)
        if str(raw.get("code", 0)) != "0" or not data.get("id"):
            raise LiveTradingError("gate_trailing_protection_not_acknowledged")
        responses.append(_annotate_protection_response(
            raw, role="trailing_stop", identifiers=[
                ("parent_order_id", data["id"]), ("client_order_id", body.get("text")),
            ],
        ))
    return responses


def _place_htx(client: Any, request: NativeProtectionRequest) -> List[Dict[str, Any]]:
    volume = client._base_to_contracts(symbol=request.symbol, qty=request.quantity)
    if volume <= 0:
        raise LiveTradingError("htx_native_protection_quantity_below_minimum")
    body: Dict[str, Any] = {
        "contract_code": to_htx_contract_code(request.symbol),
        "direction": "sell" if request.pos_side == "long" else "buy",
        "volume": volume,
    }
    if request.take_profit_price > 0:
        take_profit, _price_precision = client._normalize_price(
            symbol=request.symbol,
            price=request.take_profit_price,
        )
        if take_profit <= 0:
            raise LiveTradingError("htx_native_protection_price_below_minimum")
        body.update(
            tp_trigger_price=float(take_profit),
            tp_order_price_type="optimal_5",
        )
    if request.stop_loss_price > 0:
        stop_loss, _price_precision = client._normalize_price(
            symbol=request.symbol,
            price=request.stop_loss_price,
        )
        if stop_loss <= 0:
            raise LiveTradingError("htx_native_protection_price_below_minimum")
        body.update(
            sl_trigger_price=float(stop_loss),
            sl_order_price_type="optimal_5",
        )
    responses: List[Dict[str, Any]] = []
    if request.stop_loss_price > 0 or request.take_profit_price > 0:
        path = (
            "/linear-swap-api/v1/swap_tpsl_order"
            if request.margin_mode == "isolated"
            else "/linear-swap-api/v1/swap_cross_tpsl_order"
        )
        raw = client._swap_private_request_raw("POST", path, json_body=body)
        if str(raw.get("status") or "").lower() == "error":
            raise LiveTradingError(f"HTX native protection error: {raw}")
        data = _response_data(raw)
        responses.append(_annotate_protection_response(
            raw,
            role="stop_take_profit",
            identifiers=[
                ("exchange_order_id", data.get("order_id") or data.get("order_id_str")),
                ("parent_order_id", data.get("order_id") or data.get("order_id_str")),
                ("parent_order_id", data.get("tp_order_id") or data.get("tp_order_id_str")),
                ("parent_order_id", data.get("sl_order_id") or data.get("sl_order_id_str")),
                ("child_order_id", data.get("relation_order_id")),
            ],
        ))
    if request.trailing_stop_pct > 0:
        if request.trailing_stop_pct < 0.001:
            responses.append({"managed_by": "strategy_runtime", "type": "trailing_stop"})
            return responses
        activation = _activation_price(request) or request.entry_price
        activation, _ = client._normalize_price(symbol=request.symbol, price=activation)
        if activation <= 0:
            raise LiveTradingError("htx_native_protection_price_below_minimum")
        tracking = {
            "contract_code": body["contract_code"], "direction": body["direction"],
            "volume": volume, "reduce_only": 1,
            "callback_rate": request.trailing_stop_pct, "active_price": float(activation),
            "order_price_type": "optimal_20",
        }
        hedge = client.detect_swap_hedge_mode(symbol=request.symbol)
        if hedge is None:
            raise LiveTradingError("htx_position_mode_unknown")
        tracking["offset"] = "close" if hedge else "both"
        path = "/linear-swap-api/v1/" + (
            "swap_track_order" if request.margin_mode == "isolated" else "swap_cross_track_order"
        )
        raw = client._swap_private_request_raw("POST", path, json_body=tracking)
        data = _response_data(raw)
        order_id = data.get("order_id_str") or data.get("order_id")
        if raw.get("status") != "ok" or not order_id:
            raise LiveTradingError("htx_trailing_protection_not_acknowledged")
        responses.append(_annotate_protection_response(
            raw, role="trailing_stop", identifiers=[("parent_order_id", order_id)],
        ))
    return responses


def _activation_price(request: NativeProtectionRequest) -> float:
    pct = float(request.trailing_activation_pct or 0.0)
    entry = float(request.entry_price or 0.0)
    if pct <= 0 or entry <= 0:
        return 0.0
    return entry * (1.0 + pct if request.pos_side == "long" else 1.0 - pct)

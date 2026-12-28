"""Built-in executor strategy contracts and preview helpers."""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any, Dict, List


EXECUTOR_TYPES = ("grid", "dca", "martingale", "layered_martingale")
MAX_GRID_CELLS = 200
MIN_INITIAL_CAPITAL = 10.0
MAX_INITIAL_CAPITAL = 1_000_000.0

_BLOCKING_PREVIEW_WARNINGS = {
    "invalid_price_bounds",
    "neutral_grid_anchor_outside_bounds",
    "missing_dca_budget",
    "missing_entry_price",
    "missing_base_order_size",
    "invalid_trailing_take_profit",
    "invalid_equity_trailing_take_profit",
}


def executor_engine_compatibility() -> Dict[str, Any]:
    return {
        "strategy": {
            "supported": True,
            "api_version": 2,
            "editable_source": True,
        },
        "backtest": {
            "supported": True,
            "engine": "quantdinger-strategy-api-v2",
        },
        "live": {
            "supported": True,
            "engine": "quantdinger-strategy-api-v2",
            "credential_required": True,
        },
        "markets": ["Crypto"],
        "market_types": ["spot", "swap"],
        "sides": ["long", "short", "neutral"],
    }


def _float(value: Any, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return float(default)


def _int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return int(default)


def _bool(value: Any, default: bool = False) -> bool:
    if value is None:
        return bool(default)
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    return str(value).strip().lower() in {"1", "true", "yes", "on"}


def _ratio(value: Any, default: float = 0.0) -> float:
    out = _float(value, default)
    if abs(out) > 1:
        out = out / 100.0
    return out


def _trailing_take_profit_config(
    cfg: Dict[str, Any],
    *,
    default_activation: float,
) -> Dict[str, Any]:
    activation_raw = (
        cfg.get("trailing_activation_pct")
        if "trailing_activation_pct" in cfg
        else cfg.get("trailingActivationPct")
    )
    callback_raw = (
        cfg.get("trailing_callback_pct")
        if "trailing_callback_pct" in cfg
        else cfg.get("trailingCallbackPct")
    )
    enabled = _bool(
        cfg.get("trailing_take_profit_enabled")
        if "trailing_take_profit_enabled" in cfg
        else cfg.get("trailingTakeProfitEnabled"),
        True,
    )
    activation = max(
        0.0,
        _ratio(
            activation_raw,
            default_activation,
        ),
    )
    callback = max(
        0.0,
        _ratio(
            callback_raw,
            0.002,
        ),
    )
    return {
        "trailing_take_profit_enabled": enabled,
        "trailing_activation_pct": activation,
        "trailing_callback_pct": callback,
    }


def _equity_risk_config(
    cfg: Dict[str, Any],
    *,
    legacy_grid_fields: bool = False,
) -> Dict[str, Any]:
    """Normalize strategy-wide risk limits expressed against starting equity.

    Position protection remains a separate concern for DCA and martingale
    cycles.  These values include realized PnL, unrealized PnL and fees via
    ``portfolio.total_value`` and therefore protect the complete robot budget.
    """
    take_profit_raw = (
        cfg.get("equity_take_profit_pct")
        if "equity_take_profit_pct" in cfg
        else cfg.get("equityTakeProfitPct")
    )
    stop_loss_raw = (
        cfg.get("equity_stop_loss_pct")
        if "equity_stop_loss_pct" in cfg
        else cfg.get("equityStopLossPct")
    )
    if legacy_grid_fields and take_profit_raw is None:
        take_profit_raw = (
            cfg.get("take_profit_pct")
            if "take_profit_pct" in cfg
            else cfg.get("takeProfitPct")
        )
    if legacy_grid_fields and stop_loss_raw is None:
        stop_loss_raw = (
            cfg.get("hard_stop_pct")
            if "hard_stop_pct" in cfg
            else cfg.get("hardStopPct")
        )
    enabled = _bool(
        cfg.get("equity_trailing_enabled")
        if "equity_trailing_enabled" in cfg
        else cfg.get("equityTrailingEnabled"),
        True,
    )
    activation = max(
        0.0,
        _ratio(
            cfg.get("equity_trailing_activation_pct")
            if "equity_trailing_activation_pct" in cfg
            else cfg.get("equityTrailingActivationPct"),
            0.05,
        ),
    )
    callback = max(
        0.0,
        _ratio(
            cfg.get("equity_trailing_callback_pct")
            if "equity_trailing_callback_pct" in cfg
            else cfg.get("equityTrailingCallbackPct"),
            0.03,
        ),
    )
    return {
        "equity_take_profit_pct": max(0.0, _ratio(take_profit_raw, 0.10)),
        "equity_stop_loss_pct": max(0.0, _ratio(stop_loss_raw, 0.06)),
        "equity_trailing_enabled": enabled,
        "equity_trailing_activation_pct": activation,
        "equity_trailing_callback_pct": callback,
    }


def _ratio_list(value: Any, defaults: List[float], *, expected: int = 0) -> List[float]:
    raw_values: List[Any]
    if isinstance(value, (list, tuple)):
        raw_values = list(value)
    elif isinstance(value, str) and value.strip():
        raw_values = [part.strip() for part in value.split(",") if part.strip()]
    else:
        raw_values = []
    out = [_ratio(item, 0.0) for item in raw_values]
    if not out:
        out = list(defaults)
    target = max(0, int(expected or 0))
    if target > 0:
        if not out:
            out = [0.0]
        while len(out) < target:
            out.append(out[-1])
        out = out[:target]
    return [max(0.0, float(item or 0.0)) for item in out]


def _side(value: Any, *, allow_neutral: bool = False) -> str:
    out = str(value or "long").strip().lower()
    if allow_neutral and out == "neutral":
        return "neutral"
    return "short" if out == "short" else "long"


def _market_type(value: Any) -> str:
    out = str(value or "swap").strip().lower()
    if out in ("future", "futures", "perp", "perpetual"):
        return "swap"
    return "spot" if out == "spot" else "swap"


def _timeframe_minutes(value: Any) -> int:
    text = str(value or "1m").strip().lower()
    units = {
        "m": 1,
        "h": 60,
        "d": 1440,
        "w": 10080,
    }
    try:
        amount = int(text[:-1])
    except (TypeError, ValueError):
        return 1
    return max(1, amount * units.get(text[-1:], 1))


def _linspace(start: float, end: float, count: int) -> List[float]:
    if count <= 1:
        return [round((start + end) / 2.0, 8)]
    step = (end - start) / float(count - 1)
    return [round(start + step * i, 8) for i in range(count)]


def _geospace(start: float, end: float, count: int) -> List[float]:
    if count <= 1 or start <= 0 or end <= 0:
        return _linspace(start, end, count)
    ratio = (end / start) ** (1.0 / float(count - 1))
    return [round(start * (ratio ** i), 8) for i in range(count)]


def _grid_points(start: float, end: float, cell_count: int, mode: str) -> List[float]:
    """Return cell_count + 1 price lines for an exact number of grid cells."""
    point_count = max(1, int(cell_count or 0)) + 1
    return (
        _geospace(start, end, point_count)
        if mode == "geometric"
        else _linspace(start, end, point_count)
    )


def _basket_take_profit_price(
    *,
    total_quote: float,
    total_quantity: float,
    side: str,
    take_profit: float,
) -> float:
    if total_quote <= 0 or total_quantity <= 0:
        return 0.0
    average_price = total_quote / total_quantity
    if side == "short":
        return average_price * (1.0 - take_profit)
    return average_price * (1.0 + take_profit)


@dataclass
class ExecutorLevel:
    level: int
    action: str
    side: str
    price: float
    amount_quote: float
    take_profit_price: float = 0.0
    trigger_pct: float = 0.0
    state: str = "not_active"
    layer_index: int = 0
    order_index: int = 0
    scheduled_bar: int = 0
    scheduled_offset_minutes: int = 0
    cumulative_amount_quote: float = 0.0

    def to_dict(self) -> Dict[str, Any]:
        payload = {
            "level": self.level,
            "layer_index": self.layer_index or self.level,
            "order_index": self.order_index or 1,
            "action": self.action,
            "side": self.side,
            "price": round(float(self.price or 0.0), 8),
            "amount_quote": round(float(self.amount_quote or 0.0), 8),
            "take_profit_price": round(float(self.take_profit_price or 0.0), 8),
            "trigger_pct": round(float(self.trigger_pct or 0.0), 8),
            "state": self.state,
        }
        if self.scheduled_bar:
            payload["scheduled_bar"] = int(self.scheduled_bar)
        if self.scheduled_offset_minutes:
            payload["scheduled_offset_minutes"] = int(
                self.scheduled_offset_minutes
            )
        if self.cumulative_amount_quote:
            payload["cumulative_amount_quote"] = round(
                float(self.cumulative_amount_quote), 8
            )
        return payload


@dataclass
class ExecutorPreview:
    executor_type: str
    config: Dict[str, Any]
    levels: List[ExecutorLevel] = field(default_factory=list)
    warnings: List[str] = field(default_factory=list)
    risk_diagnostics: List[Dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        long_levels = [level for level in self.levels if level.side == "long"]
        short_levels = [level for level in self.levels if level.side == "short"]
        return {
            "executor_type": self.executor_type,
            "config": dict(self.config),
            "levels": [level.to_dict() for level in self.levels],
            "warnings": list(self.warnings),
            "risk_diagnostics": [dict(item) for item in self.risk_diagnostics],
            "summary": {
                "level_count": len(self.levels),
                "total_amount_quote": round(sum(level.amount_quote for level in self.levels), 8),
                "long_level_count": len(long_levels),
                "short_level_count": len(short_levels),
                "long_amount_quote": round(sum(level.amount_quote for level in long_levels), 8),
                "short_amount_quote": round(sum(level.amount_quote for level in short_levels), 8),
                "first_price": round(self.levels[0].price, 8) if self.levels else 0.0,
                "last_price": round(self.levels[-1].price, 8) if self.levels else 0.0,
            },
    }


def _martingale_hard_stop_diagnostics(
    levels: List[ExecutorLevel],
    *,
    hard_stop_pct: float,
    side: str,
) -> List[Dict[str, Any]]:
    """Describe levels that sit beyond the basket stop before they can fill."""
    stop = max(0.0, float(hard_stop_pct or 0.0))
    if stop <= 0 or len(levels) < 2:
        return []
    cumulative_quote = 0.0
    cumulative_quantity = 0.0
    diagnostics: List[Dict[str, Any]] = []
    direction = -1.0 if str(side or "").lower() == "short" else 1.0
    for index, level in enumerate(levels[:-1]):
        price = max(0.0, float(level.price or 0.0))
        quote = max(0.0, float(level.amount_quote or 0.0))
        cumulative_quote += quote
        if price > 0:
            cumulative_quantity += quote / price
        if cumulative_quote <= 0 or cumulative_quantity <= 0:
            continue
        average = cumulative_quote / cumulative_quantity
        next_level = levels[index + 1]
        next_price = max(0.0, float(next_level.price or 0.0))
        stop_price = average * (1.0 - stop if direction > 0 else 1.0 + stop)
        conflicts = (
            next_price <= stop_price
            if direction > 0
            else next_price >= stop_price
        )
        if not conflicts:
            continue
        required = abs(next_price / average - 1.0) if average > 0 else 0.0
        diagnostics.append({
            "code": "hard_stop_blocks_level",
            "before_level": int(next_level.level),
            "basket_average": round(average, 8),
            "hard_stop_price": round(stop_price, 8),
            "next_level_price": round(next_price, 8),
            "configured_stop_pct": round(stop, 8),
            "required_stop_pct": round(required, 8),
            # A non-binding display suggestion that leaves 0.5% room for
            # fees, price precision, and slippage around the theoretical line.
            "suggested_stop_pct": round(min(1.0, required + 0.005), 8),
        })
    return diagnostics


def normalize_executor_payload(payload: Dict[str, Any]) -> Dict[str, Any]:
    raw = payload if isinstance(payload, dict) else {}
    executor_type = str(raw.get("executor_type") or raw.get("type") or "grid").strip().lower()
    if executor_type not in EXECUTOR_TYPES:
        raise ValueError(f"unsupported_executor_type:{executor_type}")
    symbol = str(raw.get("symbol") or "BTC/USDT").strip() or "BTC/USDT"
    market_type = _market_type(raw.get("market_type") or raw.get("marketType"))
    side = _side(raw.get("side"), allow_neutral=executor_type == "grid")
    if executor_type == "dca":
        market_type = "spot"
        side = "long"
        raw["timeframe"] = "1H"
    if side == "neutral" and market_type == "spot":
        raise ValueError("NEUTRAL_GRID_REQUIRES_SWAP")
    if market_type == "spot" and executor_type in {"martingale", "layered_martingale"}:
        side = "long"
    leverage = 1 if market_type == "spot" and executor_type != "grid" else max(1, _int(raw.get("leverage"), 1))
    execution_mode = str(raw.get("execution_mode") or raw.get("executionMode") or "signal").strip().lower()
    if execution_mode not in ("signal", "live"):
        execution_mode = "signal"
    return {
        **raw,
        "executor_type": executor_type,
        "symbol": symbol,
        "side": side,
        "market_type": market_type,
        "leverage": leverage,
        "execution_mode": execution_mode,
    }


def preview_executor(payload: Dict[str, Any]) -> Dict[str, Any]:
    cfg = normalize_executor_payload(payload)
    kind = cfg["executor_type"]
    if kind == "grid":
        preview = _preview_grid(cfg)
    elif kind == "dca":
        preview = _preview_dca(cfg)
    elif kind == "martingale":
        preview = _preview_martingale(cfg)
    else:
        preview = _preview_layered_martingale(cfg)
    return preview.to_dict()


def executor_templates() -> Dict[str, Any]:
    return {
        "compatibility": executor_engine_compatibility(),
        "items": [
            {
                "executor_type": "grid",
                "defaults": {
                    "side": "long",
                    "market_type": "swap",
                    "timeframe": "1m",
                    "dynamic_anchor": True,
                    "start_price": 0.98,
                    "end_price": 1.02,
                    "limit_price": 0.97,
                    "grid_count": 8,
                    "total_amount_quote": 8,
                    "initial_position_pct": 0.6,
                    "equity_take_profit_pct": 0.10,
                    "equity_stop_loss_pct": 0.06,
                    "equity_trailing_enabled": True,
                    "equity_trailing_activation_pct": 0.05,
                    "equity_trailing_callback_pct": 0.03,
                    "max_open_orders": 4,
                    "grid_mode": "arithmetic",
                    "min_spread_between_orders": 0.0005,
                },
            },
            {
                "executor_type": "dca",
                "defaults": {
                    "side": "long",
                    "market_type": "spot",
                    "timeframe": "1H",
                    "dynamic_anchor": True,
                    "entry_price": 1,
                    "dca_interval_minutes": 1440,
                    "dca_max_orders": 5,
                    # Leave room for exchange fees and price slippage. Users
                    # may still raise this explicitly, but the default DCA
                    # plan must be executable without exhausting spot cash.
                    "dca_total_budget_pct": 0.95,
                    "dca_price_filter_enabled": False,
                    "dca_max_adverse_price_pct": 0.05,
                    "take_profit_pct": 0.006,
                    "trailing_take_profit_enabled": True,
                    "trailing_activation_pct": 0.006,
                    "trailing_callback_pct": 0.002,
                    "hard_stop_pct": 0.12,
                    "equity_take_profit_pct": 0.10,
                    "equity_stop_loss_pct": 0.06,
                    "equity_trailing_enabled": True,
                    "equity_trailing_activation_pct": 0.05,
                    "equity_trailing_callback_pct": 0.03,
                    "max_entry_drift_pct": 0.03,
                },
            },
            {
                "executor_type": "martingale",
                "defaults": {
                    "side": "long",
                    "market_type": "swap",
                    "timeframe": "1m",
                    "dynamic_anchor": True,
                    "entry_price": 1,
                    "base_order_size": 0.8,
                    "safety_order_size": 1,
                    "price_deviation_pct": 0.012,
                    "step_multiplier": 1.4,
                    "volume_multiplier": 1.6,
                    "max_layers": 5,
                    "take_profit_pct": 0.005,
                    "trailing_take_profit_enabled": True,
                    "trailing_activation_pct": 0.005,
                    "trailing_callback_pct": 0.002,
                    "hard_stop_pct": 0.12,
                    "equity_take_profit_pct": 0.10,
                    "equity_stop_loss_pct": 0.06,
                    "equity_trailing_enabled": True,
                    "equity_trailing_activation_pct": 0.05,
                    "equity_trailing_callback_pct": 0.03,
                    "max_entry_drift_pct": 0.03,
                    "restart_after_stop": False,
                    "final_level_uses_remaining_budget": True,
                },
            },
            {
                "executor_type": "layered_martingale",
                "defaults": {
                    "side": "long",
                    "market_type": "swap",
                    "timeframe": "1m",
                    "dynamic_anchor": True,
                    "entry_price": 1,
                    "layer_count": 5,
                    "orders_per_layer": 3,
                    "first_order_amount": 100,
                    "volume_multiplier": 2.0,
                    "intra_spacing_1_pct": 0.02,
                    "intra_spacing_2_pct": 0.03,
                    "inter_spacing_1_pct": 0.03,
                    "inter_spacing_2_pct": 0.04,
                    "inter_spacing_3_pct": 0.05,
                    "inter_spacing_4_pct": 0.06,
                    "take_profit_pct": 0.006,
                    "trailing_take_profit_enabled": True,
                    "trailing_activation_pct": 0.02,
                    "trailing_callback_pct": 0.006,
                    "hard_stop_pct": 0.0,
                    "equity_take_profit_pct": 0.20,
                    "equity_stop_loss_pct": 0.06,
                    "equity_trailing_enabled": True,
                    "equity_trailing_activation_pct": 0.10,
                    "equity_trailing_callback_pct": 0.03,
                    "max_entry_drift_pct": 0.03,
                    "restart_after_stop": True,
                    "final_level_uses_remaining_budget": True,
                },
            },
        ]
    }


def build_executor_strategy_payload(payload: Dict[str, Any], *, user_id: int) -> Dict[str, Any]:
    from app.services.strategy_v2 import inspect_strategy_v2

    cfg = normalize_executor_payload(payload)
    exchange_config = cfg.get("exchange_config") or cfg.get("exchangeConfig") or {}
    if not isinstance(exchange_config, dict):
        exchange_config = {}
    if cfg["execution_mode"] == "live" and not exchange_config.get("credential_id"):
        raise ValueError("LIVE_EXECUTOR_CREDENTIAL_REQUIRED")
    for field in (
        "equity_take_profit_pct",
        "equity_stop_loss_pct",
        "equity_trailing_activation_pct",
        "equity_trailing_callback_pct",
        "take_profit_pct",
        "hard_stop_pct",
        "trailing_activation_pct",
        "trailing_callback_pct",
    ):
        if field in cfg:
            raw_percentage = _float(cfg.get(field), -1.0)
            if raw_percentage < 0 or raw_percentage > 100:
                raise ValueError("RISK_PERCENTAGE_OUT_OF_RANGE")
    preview = preview_executor(cfg)
    blocking_warning = next(
        (
            str(item)
            for item in preview.get("warnings", [])
            if str(item) in _BLOCKING_PREVIEW_WARNINGS
        ),
        "",
    )
    if blocking_warning:
        raise ValueError(f"INVALID_EXECUTOR_CONFIG:{blocking_warning}")
    kind = cfg["executor_type"]
    strategy_name = str(cfg.get("strategy_name") or cfg.get("name") or f"{kind.upper()} {cfg['symbol']}").strip()
    timeframe = str(cfg.get("timeframe") or "1m").strip() or "1m"
    raw_initial_capital = (
        cfg.get("initial_capital")
        if cfg.get("initial_capital") is not None
        else cfg.get("investment_amount")
    )
    initial_capital = _float(raw_initial_capital, 1000.0)
    if kind == "layered_martingale" and "first_order_amount" in preview["config"]:
        planned = preview["config"]["planned_capital"]
        if raw_initial_capital is not None and _float(raw_initial_capital) < planned:
            raise ValueError("INITIAL_CAPITAL_OUT_OF_RANGE")
        initial_capital = planned
    if not MIN_INITIAL_CAPITAL <= initial_capital <= MAX_INITIAL_CAPITAL:
        raise ValueError("INITIAL_CAPITAL_OUT_OF_RANGE")
    trade_direction = "long" if cfg["market_type"] == "spot" else cfg["side"]
    executor_config = preview["config"]
    ratio_fields = (
        "equity_take_profit_pct",
        "equity_stop_loss_pct",
        "equity_trailing_activation_pct",
        "equity_trailing_callback_pct",
        "take_profit_pct",
        "hard_stop_pct",
        "trailing_activation_pct",
        "trailing_callback_pct",
    )
    if any(
        float(executor_config.get(field) or 0.0) > 1.0
        for field in ratio_fields
    ):
        raise ValueError("RISK_PERCENTAGE_OUT_OF_RANGE")
    executor_config["dynamic_anchor"] = bool(cfg.get("dynamic_anchor"))
    if cfg["market_type"] == "spot":
        executor_config["side"] = "long"
    leverage_enabled = cfg["market_type"] == "swap" and cfg["leverage"] > 1
    trading_config = {
        "api_version": 2,
        "strategy_family": "robot",
        "executor_type": kind,
        "executor_config": executor_config,
        "executor_preview": preview,
        "entry_trigger_mode": (
            "exchange_resting_orders"
            if kind == "grid"
            else "realtime_price"
            if kind in {"martingale", "layered_martingale"}
            else "schedule"
        ),
        "risk_tick_seconds": max(
            0.25,
            min(5.0, _float(cfg.get("risk_tick_seconds"), 1.0)),
        ),
        "price_stale_after_seconds": max(
            3.0,
            min(30.0, _float(cfg.get("price_stale_after_seconds"), 10.0)),
        ),
    }
    # Keep portfolio-wide risk settings at the deployment root as well as in
    # executor_config.  The generated Strategy V2 runtime reads the nested
    # contract, while the dedicated live resting-grid engine consumes the root
    # values on every price tick.
    for field in (
        "equity_take_profit_pct",
        "equity_stop_loss_pct",
        "equity_trailing_enabled",
        "equity_trailing_activation_pct",
        "equity_trailing_callback_pct",
    ):
        trading_config[field] = executor_config.get(field)
    if kind == "grid":
        grid_count = max(2, int(executor_config.get("grid_count") or 2))
        total_amount = max(0.0, float(executor_config.get("total_amount_quote") or 0.0))
        trading_config.update({
            "bot_type": "grid",
            "symbol": cfg["symbol"],
            "market_type": cfg["market_type"],
            "leverage": cfg["leverage"],
            "margin_mode": str(cfg.get("margin_mode") or cfg.get("marginMode") or "cross"),
            "stop_loss_pct": float(executor_config.get("hard_stop_pct") or 0.0),
            "take_profit_pct": float(executor_config.get("take_profit_pct") or 0.0),
            "bot_params": {
                "upperPrice": float(executor_config.get("end_price") or 0.0),
                "lowerPrice": float(executor_config.get("start_price") or 0.0),
                "gridCount": grid_count,
                "gridCountUnit": "cells",
                "amountPerGrid": total_amount / grid_count if grid_count else 0.0,
                "amountPerGridPct": 1.0 / grid_count if grid_count else 0.0,
                "gridMode": str(executor_config.get("grid_mode") or "arithmetic"),
                "gridDirection": trade_direction,
                "initialPositionPct": (
                    0.0
                    if trade_direction == "neutral"
                    else float(executor_config.get("initial_position_pct") or 0.0)
                ),
                "orderMode": "maker",
                "boundaryAction": "pause",
                "maxOpenOrders": int(executor_config.get("max_open_orders") or 4),
                "minSpreadBetweenOrders": float(
                    executor_config.get("min_spread_between_orders") or 0.0
                ),
                "orderFrequency": int(executor_config.get("order_frequency") or 0),
                "dynamicAnchor": bool(executor_config.get("dynamic_anchor")),
            },
        })
    generated_code = _executor_code(
        kind,
        executor_config,
        preview,
        symbol=cfg["symbol"],
        market_type=cfg["market_type"],
        timeframe=timeframe,
    )
    code = (
        f'"""\n{strategy_name}\n'
        f'Strategy API V2 {kind.replace("_", " ")} robot generated from the visual builder.\n'
        f'"""\n\n{generated_code}'
    )
    program = inspect_strategy_v2(code)
    return {
        "user_id": user_id,
        "strategy_name": strategy_name,
        "strategy_type": "StrategyV2",
        "code": code,
        "asset_type": "script",
        "template_key": f"robot_v2_{kind}",
        "description": f"Strategy API V2 {kind.replace('_', ' ')} robot.",
        "market_category": "Crypto",
        "execution_mode": cfg["execution_mode"],
        "status": "stopped",
        "symbol": cfg["symbol"],
        "timeframe": timeframe,
        "market_type": cfg["market_type"],
        "trade_direction": trade_direction,
        "leverage": cfg["leverage"],
        "leverage_enabled": leverage_enabled,
        "initial_capital": initial_capital,
        "trading_config": trading_config,
        "exchange_config": exchange_config,
        "notification_config": cfg.get("notification_config") or cfg.get("notificationConfig") or {},
        "metadata": {
            "api_version": 2,
            "source": "robot_builder",
            "executor_type": kind,
            "executor_config": executor_config,
            # The editable-code flow persists this metadata before the live
            # deployment wizard opens.  Keep the complete runtime contract on
            # the source so grid bot_params and the non-grid trigger mode do
            # not disappear when the strategy is deployed by source id.
            "last_run_config": trading_config,
            "trigger_contract": {
                "entry": (
                    "exchange_resting_orders"
                    if kind == "grid"
                    else "realtime_price"
                    if kind in {"martingale", "layered_martingale"}
                    else "schedule"
                ),
                "signal_confirmation": (
                    "exchange_match"
                    if kind == "grid"
                    else "price_tick"
                    if kind in {"martingale", "layered_martingale"}
                    else "scheduler"
                ),
                "risk": "realtime_price_with_rest_fallback",
                "fills": "private_stream_with_rest_reconciliation",
                "bar_close_policy": "closed_bars_only",
            },
            "equity_risk": {
                "basis": "starting_equity",
                "take_profit_pct": float(
                    executor_config.get("equity_take_profit_pct") or 0.0
                ),
                "stop_loss_pct": float(
                    executor_config.get("equity_stop_loss_pct") or 0.0
                ),
                "trailing_enabled": bool(
                    executor_config.get("equity_trailing_enabled")
                ),
                "trailing_activation_pct": float(
                    executor_config.get("equity_trailing_activation_pct") or 0.0
                ),
                "trailing_callback_pct": float(
                    executor_config.get("equity_trailing_callback_pct") or 0.0
                ),
            },
            "strategy_manifest": program.manifest.metadata(),
        },
        "compatibility": executor_engine_compatibility(),
    }


def _preview_grid(cfg: Dict[str, Any]) -> ExecutorPreview:
    start = _float(cfg.get("start_price") or cfg.get("startPrice"), 0.0)
    end = _float(cfg.get("end_price") or cfg.get("endPrice"), 0.0)
    count = max(2, _int(cfg.get("grid_count") or cfg.get("gridCount"), 2))
    if count > MAX_GRID_CELLS:
        raise ValueError("GRID_COUNT_EXCEEDS_SAFE_LIMIT")
    total = max(0.0, _float(cfg.get("total_amount_quote") or cfg.get("totalAmountQuote"), float(count)))
    side = cfg["side"]
    mode = str(cfg.get("grid_mode") or cfg.get("gridMode") or "arithmetic").strip().lower()
    equity_risk = _equity_risk_config(cfg, legacy_grid_fields=True)
    warnings: List[str] = []
    if start <= 0 or end <= 0 or start == end:
        warnings.append("invalid_price_bounds")
    low, high = sorted([start, end])
    dynamic_anchor = bool(cfg.get("dynamic_anchor"))
    reference = 1.0 if dynamic_anchor and low < 1.0 < high else (low + high) / 2.0
    levels: List[ExecutorLevel] = []

    if side == "neutral":
        # A neutral grid needs the same number of cells and the same quote
        # budget on both legs.  Odd counts cannot satisfy that contract, so
        # normalize legacy/remote payloads to the next even value.
        if count % 2:
            count += 1
            warnings.append("neutral_grid_count_adjusted_even")
        if not low < reference < high:
            warnings.append("neutral_grid_anchor_outside_bounds")
            reference = (low + high) / 2.0
        leg_count = count // 2
        long_points = _grid_points(low, reference, leg_count, mode)
        short_points = _grid_points(reference, high, leg_count, mode)
        long_amount = total * 0.5 / max(1, leg_count)
        short_amount = total * 0.5 / max(1, leg_count)

        # Nearest cells are shown first, matching the order in which a resting
        # engine arms orders around the current price.
        long_cells = list(zip(long_points[:-1], long_points[1:]))
        for entry, exit_price in reversed(long_cells):
            levels.append(
                ExecutorLevel(
                    len(levels) + 1,
                    "open",
                    "long",
                    entry,
                    long_amount,
                    exit_price,
                    abs(entry / reference - 1.0),
                )
            )
        short_cells = list(zip(short_points[:-1], short_points[1:]))
        for exit_price, entry in short_cells:
            levels.append(
                ExecutorLevel(
                    len(levels) + 1,
                    "open",
                    "short",
                    entry,
                    short_amount,
                    exit_price,
                    abs(entry / reference - 1.0),
                )
            )
    else:
        points = _grid_points(low, high, count, mode)
        cells = list(zip(points[:-1], points[1:]))
        if side == "long":
            rows = [
                (lower, upper)
                for lower, upper in cells
                if not dynamic_anchor or lower < reference
            ]
            rows.reverse()
        else:
            rows = [
                (upper, lower)
                for lower, upper in cells
                if not dynamic_anchor or upper > reference
            ]
        amount = total / max(1, len(rows))
        for entry, exit_price in rows:
            levels.append(
                ExecutorLevel(
                    len(levels) + 1,
                    "open",
                    side,
                    entry,
                    amount,
                    exit_price,
                    abs(entry / reference - 1.0) if reference > 0 else 0.0,
                )
            )
    initial_position_raw = (
        cfg.get("initial_position_pct")
        if "initial_position_pct" in cfg
        else cfg.get("initialPositionPct", 0.6)
    )
    initial_position_pct = min(1.0, max(0.0, _ratio(initial_position_raw, 0.6)))
    if side == "neutral":
        initial_position_pct = 0.0
    requested_max_open_orders = max(
        1,
        _int(cfg.get("max_open_orders") or cfg.get("maxOpenOrders"), 4),
    )
    max_open_orders = min(count, requested_max_open_orders)
    if requested_max_open_orders > count:
        warnings.append("max_open_orders_adjusted_to_grid_count")
    if count >= 60 or max_open_orders >= 40:
        warnings.append("high_frequency_grid_backtest_workload")
    if equity_risk["equity_trailing_enabled"] and (
        equity_risk["equity_trailing_activation_pct"] <= 0
        or equity_risk["equity_trailing_callback_pct"] <= 0
        or equity_risk["equity_trailing_callback_pct"]
        >= equity_risk["equity_trailing_activation_pct"]
    ):
        warnings.append("invalid_equity_trailing_take_profit")
    config = {
        "side": side,
        "market_type": cfg["market_type"],
        "start_price": low,
        "end_price": high,
        "limit_price": _float(cfg.get("limit_price") or cfg.get("limitPrice"), low if side == "long" else high),
        # grid_count is the number of tradable cells.  A live engine therefore
        # materializes grid_count + 1 boundary lines.
        "grid_count": count,
        "grid_mode": mode if mode in ("arithmetic", "geometric") else "arithmetic",
        "total_amount_quote": total,
        "initial_position_pct": initial_position_pct,
        "grid_take_profit_mode": "adjacent_level",
        **equity_risk,
        # Compatibility aliases for existing grid deployments.  Grid cell
        # exits remain adjacent-level exits; these aliases are portfolio risk.
        "portfolio_take_profit_pct": equity_risk["equity_take_profit_pct"],
        "take_profit_pct": equity_risk["equity_take_profit_pct"],
        "hard_stop_pct": equity_risk["equity_stop_loss_pct"],
        "max_open_orders": max_open_orders,
        "min_spread_between_orders": max(0.0, _ratio(cfg.get("min_spread_between_orders") or cfg.get("minSpreadBetweenOrders"), 0.0005)),
        "order_frequency": max(0, _int(cfg.get("order_frequency") or cfg.get("orderFrequency"), 0)),
    }
    return ExecutorPreview("grid", config, levels, warnings)


def _preview_dca(cfg: Dict[str, Any]) -> ExecutorPreview:
    entry = _float(cfg.get("entry_price") or cfg.get("entryPrice"), 1.0)
    legacy_interval_bars = max(
        1,
        _int(
            cfg.get("dca_interval_bars")
            or cfg.get("dcaIntervalBars")
            or cfg.get("interval_bars")
            or cfg.get("intervalBars"),
            60,
        ),
    )
    interval_minutes = max(
        1,
        _int(
            cfg.get("dca_interval_minutes")
            or cfg.get("dcaIntervalMinutes"),
            legacy_interval_bars * _timeframe_minutes(cfg.get("timeframe")),
        ),
    )
    max_orders = max(
        1,
        _int(
            cfg.get("dca_max_orders")
            or cfg.get("dcaMaxOrders")
            or cfg.get("max_orders")
            or cfg.get("maxOrders")
            or cfg.get("max_layers")
            or cfg.get("maxLayers"),
            5,
        ),
    )
    total_budget_pct = min(
        1.0,
        max(
            0.0,
            _ratio(
                cfg.get("dca_total_budget_pct")
                if "dca_total_budget_pct" in cfg
                else cfg.get("dcaTotalBudgetPct"),
                1.0,
            ),
        ),
    )
    price_filter_enabled = _bool(
        cfg.get("dca_price_filter_enabled")
        if "dca_price_filter_enabled" in cfg
        else cfg.get("dcaPriceFilterEnabled"),
        False,
    )
    max_adverse_price_pct = max(
        0.0,
        _ratio(
            cfg.get("dca_max_adverse_price_pct")
            if "dca_max_adverse_price_pct" in cfg
            else cfg.get("dcaMaxAdversePricePct"),
            0.05,
        ),
    )
    take_profit = max(
        0.0,
        _ratio(cfg.get("take_profit_pct", cfg.get("takeProfitPct")), 0.006),
    )
    trailing = _trailing_take_profit_config(cfg, default_activation=take_profit)
    equity_risk = _equity_risk_config(cfg)
    hard_stop = max(
        0.0,
        _ratio(cfg.get("hard_stop_pct") or cfg.get("hardStopPct"), 0.0),
    )
    order_pct = total_budget_pct / max_orders
    warnings: List[str] = []
    if total_budget_pct <= 0:
        warnings.append("missing_dca_budget")
    if price_filter_enabled and entry <= 0 and not bool(cfg.get("dynamic_anchor")):
        warnings.append("missing_entry_price")
    if trailing["trailing_take_profit_enabled"] and (
        trailing["trailing_activation_pct"] <= 0
        or trailing["trailing_callback_pct"] <= 0
        or trailing["trailing_callback_pct"] >= trailing["trailing_activation_pct"]
    ):
        warnings.append("invalid_trailing_take_profit")
    if equity_risk["equity_trailing_enabled"] and (
        equity_risk["equity_trailing_activation_pct"] <= 0
        or equity_risk["equity_trailing_callback_pct"] <= 0
        or equity_risk["equity_trailing_callback_pct"]
        >= equity_risk["equity_trailing_activation_pct"]
    ):
        warnings.append("invalid_equity_trailing_take_profit")

    levels = []
    cumulative = 0.0
    for order_index in range(1, max_orders + 1):
        cumulative += order_pct
        levels.append(
            ExecutorLevel(
                order_index,
                "open" if order_index == 1 else "add",
                cfg["side"],
                entry,
                order_pct,
                0.0,
                0.0,
                layer_index=order_index,
                order_index=order_index,
                scheduled_offset_minutes=(order_index - 1) * interval_minutes,
                cumulative_amount_quote=cumulative,
            )
        )
    config = {
        "side": cfg["side"],
        "market_type": cfg["market_type"],
        "entry_price": entry,
        "dca_interval_minutes": interval_minutes,
        "dca_max_orders": max_orders,
        "dca_total_budget_pct": total_budget_pct,
        "dca_order_pct": order_pct,
        "dca_price_filter_enabled": price_filter_enabled,
        "dca_max_adverse_price_pct": max_adverse_price_pct,
        "take_profit_pct": take_profit,
        **trailing,
        "hard_stop_pct": hard_stop,
        **equity_risk,
    }
    return ExecutorPreview("dca", config, levels, warnings)


def _preview_martingale(cfg: Dict[str, Any]) -> ExecutorPreview:
    return _preview_layered_dca(cfg, "martingale")


def _preview_layered_martingale(cfg: Dict[str, Any]) -> ExecutorPreview:
    entry = _float(cfg.get("entry_price") or cfg.get("entryPrice"), 0.0)
    layer_count = max(1, _int(cfg.get("layer_count") or cfg.get("layerCount"), 5))
    orders_per_layer = max(1, _int(cfg.get("orders_per_layer") or cfg.get("ordersPerLayer"), 3))
    # Existing saved configurations still use relative weights.
    fixed = "first_order_amount" in cfg or "firstOrderAmount" in cfg
    raw_base = (cfg.get("first_order_amount", cfg.get("firstOrderAmount")) if fixed
                else cfg.get("base_order_size") or cfg.get("baseOrderSize"))
    base = max(0.0, _float(raw_base))
    if fixed and (not math.isfinite(base) or base < 0.01):
        base = 0.0
    volume_mult = max(1.0, _float(cfg.get("volume_multiplier") or cfg.get("volumeMultiplier"), 1.8))
    take_profit = max(0.0, _ratio(cfg.get("take_profit_pct", cfg.get("takeProfitPct")), 0.006))
    trailing = _trailing_take_profit_config(cfg, default_activation=take_profit)
    equity_risk = _equity_risk_config(cfg)
    hard_stop = max(0.0, _ratio(cfg.get("hard_stop_pct") or cfg.get("hardStopPct"), 0.0))
    max_entry_drift = max(0.0, _ratio(cfg.get("max_entry_drift_pct") or cfg.get("maxEntryDriftPct"), 0.03))
    side = cfg["side"]
    intra_defaults = [
        _ratio(cfg.get("intra_spacing_1_pct") or cfg.get("intraSpacing1Pct"), 0.005),
        _ratio(cfg.get("intra_spacing_2_pct") or cfg.get("intraSpacing2Pct"), 0.008),
    ]
    inter_defaults = [
        _ratio(cfg.get("inter_spacing_1_pct") or cfg.get("interSpacing1Pct"), 0.012),
        _ratio(cfg.get("inter_spacing_2_pct") or cfg.get("interSpacing2Pct"), 0.015),
        _ratio(cfg.get("inter_spacing_3_pct") or cfg.get("interSpacing3Pct"), 0.018),
        _ratio(cfg.get("inter_spacing_4_pct") or cfg.get("interSpacing4Pct"), 0.022),
    ]
    intra_spacings = _ratio_list(
        cfg.get("intra_spacings") or cfg.get("intraSpacings"),
        intra_defaults,
        expected=max(0, orders_per_layer - 1),
    )
    inter_spacings = _ratio_list(
        cfg.get("inter_spacings") or cfg.get("interSpacings"),
        inter_defaults,
        expected=max(0, layer_count - 1),
    )
    warnings: List[str] = []
    if entry <= 0:
        warnings.append("missing_entry_price")
    if base <= 0:
        warnings.append("missing_base_order_size")
    if trailing["trailing_take_profit_enabled"] and (
        trailing["trailing_activation_pct"] <= 0
        or trailing["trailing_callback_pct"] <= 0
        or trailing["trailing_callback_pct"] >= trailing["trailing_activation_pct"]
    ):
        warnings.append("invalid_trailing_take_profit")
    if equity_risk["equity_trailing_enabled"] and (
        equity_risk["equity_trailing_activation_pct"] <= 0
        or equity_risk["equity_trailing_callback_pct"] <= 0
        or equity_risk["equity_trailing_callback_pct"]
        >= equity_risk["equity_trailing_activation_pct"]
    ):
        warnings.append("invalid_equity_trailing_take_profit")
    levels: List[ExecutorLevel] = []
    price = entry
    seq = 1
    cumulative_quote = 0.0
    cumulative_quantity = 0.0
    for layer_idx in range(1, layer_count + 1):
        for order_idx in range(1, orders_per_layer + 1):
            if seq == 1:
                price = entry
                trigger = 0.0
            elif order_idx == 1:
                spacing = inter_spacings[layer_idx - 2] if layer_idx >= 2 and inter_spacings else 0.0
                price = price * (1.0 - spacing) if side == "long" else price * (1.0 + spacing)
                trigger = spacing
            else:
                spacing = intra_spacings[order_idx - 2] if intra_spacings else 0.0
                price = price * (1.0 - spacing) if side == "long" else price * (1.0 + spacing)
                trigger = spacing
            amount = base * (volume_mult ** (order_idx - 1))
            cumulative_quote += amount
            if price > 0:
                cumulative_quantity += amount / price
            exit_reference = (
                trailing["trailing_activation_pct"]
                if trailing["trailing_take_profit_enabled"]
                else take_profit
            )
            tp = _basket_take_profit_price(
                total_quote=cumulative_quote,
                total_quantity=cumulative_quantity,
                side=side,
                take_profit=exit_reference,
            )
            levels.append(
                ExecutorLevel(
                    seq,
                    "open" if seq == 1 else "add",
                    side,
                    price,
                    amount,
                    tp,
                    trigger,
                    layer_index=layer_idx,
                    order_index=order_idx,
                )
            )
            seq += 1
    config = {
        "side": side,
        "market_type": cfg["market_type"],
        "entry_price": entry,
        "layer_count": layer_count,
        "orders_per_layer": orders_per_layer,
        **({"first_order_amount": base, "planned_capital": round(cumulative_quote, 8)}
           if fixed else {"base_order_size": base}),
        "volume_multiplier": volume_mult,
        "intra_spacings": intra_spacings,
        "inter_spacings": inter_spacings,
        "take_profit_pct": take_profit,
        **trailing,
        "hard_stop_pct": hard_stop,
        **equity_risk,
        "max_entry_drift_pct": max_entry_drift,
        "restart_after_stop": _bool(
            cfg.get("restart_after_stop")
            if "restart_after_stop" in cfg
            else cfg.get("restartAfterStop"),
            False,
        ),
        "final_level_uses_remaining_budget": True,
        "cycle_capital_fraction": 1.0,
    }
    diagnostics = _martingale_hard_stop_diagnostics(
        levels,
        hard_stop_pct=hard_stop,
        side=side,
    )
    if diagnostics:
        warnings.append("hard_stop_blocks_level")
    return ExecutorPreview(
        "layered_martingale",
        config,
        levels,
        warnings,
        diagnostics,
    )


def _preview_layered_dca(cfg: Dict[str, Any], kind: str) -> ExecutorPreview:
    entry = _float(cfg.get("entry_price") or cfg.get("entryPrice"), 0.0)
    base = max(0.0, _float(cfg.get("base_order_size") or cfg.get("baseOrderSize"), 0.0))
    safety = max(0.0, _float(cfg.get("safety_order_size") or cfg.get("safetyOrderSize"), base))
    max_layers = max(1, _int(cfg.get("max_layers") or cfg.get("maxLayers"), 1))
    deviation = max(0.0, _ratio(cfg.get("price_deviation_pct") or cfg.get("priceDeviationPct"), 0.01))
    step_mult = max(1.0, _float(cfg.get("step_multiplier") or cfg.get("stepMultiplier"), 1.0))
    volume_mult = max(1.0, _float(cfg.get("volume_multiplier") or cfg.get("volumeMultiplier"), 1.0))
    take_profit = max(0.0, _ratio(cfg.get("take_profit_pct", cfg.get("takeProfitPct")), 0.005))
    trailing = _trailing_take_profit_config(cfg, default_activation=take_profit)
    equity_risk = _equity_risk_config(cfg)
    max_entry_drift = max(0.0, _ratio(cfg.get("max_entry_drift_pct") or cfg.get("maxEntryDriftPct"), 0.03))
    side = cfg["side"]
    warnings: List[str] = []
    if entry <= 0:
        warnings.append("missing_entry_price")
    if base <= 0:
        warnings.append("missing_base_order_size")
    if trailing["trailing_take_profit_enabled"] and (
        trailing["trailing_activation_pct"] <= 0
        or trailing["trailing_callback_pct"] <= 0
        or trailing["trailing_callback_pct"] >= trailing["trailing_activation_pct"]
    ):
        warnings.append("invalid_trailing_take_profit")
    if equity_risk["equity_trailing_enabled"] and (
        equity_risk["equity_trailing_activation_pct"] <= 0
        or equity_risk["equity_trailing_callback_pct"] <= 0
        or equity_risk["equity_trailing_callback_pct"]
        >= equity_risk["equity_trailing_activation_pct"]
    ):
        warnings.append("invalid_equity_trailing_take_profit")
    levels = []
    cumulative_deviation = 0.0
    cumulative_quote = 0.0
    cumulative_quantity = 0.0
    for layer in range(1, max_layers + 1):
        if layer == 1:
            amount = base
            price = entry
            trigger = 0.0
        else:
            trigger = deviation * (step_mult ** (layer - 2))
            cumulative_deviation += trigger
            price = entry * (1.0 - cumulative_deviation) if side == "long" else entry * (1.0 + cumulative_deviation)
            amount = safety * (volume_mult ** (layer - 2))
        cumulative_quote += amount
        if price > 0:
            cumulative_quantity += amount / price
        exit_reference = (
            trailing["trailing_activation_pct"]
            if trailing["trailing_take_profit_enabled"]
            else take_profit
        )
        tp = _basket_take_profit_price(
            total_quote=cumulative_quote,
            total_quantity=cumulative_quantity,
            side=side,
            take_profit=exit_reference,
        )
        levels.append(ExecutorLevel(layer, "open" if layer == 1 else "add", side, price, amount, tp, trigger))
    config = {
        "side": side,
        "market_type": cfg["market_type"],
        "entry_price": entry,
        "base_order_size": base,
        "safety_order_size": safety,
        "max_layers": max_layers,
        "price_deviation_pct": deviation,
        "step_multiplier": step_mult,
        "volume_multiplier": volume_mult,
        "take_profit_pct": take_profit,
        **trailing,
        "hard_stop_pct": max(0.0, _ratio(cfg.get("hard_stop_pct") or cfg.get("hardStopPct"), 0.0)),
        **equity_risk,
        "max_entry_drift_pct": max_entry_drift,
        "restart_after_stop": _bool(
            cfg.get("restart_after_stop")
            if "restart_after_stop" in cfg
            else cfg.get("restartAfterStop"),
            False,
        ),
        "final_level_uses_remaining_budget": True,
        "cycle_capital_fraction": 1.0,
    }
    diagnostics = _martingale_hard_stop_diagnostics(
        levels,
        hard_stop_pct=float(config["hard_stop_pct"]),
        side=side,
    )
    if diagnostics:
        warnings.append("hard_stop_blocks_level")
    return ExecutorPreview(kind, config, levels, warnings, diagnostics)


def _executor_code(
    kind: str,
    config: Dict[str, Any],
    preview: Dict[str, Any],
    *,
    symbol: str,
    market_type: str,
    timeframe: str,
) -> str:
    from .robot_v2 import build_robot_v2_source

    return build_robot_v2_source(
        kind,
        config,
        preview,
        symbol=symbol,
        market_type=market_type,
        timeframe=timeframe,
    )

"""Unified event-driven simulation runtime for Strategy API V2."""

from __future__ import annotations

import inspect
import hashlib
import math
import calendar
from dataclasses import dataclass, field, replace
from functools import lru_cache
from typing import Any, Iterable, Mapping
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import pandas as pd

from app.services.factors import (
    FactorError,
    TalibFactorError,
    compute_catalog_factor,
    compute_factor,
    compute_talib_indicator,
    get_factor,
    is_talib_available,
)
from app.services.custom_factors import compute_custom_factor
from app.services.backtest.metrics import (
    calculate_calmar_ratio,
    calculate_downside_risk,
    calculate_drawdown_recovery,
    calculate_omega_ratio,
    calculate_tail_risk,
)
from app.services.instrument_rules import (
    InstrumentRules,
    InstrumentRulesSnapshot,
    default_rules_for_symbol,
)
from app.services.market_schedule import is_equity_market_open
from .contract import (
    PLATFORM_MAX_LEVERAGE, CompiledStrategyV2, StrategyV2ContractError,
    compile_strategy_v2, validate_protection_keys,
)
from .data import MultiAssetDataPortal
from .instruments import parse_instrument
from .equity import fees as equity_fees, session_date, market_of
from .readiness import ASIAN_EQUITY_MARKETS
from .frequencies import frequency_seconds, normalize_frequency, periods_per_year
from .protection import ProtectionDecision, ProtectionEngine, ProtectionSpec, ProtectionState


_PROTECTION_EXIT_REASONS = frozenset({
    "stop_loss",
    "take_profit",
    "trailing_stop",
    "time_limit",
})

_LIVE_SCHEDULE_GRACE = pd.Timedelta(minutes=5)

_ORDER_OPTION_NAMES = frozenset({
    "client_order_id",
    "execution_algo",
    "limit_price",
    "maker_offset_bps",
    "maker_wait_sec",
    "order_type",
    "position_side",
    "price",
    "protection",
    "reason",
    "stop_loss_pct",
    "stop_loss_price",
    "take_profit_pct",
    "take_profit_price",
    "exit_fraction",
    "stop_loss_exit_fraction",
    "take_profit_exit_fraction",
    "trailing_exit_fraction",
    "time_limit_exit_fraction",
    "time_limit_seconds",
    "trailing_activation_pct",
    "trailing_activation_points",
    "trailing_rebase_on_scale_in",
    "trailing_stop_pct",
    "trailing_stop_points",
    "type",
})


def _backtest_time_iso(value: Any) -> str:
    """Serialize the UTC-naive market index as an unambiguous UTC instant."""
    return _cached_backtest_time_iso(pd.Timestamp(value))


def _utc_naive_timestamp(value: Any) -> pd.Timestamp:
    timestamp = pd.Timestamp(value)
    if timestamp.tzinfo is not None:
        timestamp = timestamp.tz_convert("UTC").tz_localize(None)
    return timestamp


@lru_cache(maxsize=8192)
def _cached_backtest_time_iso(timestamp: pd.Timestamp) -> str:
    if timestamp.tzinfo is None:
        timestamp = timestamp.tz_localize("UTC")
    else:
        timestamp = timestamp.tz_convert("UTC")
    return timestamp.isoformat(timespec="seconds").replace("+00:00", "Z")


@dataclass
class Position:
    symbol: str
    amount: float = 0.0
    avg_cost: float = 0.0
    last_price: float = 0.0
    position_side: str = ""
    available_amount: float = 0.0
    protection_income: float = 0.0

    @property
    def market_value(self) -> float:
        return self.amount * self.last_price

@dataclass
class PortfolioState:
    starting_cash: float
    available_cash: float
    positions: dict[str, Position] = field(default_factory=dict)
    total_value: float = 0.0


def _normalize_position_side(value: object) -> str:
    side = str(value or "").strip().lower()
    return side if side in {"long", "short"} else ""


def _position_key(symbol: object, position_side: object = "") -> str:
    base = str(symbol or "")
    side = _normalize_position_side(position_side)
    return f"{base}::{side}" if side else base


def _grid_order_identity(client_order_id: object) -> tuple[int, str, str, int] | None:
    """Return the stable grid-cell identity encoded by the V2 robot template."""
    parts = str(client_order_id or "").strip().split("-")
    if len(parts) != 5 or parts[0] != "grid":
        return None
    try:
        cell_index = int(parts[1])
        cycle = int(parts[4])
    except (TypeError, ValueError):
        return None
    position_side = _normalize_position_side(parts[2])
    phase = str(parts[3] or "").strip().lower()
    if (
        cell_index < 0
        or cycle < 1
        or not position_side
        or phase not in {"entry", "exit"}
    ):
        return None
    return cell_index, position_side, phase, cycle


def _snapshot_timestamp(value: Any) -> pd.Timestamp | None:
    try:
        timestamp = pd.Timestamp(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return None if pd.isna(timestamp) else timestamp


def _snapshot_state_value(value: Any) -> Any:
    if isinstance(value, pd.Timestamp):
        return {
            "__strategy_v2_type__": "timestamp",
            "value": value.isoformat(),
        }
    if isinstance(value, Mapping):
        return {
            str(key): _snapshot_state_value(item)
            for key, item in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [_snapshot_state_value(item) for item in value]
    return value


def _restore_state_value(value: Any) -> Any:
    if isinstance(value, Mapping):
        if value.get("__strategy_v2_type__") == "timestamp":
            return pd.Timestamp(value.get("value"))
        return {
            str(key): _restore_state_value(item)
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [_restore_state_value(item) for item in value]
    return value


@dataclass(frozen=True)
class OrderIntent:
    symbol: str
    kind: str
    value: float
    reason: str = "strategy"
    protection: ProtectionSpec | None = None
    signal_time: pd.Timestamp | None = None
    attempts: int = 0
    pending_direction: int = 0
    order_type: str = "market"
    limit_price: float = 0.0
    execution_algo: str = "market"
    maker_wait_sec: float = 0.0
    maker_offset_bps: float = 0.0
    position_side: str = ""
    client_order_id: str = ""


class StrategyDataView:
    def __init__(self, portal: MultiAssetDataPortal):
        self.portal = portal

    def history(
        self,
        symbols: object,
        count: int,
        fields: object = None,
        *,
        frequency: object = None,
        **_: Any,
    ):
        return self.portal.history(symbols, count=count, fields=fields, frequency=frequency)

    def current(
        self,
        symbol: object,
        field: str = "close",
        *,
        frequency: object = None,
    ) -> float:
        return self.portal.current(symbol, field, frequency=frequency)

    def __getitem__(self, symbol: object) -> pd.DataFrame:
        return self.portal.visible_frame(symbol)


class StrategyRuntimeLogger:
    def __init__(self, sink) -> None:
        self._sink = sink

    def __call__(self, message: object, *_args: Any, **_kwargs: Any) -> None:
        self.info(message)

    def debug(self, message: object, *_args: Any, **_kwargs: Any) -> None:
        self._write("debug", message)

    def info(self, message: object, *_args: Any, **_kwargs: Any) -> None:
        self._write("info", message)

    def warning(self, message: object, *_args: Any, **_kwargs: Any) -> None:
        self._write("warning", message)

    warn = warning

    def error(self, message: object, *_args: Any, **_kwargs: Any) -> None:
        self._write("error", message)

    def _write(self, level: str, message: object) -> None:
        self._sink(f"[{level}] {message}")


class StrategyRuntimeContext:
    def __init__(
        self,
        *,
        portal: MultiAssetDataPortal,
        portfolio: PortfolioState,
        params: Mapping[str, Any] | None = None,
        custom_factor_resolver=None,
    ) -> None:
        self.portal = portal
        self.data = StrategyDataView(portal)
        self.portfolio = portfolio
        self.params = dict(params or {})
        self.custom_factor_resolver = custom_factor_resolver
        self.current_dt: pd.Timestamp | None = None
        self.previous_trading_date: pd.Timestamp | None = None
        self._orders: list[OrderIntent] = []
        self._logs: list[str] = []
        self._default_protection: ProtectionSpec | None = None
        self._indicator_cache: dict[tuple[Any, ...], pd.Series | pd.DataFrame] = {}
        self._handler_shapes: dict[str, tuple[Any, int | None]] = {}
        self._order_sequence = 0
        self._order_scope: tuple[str, dict[tuple[str, str, str], int]] | None = None
        self._order_statuses: dict[str, dict[str, Any]] = {}
        self._cancelled_order_ids: set[str] = set()
        self.live_order_cancellation = False
        self._last_exit_reasons: dict[str, str] = {}
        self.logger = StrategyRuntimeLogger(self.log)

    def invoke_handler(self, name: str, handler: Any, args: tuple[Any, ...]) -> Any:
        cached = self._handler_shapes.get(name)
        if cached is None or cached[0] is not handler:
            parameters = tuple(inspect.signature(handler).parameters.values())
            count = None if any(item.kind == inspect.Parameter.VAR_POSITIONAL for item in parameters) else sum(
                item.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
                for item in parameters
            )
            cached = (handler, count)
            self._handler_shapes[name] = cached
        return handler(*args if cached[1] is None else args[:cached[1]])

    def refresh_portal(self, portal: MultiAssetDataPortal) -> None:
        if self._indicator_cache:
            for frequency, frames in self.portal.frames_by_frequency.items():
                updated = portal.frames_by_frequency.get(frequency, {})
                if any(
                    key not in updated or not frame.equals(updated[key].iloc[:len(frame)])
                    for key, frame in frames.items()
                ):
                    self._indicator_cache.clear()
                    break
        self.portal = portal
        self.data = StrategyDataView(portal)

    def set_default_protection(self, **values: Any) -> None:
        validate_protection_keys(values, "set_default_protection")
        self._default_protection = ProtectionSpec.from_value(values)

    def order(self, symbol: object, amount: object, **kwargs: Any) -> str | None:
        return self._queue(symbol, "quantity", amount, kwargs)

    def order_value(self, symbol: object, value: object, **kwargs: Any) -> str | None:
        return self._queue(symbol, "value", value, kwargs)

    def order_target(self, symbol: object, amount: object, **kwargs: Any) -> str | None:
        return self._queue(symbol, "target_quantity", amount, kwargs)

    def order_target_value(self, symbol: object, value: object, **kwargs: Any) -> str | None:
        return self._queue(symbol, "target_value", value, kwargs)

    def order_target_percent(self, symbol: object, percent: object, **kwargs: Any) -> str | None:
        return self._queue(symbol, "target_percent", percent, kwargs)

    def get_order_status(self, client_order_id: object) -> dict[str, Any]:
        reference = str(client_order_id or "").strip()
        return dict(self._order_statuses.get(reference) or {
            "client_order_id": reference,
            "status": "unknown",
            "filled_quantity": 0.0,
            "filled_notional": 0.0,
            "fee": 0.0,
        })

    def cancel_order(self, client_order_id: object) -> bool:
        reference = str(client_order_id or "").strip()
        if not reference:
            return False
        current = dict(self._order_statuses.get(reference) or {})
        if str(current.get("status") or "").strip().lower() == "filled":
            return False
        queued = any(order.client_order_id == reference for order in self._orders)
        if queued:
            self._orders = [order for order in self._orders if order.client_order_id != reference]
        current.update({
            "client_order_id": reference,
            "status": "cancel_pending" if self.live_order_cancellation and not queued else "cancelled",
            "reason": "cancelled_by_strategy",
        })
        self._order_statuses[reference] = current
        self._cancelled_order_ids.add(reference)
        return True

    def flush_cancelled_order_ids(self) -> set[str]:
        references = set(self._cancelled_order_ids)
        self._cancelled_order_ids.clear()
        return references

    def update_order_statuses(self, values: Mapping[str, Mapping[str, Any]] | None) -> None:
        for reference, raw in (values or {}).items():
            key = str(reference or "").strip()
            if not key or not isinstance(raw, Mapping):
                continue
            self._order_statuses[key] = dict(raw)

    def order_references(self) -> set[str]:
        return set(self._order_statuses)

    def order_status_snapshot(self) -> dict[str, dict[str, Any]]:
        return {key: dict(value) for key, value in self._order_statuses.items()}

    def set_last_exit_reason(self, symbol: object, reason: object) -> None:
        self._last_exit_reasons[str(symbol or "")] = str(reason or "")

    def consume_last_exit_reason(self, symbol: object) -> str:
        return self._last_exit_reasons.pop(str(symbol or ""), "")

    def exit_reason_snapshot(self) -> dict[str, str]:
        return dict(self._last_exit_reasons)

    def restore_exit_reasons(self, values: Mapping[str, object] | None) -> None:
        self._last_exit_reasons = {
            str(key): str(value or "")
            for key, value in (values or {}).items()
        }

    def get_position(
        self,
        symbols: object = None,
        *,
        position_side: str = "",
    ) -> dict[str, Position] | Position:
        if symbols is None:
            return dict(self.portfolio.positions)
        if isinstance(symbols, str):
            try:
                key = self.portal.resolve_key(symbols)
            except Exception:
                key = str(symbols)
            leg_key = _position_key(key, position_side)
            current = self.portfolio.positions.get(leg_key)
            if current is not None:
                return current
            if not _normalize_position_side(position_side):
                leg_prefix = f"{key}::"
                matching_legs = [
                    position
                    for stored_key, position in self.portfolio.positions.items()
                    if stored_key.startswith(leg_prefix)
                    and _normalize_position_side(stored_key[len(leg_prefix):])
                ]
                open_legs = [
                    position
                    for position in matching_legs
                    if abs(float(position.amount or 0.0)) > 1e-12
                ]
                if len(open_legs) == 1:
                    return open_legs[0]
                if len(open_legs) > 1:
                    raise StrategyV2ContractError("strategyV2.positionSideRequired")
                if len(matching_legs) == 1:
                    return matching_legs[0]
            try:
                last_price = self.portal.current(key, "close", 0.0)
            except Exception:
                last_price = 0.0
            return Position(
                key,
                last_price=last_price,
                position_side=_normalize_position_side(position_side),
            )
        output: dict[str, Position] = {}
        for symbol in symbols:
            key = self.portal.resolve_key(symbol)
            leg_key = _position_key(key, position_side)
            if leg_key in self.portfolio.positions:
                output[leg_key] = self.portfolio.positions[leg_key]
        return output

    def get_positions(self, symbols: object = None) -> dict[str, Position]:
        positions = self.get_position(symbols)
        if isinstance(positions, Position):
            return {positions.symbol: positions}
        return positions

    def get_history(
        self,
        count: object,
        frequency: object = None,
        field: object = None,
        security_list: object = None,
        **_: Any,
    ):
        frames = self.portal.frames_for_frequency(frequency)
        symbols = security_list or list(frames.keys())
        return self.portal.history(
            symbols,
            count=int(count),
            fields=field,
            frequency=frequency,
        )

    def get_index_stocks(self, reference: object, **_: Any) -> list[str]:
        return self.portal.universe(str(reference or ""))

    def get_universe_stocks(self, reference: object = None, **_: Any) -> list[str]:
        return self.portal.universe(str(reference or ""))

    def is_trade(self, *_args: Any, **_kwargs: Any) -> bool:
        return self.current_dt is not None and any(
            pd.Timestamp(self.current_dt) in frame.index
            for frame in self.portal.frames.values()
        )

    def indicator(self, name: object, symbol: object = None, **params: Any):
        target = symbol or self._default_symbol()
        frequency = normalize_frequency(
            params.pop("frequency", None),
            self.portal.driving_frequency,
        )
        frame = self.portal.visible_frame(target, frequency=frequency)
        library_id = str(name or "").strip()
        if library_id.lower().startswith("talib:"):
            return compute_talib_indicator(library_id, frame, params)
        try:
            get_factor(library_id.lower())
        except FactorError as exc:
            if exc.code != "factor.notFound":
                raise
        else:
            return self._compute_builtin_indicator(
                library_id,
                target,
                frame,
                params,
                frequency=frequency,
            )
        if is_talib_available():
            try:
                return compute_talib_indicator(library_id, frame, params)
            except TalibFactorError as exc:
                if exc.code != "factor.notFound":
                    raise
        return self._compute_builtin_indicator(
            library_id,
            target,
            frame,
            params,
            frequency=frequency,
        )

    def _compute_builtin_indicator(
        self,
        library_id: str,
        target: object,
        frame: pd.DataFrame,
        params: Mapping[str, Any],
        *,
        frequency: str,
    ) -> pd.Series | pd.DataFrame:
        factor_id, normalized, outputs = _builtin_indicator_contract(library_id, params)
        if factor_id == "bollinger_bands" and not frame.empty:
            from app.services.factors.registry import compute_bollinger_series

            return compute_bollinger_series(frame, normalized).rename(outputs[0][0])
        resolved_target = self.portal.resolve_key(target, frequency=frequency)
        cache_key = (
            resolved_target,
            frequency,
            factor_id,
            tuple(sorted((str(key), repr(value)) for key, value in normalized.items())),
            tuple(outputs),
        )
        cached = self._indicator_cache.get(cache_key)
        cached_length = len(cached) if cached is not None else 0
        if cached is not None and (
            cached_length > len(frame)
            or not cached.index.equals(frame.index[:cached_length])
        ):
            cached = None
            cached_length = 0

        values = {
            column: (
                cached[column].tolist()
                if isinstance(cached, pd.DataFrame)
                else cached.tolist()
                if isinstance(cached, pd.Series) and len(outputs) == 1
                else []
            )
            for column, _ in outputs
        }
        for index in range(cached_length, len(frame)):
            visible = frame.iloc[:index + 1]
            for column, output in outputs:
                factor_params = dict(normalized)
                if output:
                    factor_params["output"] = output
                try:
                    value = compute_factor(factor_id, visible, factor_params)
                except FactorError as exc:
                    if exc.code not in {"factor.noData", "factor.insufficientHistory"}:
                        raise
                    value = float("nan")
                values[column].append(value)

        if len(outputs) == 1:
            column = outputs[0][0]
            result: pd.Series | pd.DataFrame = pd.Series(
                values[column], index=frame.index, name=column, dtype=float
            )
        else:
            result = pd.DataFrame(values, index=frame.index, dtype=float)
        self._indicator_cache[cache_key] = result
        return result

    def factor(self, name: object, symbol: object = None, **params: Any) -> float:
        target = symbol or self._default_symbol()
        frequency = normalize_frequency(
            params.pop("frequency", None),
            self.portal.driving_frequency,
        )
        frame = self.portal.visible_frame(target, frequency=frequency)
        factor_id = str(name or "").strip()
        if factor_id.lower().startswith("custom:"):
            if self.custom_factor_resolver is None:
                raise FactorError("factor.customNotFound")
            return compute_custom_factor(
                self.custom_factor_resolver(factor_id),
                frame,
                params,
            )
        return compute_catalog_factor(factor_id, frame, params)

    def get_factors(self, symbols: object, names: object, **params: Any) -> pd.DataFrame:
        requested_symbols = [symbols] if isinstance(symbols, str) else list(symbols or [])
        requested_names = [names] if isinstance(names, str) else list(names or [])
        rows = {}
        for symbol in requested_symbols:
            key = self.portal.resolve_key(symbol)
            rows[key] = {
                str(name): self.factor(name, key, **dict(params))
                for name in requested_names
            }
        return pd.DataFrame.from_dict(rows, orient="index")

    def get_fundamentals(self, fields: object, symbols: object = None, **_: Any) -> pd.DataFrame:
        requested_fields = [fields] if isinstance(fields, str) else list(fields or [])
        requested_symbols = (
            [symbols] if isinstance(symbols, str)
            else list(symbols or self.portal.frames.keys())
        )
        rows = {}
        for symbol in requested_symbols:
            key = self.portal.resolve_key(symbol)
            frame = self.portal.visible_frame(key, count=1)
            rows[key] = {
                str(field): frame.iloc[-1].get(_fundamental_column(field)) if not frame.empty else None
                for field in requested_fields
            }
        return pd.DataFrame.from_dict(rows, orient="index")

    def log(self, message: object) -> None:
        self._logs.append(str(message))

    def flush_orders(self) -> list[OrderIntent]:
        orders = list(self._orders)
        self._orders.clear()
        return orders

    def flush_logs(self) -> list[str]:
        logs = list(self._logs)
        self._logs.clear()
        return logs

    def _queue(
        self,
        symbol: object,
        kind: str,
        value: object,
        kwargs: Mapping[str, Any],
    ) -> str | None:
        unsupported = sorted(set(kwargs) - _ORDER_OPTION_NAMES)
        if unsupported:
            raise StrategyV2ContractError(
                f"strategyV2.apiCallInvalid:{kind}:unsupportedArgument:{unsupported[0]}"
            )
        key = self.portal.resolve_key(symbol)
        try:
            number = float(value)
        except Exception as exc:
            raise StrategyV2ContractError("strategyV2.orderValueInvalid") from exc
        if not math.isfinite(number):
            raise StrategyV2ContractError("strategyV2.orderValueInvalid")
        protection_values = kwargs.get("protection")
        if protection_values is not None:
            validate_protection_keys(protection_values, kind)
        inline_values = {
            name: kwargs.get(name)
            for name in (
                "stop_loss_pct",
                "stop_loss_price",
                "take_profit_pct",
                "take_profit_price",
                "trailing_stop_pct",
                "trailing_stop_points",
                "trailing_activation_pct",
                "trailing_activation_points",
                "exit_fraction",
                "stop_loss_exit_fraction",
                "take_profit_exit_fraction",
                "trailing_exit_fraction",
                "time_limit_exit_fraction",
                "time_limit_seconds",
                "trailing_rebase_on_scale_in",
            )
            if kwargs.get(name) is not None
        }
        protection = ProtectionSpec.from_value(protection_values, **inline_values)
        if protection is None:
            protection = self._default_protection
        order_type = str(kwargs.get("order_type") or kwargs.get("type") or "market").strip().lower()
        execution_algo = str(kwargs.get("execution_algo") or "").strip().lower()
        if order_type not in {"market", "limit"}:
            raise StrategyV2ContractError("strategyV2.orderTypeUnsupported")
        if not execution_algo:
            execution_algo = "limit" if order_type == "limit" else "market"
        if execution_algo in {"maker", "limit_then_market"}:
            execution_algo = "maker_then_market"
        if execution_algo not in {"market", "limit", "maker_then_market"}:
            raise StrategyV2ContractError("strategyV2.executionAlgoUnsupported")
        limit_price = kwargs.get("limit_price")
        if limit_price is None and order_type == "limit":
            limit_price = kwargs.get("price")
        try:
            limit_price_number = float(limit_price or 0.0)
            maker_wait_sec = max(0.0, float(kwargs.get("maker_wait_sec") or 0.0))
            maker_offset_bps = max(0.0, float(kwargs.get("maker_offset_bps") or 0.0))
        except Exception as exc:
            raise StrategyV2ContractError("strategyV2.invalidOrderPrice") from exc
        if execution_algo == "limit" and limit_price_number <= 0:
            raise StrategyV2ContractError("strategyV2.limitPriceRequired")
        self._order_sequence += 1
        client_order_id = str(kwargs.get("client_order_id") or "").strip()
        return_reference = bool(client_order_id)
        if not client_order_id:
            timestamp = (
                pd.Timestamp(self.current_dt).isoformat()
                if self.current_dt is not None
                else "discovery"
            )
            if self._order_scope is not None:
                prefix, sequences = self._order_scope
                order_key = (key, kind, _normalize_position_side(kwargs.get("position_side")))
                sequence = sequences.get(order_key, 0) + 1
                sequences[order_key] = sequence
                digest = hashlib.sha256(repr((prefix, order_key, sequence)).encode()).hexdigest()
                client_order_id = f"schedule-v2:{digest}"
            else:
                client_order_id = f"strategy-v2:{timestamp}:{self._order_sequence}"
        client_order_id = client_order_id[:100]
        self._order_statuses.setdefault(client_order_id, {
            "client_order_id": client_order_id,
            "status": "queued",
            "filled_quantity": 0.0,
            "filled_notional": 0.0,
            "fee": 0.0,
        })
        self._orders.append(OrderIntent(
            key,
            kind,
            number,
            str(kwargs.get("reason") or "strategy"),
            protection,
            self.current_dt,
            order_type=order_type,
            limit_price=limit_price_number,
            execution_algo=execution_algo,
            maker_wait_sec=maker_wait_sec,
            maker_offset_bps=maker_offset_bps,
            position_side=_normalize_position_side(kwargs.get("position_side")),
            client_order_id=client_order_id,
        ))
        # Strategy API V2 historically returned None from order helpers.
        # Preserve that contract for existing user code; callers that opt into
        # a stable client_order_id receive the reference for status tracking.
        return client_order_id if return_reference else None

    def _default_symbol(self) -> str:
        if len(self.portal.frames) != 1:
            raise StrategyV2ContractError("strategyV2.symbolRequiredForMultiAssetFactor")
        return next(iter(self.portal.frames))


def _builtin_indicator_contract(
    library_id: str,
    params: Mapping[str, Any],
) -> tuple[str, dict[str, Any], tuple[tuple[str, str], ...]]:
    name = str(library_id or "").strip().lower().replace("talib:", "")
    normalized = dict(params)

    aliases: dict[str, str] = {}
    outputs: tuple[tuple[str, str], ...] = ((name, ""),)
    factor_id = name
    if name in {"sma", "atr", "rsi", "adx"}:
        aliases = {"timeperiod": "period"}
    elif name == "macd":
        aliases = {
            "fastperiod": "fast_period",
            "slowperiod": "slow_period",
            "signalperiod": "signal_period",
        }
        outputs = (
            ("macd", "line"),
            ("macdsignal", "signal"),
            ("macdhist", "histogram"),
        )
    elif name in {"stoch", "stochastic"}:
        factor_id = "stochastic"
        aliases = {
            "fastk_period": "period",
            "slowk_period": "smooth_k",
            "slowd_period": "smooth_d",
        }
        outputs = (("slowk", "k"), ("slowd", "d"))
    elif name == "kdj":
        aliases = {
            "fastk_period": "period",
            "slowk_period": "k_period",
            "slowd_period": "d_period",
        }
        outputs = (("k", "k"), ("d", "d"), ("j", "j"))

    for source, destination in aliases.items():
        if source in normalized:
            normalized[destination] = normalized.pop(source)
    get_factor(factor_id)
    return factor_id, normalized, outputs


class MultiAssetSimulationBroker:
    def __init__(
        self,
        *,
        initial_capital: float,
        leverage: float = 1.0,
        commission: float = 0.0005,
        slippage: float = 0.0005,
        instrument_rules: InstrumentRulesSnapshot | Mapping[str, InstrumentRules | Mapping[str, Any]] | None = None,
    ) -> None:
        self.portfolio = PortfolioState(initial_capital, initial_capital, total_value=initial_capital)
        self.leverage = max(1.0, float(leverage or 1.0))
        self.commission = max(0.0, float(commission or 0.0))
        self.slippage = max(0.0, float(slippage or 0.0))
        self.instrument_rules = instrument_rules
        self.corporate_actions: list[dict[str, Any]] = []
        self.dividend_receivable = 0.0
        self._dividends: list[dict[str, Any]] = []
        self._equity_action_keys: set[tuple[str, pd.Timestamp]] = set()
        self._unsettled: dict[str, tuple[Any, float]] = {}
        self.executions: list[dict[str, Any]] = []
        self.closed_trades: list[dict[str, Any]] = []
        self._entries: dict[str, dict[str, Any]] = {}
        self._grid_entries: dict[str, dict[str, Any]] = {}
        self._protections: dict[str, ProtectionState] = {}
        self.protection_events: list[dict[str, Any]] = []
        self.order_ledger: list[dict[str, Any]] = []
        self._resting_deferred_events: dict[str, int] = {}
        self.rebalance_records: list[dict[str, Any]] = []
        self.holding_snapshots: list[dict[str, Any]] = []
        self.protection_engine = ProtectionEngine()
        self._deferred_protection_orders: list[OrderIntent] = []
        self._deferred_protection_decisions: dict[str, tuple[float, ProtectionDecision, bool]] = {}
        self.equity_curve: list[dict[str, Any]] = []
        self._order_sequence = 0
        self.bankrupt = False
        self.liquidation_events: list[dict[str, Any]] = []
        self.liquidation_adjustment = 0.0

    def apply_equity_actions(self, portal, timestamp):
        """Apply ex-date entitlements before orders; pay cash only on pay date."""
        changed = set()
        ts = pd.Timestamp(timestamp)
        for symbol in portal.frames:
            bar = portal.bar_at(symbol, timestamp)
            if not bar or not bar.get("equity_model"):
                continue
            for key, position in self.portfolio.positions.items():
                if position.symbol == symbol:
                    day, locked = self._unsettled.get(key, (None, 0.0))
                    position.available_amount = max(0.0, position.amount - (locked if day == session_date(symbol, ts) else 0.0))
            identity = (symbol, ts)
            if identity in self._equity_action_keys:
                continue
            self._equity_action_keys.add(identity)
            ratio = float(bar.get("split_ratio") or 1.0)
            dividend = float(bar.get("cash_dividend") or 0.0)
            if ratio == 1 and dividend == 0:
                continue
            changed.add(symbol)
            for key, position in list(self.portfolio.positions.items()):
                if position.symbol != symbol:
                    continue
                old_quantity = position.amount
                entitlement = old_quantity * dividend
                position.amount *= ratio
                position.available_amount *= ratio
                position.avg_cost /= ratio
                position.protection_income = (position.protection_income + dividend) / ratio
                position.last_price = max(0.0, position.last_price - dividend) / ratio
                day, locked = self._unsettled.get(key, (None, 0.0))
                self._unsettled[key] = (day, locked * ratio)
                entry = self._entries.get(key)
                if entry:
                    entry["quantity"] *= ratio
                    entry["price"] /= ratio
                for grid_entry in self._grid_entries.values():
                    if grid_entry.get("position_key") == key:
                        grid_entry["quantity"] *= ratio
                        grid_entry["entry_price"] /= ratio
                protection = self._protections.get(key)
                if protection:
                    for name in ("entry_price", "highest_price", "lowest_price"):
                        setattr(protection, name, max(0.0, getattr(protection, name) - dividend) / ratio)
                    spec = protection.spec
                    protection.spec = replace(spec,
                        stop_loss_price=max(0.0, spec.stop_loss_price - dividend) / ratio if spec.stop_loss_price else 0.0,
                        take_profit_price=max(0.0, spec.take_profit_price - dividend) / ratio if spec.take_profit_price else 0.0,
                        trailing_stop_points=spec.trailing_stop_points / ratio,
                        trailing_activation_points=spec.trailing_activation_points / ratio)
                self.dividend_receivable += entitlement
                if entitlement:
                    self._dividends.append({"symbol": symbol, "amount": entitlement,
                                           "pay_time": float(bar.get("dividend_pay_time") or 0)})
                self.corporate_actions.append({
                    "time": _backtest_time_iso(ts), "symbol": symbol, "position_key": key,
                    "kind": "ex_date", "split_ratio": ratio, "dividend_per_share": dividend,
                    "quantity_before": old_quantity, "quantity_delta": position.amount - old_quantity,
                    "receivable_delta": entitlement, "cash_delta": 0.0,
                    "execution_index": len(self.executions),
                })
        for item in list(self._dividends):
            pay_time = item["pay_time"]
            if pay_time <= 0 or ts < pd.Timestamp(pay_time, unit="s"):
                continue
            amount = item["amount"]
            self.portfolio.available_cash += amount
            self.dividend_receivable -= amount
            self.corporate_actions.append({
                "time": _backtest_time_iso(ts), "symbol": item["symbol"],
                "kind": "dividend_payment", "cash_delta": amount,
                "receivable_delta": -amount, "quantity_delta": 0.0,
                "execution_index": len(self.executions),
            })
            self._dividends.remove(item)
        return changed

    def execute(
        self,
        orders: Iterable[OrderIntent],
        portal: MultiAssetDataPortal,
        timestamp: Any,
        *,
        price_overrides: Mapping[str, float] | None = None,
    ) -> list[OrderIntent]:
        deferred: list[OrderIntent] = []
        batch_orders = list(orders)
        if not batch_orders:
            return deferred
        execution_price_overrides = dict(price_overrides or {})
        equity_before = self.mark_to_market_before_fill(
            portal,
            timestamp,
            price_overrides=execution_price_overrides,
        )
        cash_before = float(self.portfolio.available_cash)
        target_weights: dict[str, float] = {}
        batch_event_indexes: list[int] = []
        for order in batch_orders:
            forced_liquidation = order.reason == "margin_liquidation"
            self._order_sequence += 1
            order_id = f"{pd.Timestamp(timestamp).isoformat()}:{self._order_sequence}"
            position_key = _position_key(order.symbol, order.position_side)
            override = (price_overrides or {}).get(position_key)
            if override is None:
                override = (price_overrides or {}).get(order.symbol)
            bar = portal.bar_at(order.symbol, timestamp)
            if ((bar or {}).get("equity_model") and frequency_seconds(portal.driving_frequency) < 86400
                    and not is_equity_market_open(market_of(order.symbol), pd.Timestamp(timestamp).to_pydatetime())):
                batch_event_indexes.append(self._append_order_event(self._order_event(
                    order_id, order, timestamp, "deferred", "equity_market_closed",
                ), coalesce_resting=True))
                deferred.append(order)
                continue
            open_price = float(override) if override is not None else (float(bar["open"]) if bar else None)
            blocked_reason = "" if forced_liquidation else self._execution_block_reason(order, bar, open_price)
            if blocked_reason:
                status = "rejected" if order.attempts >= 4 else "deferred"
                event = self._order_event(order_id, order, timestamp, status, blocked_reason)
                batch_event_indexes.append(self._append_order_event(event))
                if status == "deferred":
                    deferred.append(replace(order, attempts=order.attempts + 1))
                continue
            current = self.portfolio.positions.get(position_key) or Position(
                order.symbol,
                position_side=_normalize_position_side(order.position_side),
            )
            # Every target in one execution batch is sized from the same
            # pre-fill snapshot. The snapshot contains only prices observable
            # at the declared fill instant, never the current bar's later
            # close/high/low values.
            equity = equity_before
            is_limit_order = order.order_type == "limit" or order.execution_algo == "limit"
            sizing_price = (
                float(order.limit_price)
                if is_limit_order and float(order.limit_price or 0.0) > 0
                else open_price
            )
            target_qty = self._target_quantity(order, current, sizing_price, equity)
            target_weight = target_qty * sizing_price / equity if equity else 0.0
            if abs(target_weight) > 1e-12 or abs(current.amount) > 1e-12:
                target_weights[position_key] = target_weight
            delta = target_qty - current.amount
            direction = 1 if delta > 0 else -1 if delta < 0 else 0
            if order.pending_direction and direction != order.pending_direction:
                batch_event_indexes.append(self._append_order_event(self._order_event(
                    order_id, order, timestamp, "rejected", "target_already_met",
                    requested_quantity=0.0,
                )))
                continue
            closes_position = (
                order.kind in {"target_quantity", "target_value", "target_percent"}
                and abs(target_qty) <= 1e-12
                and abs(current.amount) > 1e-12
            )
            reconciles_swap_remainder = closes_position and (
                self._is_crypto_swap_symbol(order.symbol)
                or str(order.symbol).lower().startswith("crypto:")
                and str(order.symbol).split("@", 1)[0].upper().endswith(("/USDT", "/USDC", "/USD"))
            )
            if (
                str(order.symbol).lower().startswith("crypto:")
                and str(order.symbol).split("@", 1)[0].upper().endswith(("/USDT", "/USDC", "/USD"))
                and order.kind.startswith("target_")
                and current.amount * target_qty > 0
                and abs(delta * sizing_price) <= 10.0 + 1e-9
            ):
                batch_event_indexes.append(self._append_order_event(self._order_event(
                    order_id, order, timestamp, "rejected", "target_already_met",
                    requested_quantity=0.0,
                )))
                continue
            if abs(delta) <= 1e-12 or (abs(delta * sizing_price) < 0.01 and not closes_position):
                batch_event_indexes.append(self._append_order_event(self._order_event(
                    order_id, order, timestamp, "rejected", "target_already_met",
                    requested_quantity=0.0,
                )))
                continue
            fill_reference = "bar_open"
            if is_limit_order:
                limit_price = float(order.limit_price or 0.0)
                high_price = float((bar or {}).get("high") or open_price)
                low_price = float((bar or {}).get("low") or open_price)
                if limit_price <= 0:
                    batch_event_indexes.append(self._append_order_event(self._order_event(
                        order_id,
                        order,
                        timestamp,
                        "rejected",
                        "limit_price_required",
                        requested_quantity=abs(delta),
                    )))
                    continue
                if delta > 0 and open_price <= limit_price:
                    fill_price = open_price
                    fill_reference = "gap_open"
                elif delta > 0 and low_price <= limit_price:
                    fill_price = limit_price
                    fill_reference = "limit"
                elif delta < 0 and open_price >= limit_price:
                    fill_price = open_price
                    fill_reference = "gap_open"
                elif delta < 0 and high_price >= limit_price:
                    fill_price = limit_price
                    fill_reference = "limit"
                else:
                    batch_event_indexes.append(self._append_order_event(self._order_event(
                        order_id,
                        order,
                        timestamp,
                        "deferred",
                        "limit_not_reached",
                        requested_quantity=abs(delta),
                        price=limit_price,
                    ), coalesce_resting=True))
                    # Resting limits remain active until filled; unlike missing
                    # market data they must not expire after four bars.
                    deferred.append(order)
                    continue
            else:
                fill_price = open_price * (
                    1.0 + self.slippage if delta > 0 else 1.0 - self.slippage
                )
            requested_delta = delta
            rules = self._rules_for(order.symbol)
            lot_size = self._lot_size(order.symbol, rules)
            equity_model = bool((bar or {}).get("equity_model"))
            minimum_buy = 0.0
            if equity_model:
                lot_size = float(bar.get("board_lot") or 0)
                minimum_buy = float(bar.get("minimum_buy") or lot_size)
                if lot_size <= 0 or not math.isfinite(lot_size):
                    raise StrategyV2ContractError(f"strategyV2.equityBoardLotMissing:{order.symbol}")
                if target_qty < -1e-12:
                    batch_event_indexes.append(self._append_order_event(self._order_event(
                        order_id, order, timestamp, "rejected", "equity_short_borrow_unavailable",
                        requested_quantity=abs(delta),
                    )))
                    continue
                if delta < 0 and bool(bar.get("t_plus_one")):
                    day, locked = self._unsettled.get(position_key, (None, 0.0))
                    available = max(0.0, current.amount - (locked if day == session_date(order.symbol, timestamp) else 0.0))
                    if available <= 1e-12:
                        batch_event_indexes.append(self._append_order_event(self._order_event(
                            order_id, order, timestamp, "deferred", "t_plus_one",
                            requested_quantity=abs(delta),
                        ), coalesce_resting=True))
                        deferred.append(order)
                        continue
                    delta = max(delta, -available)
            delta = self._round_to_lot(delta, lot_size)
            exact_close_remainder = False
            if equity_model and closes_position:
                day, locked = self._unsettled.get(position_key, (None, 0.0))
                locked_today = locked if bool(bar.get("t_plus_one")) and day == session_date(order.symbol, timestamp) else 0.0
                if locked_today <= 1e-12:
                    delta = -current.amount
                    exact_close_remainder = True
            if reconciles_swap_remainder and abs(delta) < lot_size - 1e-12 and abs(current.amount * fill_price) <= 10.0:
                # A simulated position may contain a sub-lot numerical residue.
                # A target-zero order reconciles that residue exactly instead of
                # leaving an uncloseable position or silently writing it off.
                delta = -current.amount
                exact_close_remainder = True
            if abs(delta) < lot_size - 1e-12 and not exact_close_remainder:
                batch_event_indexes.append(self._append_order_event(self._order_event(
                    order_id, order, timestamp, "rejected", "minimum_trade_unit",
                    requested_quantity=abs(requested_delta),
                )))
                continue
            liquidity_cap = None if forced_liquidation else self._liquidity_cap(bar, lot_size)
            if liquidity_cap is not None and abs(delta) > liquidity_cap:
                delta = math.copysign(liquidity_cap, delta)
                exact_close_remainder = False
            if reconciles_swap_remainder and current.amount * delta < 0:
                residual = current.amount + delta
                if (
                    0 < abs(residual) < lot_size - 1e-12
                    and abs(residual * fill_price) <= 10.0
                    and (liquidity_cap is None or abs(current.amount) <= liquidity_cap)
                ):
                    delta = -current.amount
                    exact_close_remainder = True
            if forced_liquidation or exact_close_remainder:
                feasible_delta, constraint_reason = delta, ""
            else:
                feasible_delta, constraint_reason = self._feasible_delta(
                    delta=delta,
                    current=current,
                    fill_price=fill_price,
                    equity=equity,
                    lot_size=lot_size,
                    position_key=position_key,
                )
            if abs(feasible_delta) < lot_size - 1e-12 and not exact_close_remainder:
                batch_event_indexes.append(self._append_order_event(self._order_event(
                    order_id,
                    order,
                    timestamp,
                    "rejected",
                    constraint_reason or "position_limit",
                    requested_quantity=abs(requested_delta),
                )))
                continue
            delta = feasible_delta
            if equity_model and delta > 0:
                budget = max(0.0, self.portfolio.available_cash + equity * (self.leverage - 1))
                low, high = 0, int(round(delta / lot_size))
                while low < high:
                    units = (low + high + 1) // 2
                    candidate = units * lot_size
                    expense = candidate * fill_price + sum(equity_fees(
                        order.symbol, candidate, fill_price, timestamp, self.commission,
                        stamp_exempt=bool(bar.get("stamp_exempt"))).values())
                    if expense <= budget + 1e-9:
                        low = units
                    else:
                        high = units - 1
                delta = low * lot_size
            if equity_model and (abs(delta) <= 1e-12 or (not exact_close_remainder and abs(delta) < minimum_buy - 1e-12)):
                batch_event_indexes.append(self._append_order_event(self._order_event(
                    order_id, order, timestamp, "rejected", "minimum_trade_unit",
                    requested_quantity=abs(requested_delta),
                )))
                continue
            min_amount = max(0.0, float(rules.min_amount or 0.0))
            min_notional = max(0.0, float(rules.min_notional or 0.0))
            pure_reduction = self._is_pure_reduction(current.amount, delta)
            swap_reduction = (
                pure_reduction and self._is_crypto_swap_symbol(order.symbol)
            )
            if (
                min_amount > 0
                and abs(delta) + 1e-12 < min_amount
                and not forced_liquidation
                and not swap_reduction
                and not exact_close_remainder
            ):
                batch_event_indexes.append(self._append_order_event(self._order_event(
                    order_id, order, timestamp, "rejected", "minimum_trade_unit",
                    requested_quantity=abs(requested_delta),
                )))
                continue
            if (
                min_notional > 0
                and fill_price > 0
                and not forced_liquidation
                and not swap_reduction
                and not exact_close_remainder
                and abs(delta * fill_price) < min_notional
            ):
                batch_event_indexes.append(self._append_order_event(self._order_event(
                    order_id, order, timestamp, "rejected", "min_notional",
                    requested_quantity=abs(requested_delta),
                )))
                continue
            target_qty = current.amount + delta
            remaining_quantity = max(0.0, abs(requested_delta) - abs(delta))
            has_tradable_remainder = (
                remaining_quantity + 1e-12 >= lot_size
                and remaining_quantity * fill_price + 1e-12 >= 0.01
            )
            execution_status = "partial" if has_tradable_remainder else "filled"
            notional = abs(delta * fill_price)
            fee = notional * self.commission
            fee_parts = None
            if equity_model:
                fee_parts = equity_fees(order.symbol, delta, fill_price, timestamp, self.commission,
                                       stamp_exempt=bool(bar.get("stamp_exempt")))
                fee = sum(fee_parts.values())
                if delta > 0 and delta * fill_price + fee > self.portfolio.available_cash + equity * (self.leverage - 1) + 1e-9:
                    batch_event_indexes.append(self._append_order_event(self._order_event(
                        order_id, order, timestamp, "rejected", "insufficient_cash_with_taxes",
                        requested_quantity=abs(requested_delta),
                    )))
                    continue
            projected_cash = self.portfolio.available_cash - delta * fill_price - fee
            old_amount = current.amount
            old_cost = current.avg_cost
            current.amount = target_qty
            current.avg_cost = _next_average_cost(old_amount, current.avg_cost, delta, fill_price)
            if equity_model and delta > 0 and target_qty > 0:
                current.protection_income *= max(0.0, old_amount) / target_qty
            current.last_price = fill_price
            if equity_model:
                day = session_date(order.symbol, timestamp)
                previous_day, locked = self._unsettled.get(position_key, (None, 0.0))
                locked = locked if previous_day == day else 0.0
                if bool(bar.get("t_plus_one")) and delta > 0:
                    locked += delta
                self._unsettled[position_key] = (day, locked)
                current.available_amount = max(0.0, current.amount - locked)
            execution_price_overrides[position_key] = fill_price
            self.portfolio.available_cash = projected_cash
            if abs(current.amount) <= 1e-12:
                current.amount = 0.0
                self.portfolio.positions.pop(position_key, None)
                self._protections.pop(position_key, None)
            else:
                self.portfolio.positions[position_key] = current
                new_side = "long" if current.amount > 0 else "short"
                existing = self._protections.get(position_key)
                if existing is not None and existing.side != new_side:
                    self._protections.pop(position_key)
                    existing = None
                if order.protection is not None:
                    if existing is not None:
                        existing.apply_scale_in(
                            entry_price=current.avg_cost,
                            fill_price=fill_price,
                            spec=order.protection,
                            scaled_at=timestamp,
                        )
                    else:
                        self._protections[position_key] = ProtectionState.open(
                            symbol=order.symbol,
                            side=new_side,
                            entry_price=current.avg_cost,
                            spec=order.protection,
                            opened_at=timestamp,
                        )
            self.portfolio.total_value = self.portfolio.available_cash + self.dividend_receivable + sum(
                position.market_value for position in self.portfolio.positions.values()
            )
            execution_type, inferred_position_side = _execution_identity(old_amount, target_qty, delta)
            position_side = _normalize_position_side(order.position_side) or inferred_position_side
            execution = {
                "order_id": order_id,
                "symbol": order.symbol,
                "time": _backtest_time_iso(timestamp),
                "side": "buy" if delta > 0 else "sell",
                "type": execution_type,
                "position_side": position_side,
                "position_key": position_key,
                "quantity": abs(delta),
                "price": fill_price,
                "notional": notional,
                "commission": fee,
                "fee_components": fee_parts,
                "equity_model": equity_model,
                "stamp_exempt": bool((bar or {}).get("stamp_exempt")),
                "balance": self.portfolio.total_value,
                "reason": order.reason,
                "client_order_id": str(order.client_order_id or ""),
                "signal_time": _backtest_time_iso(order.signal_time if order.signal_time is not None else timestamp),
                "fill_reference": fill_reference,
                "reference_price": open_price,
                "order_type": "limit" if is_limit_order else "market",
                "limit_price": float(order.limit_price or 0.0) if is_limit_order else 0.0,
                "status": execution_status,
                "requested_quantity": abs(requested_delta),
                "sub_lot_reconciled": exact_close_remainder,
            }
            self.executions.append(execution)
            reason = "margin_liquidation" if forced_liquidation else "filled"
            if execution_status == "partial":
                reason = constraint_reason or (
                    "insufficient_liquidity"
                    if liquidity_cap is not None and abs(requested_delta) > liquidity_cap
                    else "partial_fill"
                )
            batch_event_indexes.append(self._append_order_event(self._order_event(
                order_id,
                order,
                timestamp,
                execution["status"],
                reason,
                requested_quantity=abs(requested_delta),
                filled_quantity=abs(delta),
                price=fill_price,
                commission=fee,
            )))
            self._record_closed_trade(
                execution=execution,
                old_amount=old_amount,
                old_cost=old_cost,
                target_amount=target_qty,
            )
            if execution["status"] == "partial" and (is_limit_order or order.attempts < 4):
                next_attempts = order.attempts if is_limit_order else order.attempts + 1
                if order.kind == "quantity":
                    remaining_value = math.copysign(
                        max(0.0, abs(requested_delta) - abs(delta)),
                        requested_delta,
                    )
                    deferred.append(replace(
                        order,
                        value=remaining_value,
                        attempts=next_attempts,
                        pending_direction=1 if requested_delta > 0 else -1,
                    ))
                elif order.kind == "value":
                    remaining_value = math.copysign(
                        max(0.0, abs(requested_delta) - abs(delta)) * sizing_price,
                        requested_delta,
                    )
                    deferred.append(replace(
                        order,
                        value=remaining_value,
                        attempts=next_attempts,
                        pending_direction=1 if requested_delta > 0 else -1,
                    ))
                else:
                    deferred.append(replace(
                        order,
                        attempts=next_attempts,
                        pending_direction=1 if requested_delta > 0 else -1,
                    ))
        self._record_rebalance(
            portal=portal,
            timestamp=timestamp,
            equity_before=equity_before,
            cash_before=cash_before,
            target_weights=target_weights,
            event_indexes=batch_event_indexes,
            price_overrides=execution_price_overrides,
        )
        return deferred

    def liquidate_if_insolvent(
        self,
        portal: MultiAssetDataPortal,
        timestamp: Any,
    ) -> bool:
        """Force-close an insolvent leveraged account and stop further strategy orders."""
        if self.bankrupt:
            return True
        equity_before = self.mark_to_market(portal, timestamp)
        if equity_before > 0:
            return False

        orders: list[OrderIntent] = []
        price_overrides: dict[str, float] = {}
        for position in list(self.portfolio.positions.values()):
            price = portal.close_at(position.symbol, timestamp)
            if price is None or not math.isfinite(float(price)) or float(price) <= 0:
                price = position.last_price or position.avg_cost
            if price is None or not math.isfinite(float(price)) or float(price) <= 0:
                continue
            orders.append(OrderIntent(
                position.symbol,
                "target_quantity",
                0.0,
                "margin_liquidation",
                signal_time=pd.Timestamp(timestamp),
                position_side=position.position_side,
            ))
            price_overrides[position.symbol] = float(price)

        if orders:
            self.execute(orders, portal, timestamp, price_overrides=price_overrides)

        # A backtest has no exchange insurance-fund model. Absorb any residual
        # deficit after forced liquidation so equity cannot continue below zero.
        deficit = max(0.0, -float(self.portfolio.available_cash))
        if deficit:
            self.liquidation_adjustment += deficit
            self.portfolio.available_cash += deficit
        self.portfolio.total_value = max(0.0, self.mark_to_market(portal, timestamp))
        self.bankrupt = True
        self.liquidation_events.append({
            "time": _backtest_time_iso(timestamp),
            "equityBefore": equity_before,
            "deficitAbsorbed": deficit,
            "positionsClosed": len(orders),
        })
        return True

    def _execution_block_reason(
        self,
        order: OrderIntent,
        bar: Mapping[str, Any] | None,
        open_price: float | None,
    ) -> str:
        if bar is None or open_price is None or not math.isfinite(open_price) or open_price <= 0:
            return "no_price"
        if _truthy(bar.get("suspended")) or _truthy(bar.get("is_suspended")):
            return "suspended"
        if bar.get("equity_model") and (not math.isfinite(float(bar.get("volume") or 0)) or float(bar.get("volume") or 0) <= 0):
            return "no_liquidity"
        position_key = _position_key(order.symbol, order.position_side)
        current = self.portfolio.positions.get(position_key) or Position(
            order.symbol,
            position_side=_normalize_position_side(order.position_side),
        )
        target = self._target_quantity(order, current, open_price, max(self.portfolio.total_value, 0.0))
        delta = target - current.amount
        if delta > 0 and (_truthy(bar.get("limit_up")) or _truthy(bar.get("is_limit_up"))):
            return "limit_up"
        if delta < 0 and (_truthy(bar.get("limit_down")) or _truthy(bar.get("is_limit_down"))):
            return "limit_down"
        return ""

    def _feasible_delta(
        self,
        *,
        delta: float,
        current: Position,
        fill_price: float,
        equity: float,
        lot_size: float,
        position_key: str,
    ) -> tuple[float, str]:
        requested_direction = 1 if delta > 0 else -1 if delta < 0 else 0
        feasible = delta
        reason = ""
        if feasible > 0:
            borrowing_floor = -equity * (self.leverage - 1.0)
            spendable = max(0.0, self.portfolio.available_cash - borrowing_floor)
            cash_cap = spendable / max(fill_price * (1.0 + self.commission), 1e-12)
            if feasible > cash_cap:
                feasible = cash_cap
                reason = "insufficient_cash"
        gross_limit = max(0.0, equity * self.leverage - self._gross_value(exclude=position_key))
        max_target_abs = gross_limit / max(fill_price, 1e-12)
        desired_target = current.amount + feasible
        if abs(desired_target) > max_target_abs + 1e-12:
            capped_target = math.copysign(max_target_abs, desired_target)
            feasible = capped_target - current.amount
            reason = "position_limit"
        # A risk cap may reduce the admissible target below the current
        # position after fees/slippage are applied. It must never turn an
        # incremental buy into a sell (or vice versa); forced deleveraging is
        # handled by the explicit liquidation path.
        feasible_direction = 1 if feasible > 0 else -1 if feasible < 0 else 0
        if requested_direction and feasible_direction not in {0, requested_direction}:
            return 0.0, reason or "position_limit"
        return self._round_to_lot(feasible, lot_size), reason

    @staticmethod
    def _lot_size(symbol: str, rules: InstrumentRules) -> float:
        explicit = float(rules.amount_step or 0.0)
        if explicit > 0:
            return explicit
        return 1e-8 if str(symbol).startswith("Crypto:") else 1.0

    def _rules_for(self, symbol: str) -> InstrumentRules:
        source = self.instrument_rules
        item: InstrumentRules | Mapping[str, Any] | None = None
        if isinstance(source, InstrumentRulesSnapshot):
            item = source.get(symbol)
        elif isinstance(source, Mapping):
            item = source.get(symbol)
        if isinstance(item, InstrumentRules):
            return item
        if isinstance(item, Mapping):
            return InstrumentRules.from_mapping(item)
        return default_rules_for_symbol(symbol)

    @staticmethod
    def _is_pure_reduction(current_amount: float, delta: float) -> bool:
        return (
            current_amount * delta < 0
            and abs(delta) <= abs(current_amount) + 1e-12
        )

    @staticmethod
    def _is_crypto_swap_symbol(symbol: str) -> bool:
        text = str(symbol or "").strip().lower()
        if not text.startswith("crypto:") or "@" not in text:
            return False
        binding = text.rsplit("@", 1)[-1]
        return binding == "swap" or binding.endswith(":swap")

    @staticmethod
    def _round_to_lot(value: float, lot_size: float) -> float:
        if lot_size <= 0:
            return value
        ratio = abs(value) / lot_size
        nearest = round(ratio)
        # Recover an integral lot count lost to binary arithmetic, without
        # rounding genuine fractional lots up to a larger order.
        units = nearest if abs(ratio - nearest) <= max(1e-12, 4 * math.ulp(ratio)) else math.floor(ratio)
        return math.copysign(units * lot_size, value) if units else 0.0

    @staticmethod
    def _liquidity_cap(bar: Mapping[str, Any] | None, lot_size: float) -> float | None:
        volume = float((bar or {}).get("volume") or 0.0)
        if volume <= 0:
            return None
        cap = volume * 0.1
        units = math.floor(cap / lot_size + 1e-10)
        return units * lot_size if units else 0.0

    @staticmethod
    def _order_event(
        order_id: str,
        order: OrderIntent,
        timestamp: Any,
        status: str,
        reason: str,
        *,
        requested_quantity: float = 0.0,
        filled_quantity: float = 0.0,
        price: float = 0.0,
        commission: float = 0.0,
    ) -> dict[str, Any]:
        return {
            "orderId": order_id,
            "clientOrderId": str(order.client_order_id or ""),
            "symbol": order.symbol,
            "positionSide": _normalize_position_side(order.position_side),
            "kind": order.kind,
            "value": order.value,
            "reason": order.reason,
            "status": status,
            "statusReason": reason,
            "signalTime": _backtest_time_iso(order.signal_time if order.signal_time is not None else timestamp),
            "eventTime": _backtest_time_iso(timestamp),
            "attempt": order.attempts + 1,
            "requestedQuantity": requested_quantity,
            "filledQuantity": filled_quantity,
            "price": price,
            "commission": commission,
        }

    def _append_order_event(
        self,
        event: dict[str, Any],
        *,
        coalesce_resting: bool = False,
    ) -> int:
        """Append an economic order event, compacting repeated resting polls.

        A limit order that remains outside the bar range has not changed
        economically.  Persist one audit row for that continuous resting
        period and retain its first/last timestamps plus exact poll count.
        Filled, partial, rejected, and other deferred transitions always get
        their own rows and terminate the previous resting period.
        """
        reference = str(event.get("clientOrderId") or "").strip()
        if coalesce_resting and reference:
            existing_index = self._resting_deferred_events.get(reference)
            if existing_index is not None and 0 <= existing_index < len(self.order_ledger):
                existing = self.order_ledger[existing_index]
                if (
                    existing.get("status") == "deferred"
                    and existing.get("statusReason") == event.get("statusReason")
                ):
                    requested = float(event.get("requestedQuantity") or 0.0)
                    existing["lastEventTime"] = event.get("eventTime")
                    existing["lastOrderId"] = event.get("orderId")
                    existing["occurrenceCount"] = int(existing.get("occurrenceCount") or 1) + 1
                    existing["requestedQuantity"] = requested
                    existing["minRequestedQuantity"] = min(
                        float(existing.get("minRequestedQuantity") or requested),
                        requested,
                    )
                    existing["maxRequestedQuantity"] = max(
                        float(existing.get("maxRequestedQuantity") or requested),
                        requested,
                    )
                    return existing_index

            requested = float(event.get("requestedQuantity") or 0.0)
            event["firstEventTime"] = event.get("eventTime")
            event["lastEventTime"] = event.get("eventTime")
            event["occurrenceCount"] = 1
            event["minRequestedQuantity"] = requested
            event["maxRequestedQuantity"] = requested
        elif reference:
            self._resting_deferred_events.pop(reference, None)

        self.order_ledger.append(event)
        index = len(self.order_ledger) - 1
        if coalesce_resting and reference:
            self._resting_deferred_events[reference] = index
        return index

    def release_resting_order_references(self, references: Iterable[str]) -> None:
        """End deferred-ledger compaction windows for strategy cancellations."""
        for reference in references:
            self._resting_deferred_events.pop(str(reference or "").strip(), None)

    def _record_rebalance(
        self,
        *,
        portal: MultiAssetDataPortal,
        timestamp: Any,
        equity_before: float,
        cash_before: float,
        target_weights: Mapping[str, float],
        event_indexes: list[int],
        price_overrides: Mapping[str, float] | None = None,
    ) -> None:
        equity_after = self.mark_to_market_before_fill(
            portal,
            timestamp,
            price_overrides=price_overrides,
        )
        actual_weights = {
            symbol: position.market_value / equity_after if equity_after else 0.0
            for symbol, position in self.portfolio.positions.items()
        }
        events = [self.order_ledger[index] for index in event_indexes]
        reasons = sorted({str(item.get("reason") or "") for item in events if item.get("reason")})
        if reasons and all(reason in _PROTECTION_EXIT_REASONS for reason in reasons):
            record_type = "protection"
        elif "margin_liquidation" in reasons:
            record_type = "liquidation"
        else:
            record_type = "rebalance"
        turnover = sum(float(item.get("filledQuantity") or 0.0) * float(item.get("price") or 0.0) for item in events)
        counts = {name: sum(1 for item in events if item.get("status") == name) for name in ("filled", "partial", "deferred", "rejected")}
        self.rebalance_records.append({
            "time": _backtest_time_iso(timestamp),
            "recordType": record_type,
            "reasons": reasons,
            "targetWeights": dict(target_weights),
            "actualWeights": actual_weights,
            "cashBefore": cash_before,
            "cashAfter": float(self.portfolio.available_cash),
            "equityBefore": equity_before,
            "equityAfter": equity_after,
            "turnover": turnover / equity_before if equity_before else 0.0,
            "orderCount": len(events),
            **counts,
        })

    def process_protections(
        self,
        portal: MultiAssetDataPortal,
        timestamp: Any,
    ) -> list[ProtectionDecision]:
        candidates: list[tuple[str, str, str, float, ProtectionDecision, bool]] = []
        orders = list(self._deferred_protection_orders)
        pending_keys = set(self._deferred_protection_decisions)
        for order in orders:
            key = _position_key(order.symbol, order.position_side)
            fraction, decision, reported = self._deferred_protection_decisions[key]
            candidates.append((key, order.symbol, order.position_side, fraction, decision, reported))
        price_overrides: dict[str, float] = {}
        for position_key, state in list(self._protections.items()):
            if position_key in pending_keys:
                continue
            position = self.portfolio.positions.get(position_key)
            symbol = position.symbol if position is not None else str(state.symbol or "")
            bar = portal.bar_at(symbol, timestamp)
            if position is None or bar is None:
                if position is None:
                    self._protections.pop(position_key, None)
                continue
            state.entry_price = max(0.0, float(position.avg_cost) - position.protection_income)
            decision = self.protection_engine.evaluate_bar(
                state,
                timestamp=timestamp,
                open_price=bar["open"],
                high_price=bar["high"],
                low_price=bar["low"],
            )
            if decision is None:
                continue
            position_side = _normalize_position_side(position.position_side)
            exit_fraction = state.spec.exit_fraction_for(decision.reason)
            target_amount = position.amount * (1.0 - exit_fraction)
            candidates.append((position_key, symbol, position_side, exit_fraction, decision, False))
            orders.append(OrderIntent(
                symbol,
                "target_quantity",
                target_amount,
                decision.reason,
                signal_time=pd.Timestamp(timestamp),
                position_side=position_side,
                pending_direction=-1 if position.amount > 0 else 1,
            ))
            price_overrides[position_key] = decision.price

        if not orders:
            return []

        execution_start = len(self.executions)
        ledger_start = len(self.order_ledger)
        deferred = self.execute(
            orders,
            portal,
            timestamp,
            price_overrides=price_overrides,
        )
        self._deferred_protection_orders = deferred
        self._deferred_protection_decisions = {}
        deferred_keys = {_position_key(order.symbol, order.position_side) for order in deferred}
        executed = {
            (str(item.get("position_key") or ""), str(item.get("reason") or "")): item
            for item in self.executions[execution_start:]
        }
        attempted = self.order_ledger[ledger_start:]
        decisions: list[ProtectionDecision] = []
        for position_key, symbol, position_side, exit_fraction, decision, reported in candidates:
            fill = executed.get((position_key, decision.reason))
            if position_key in deferred_keys:
                self._deferred_protection_decisions[position_key] = (
                    exit_fraction, decision, reported or fill is not None,
                )
            if fill is None:
                target_already_met = any(
                    item.get("symbol") == symbol
                    and _normalize_position_side(item.get("positionSide")) == position_side
                    and item.get("reason") == decision.reason
                    and item.get("statusReason") == "target_already_met"
                    for item in attempted
                )
                if target_already_met:
                    state = self._protections.get(position_key)
                    if state is not None and exit_fraction < 1.0:
                        state.disabled_reasons.add(decision.reason)
                        if not state.has_active_protection:
                            self._protections.pop(position_key, None)
                    else:
                        self._protections.pop(position_key, None)
                continue
            state = self._protections.get(position_key)
            if state is not None and exit_fraction < 1.0:
                state.disabled_reasons.add(decision.reason)
                if not state.has_active_protection:
                    self._protections.pop(position_key, None)
            if reported:
                continue
            if position_key in pending_keys:
                decision = replace(
                    decision,
                    price=float(fill["reference_price"]),
                    timestamp=pd.Timestamp(timestamp),
                )
            decisions.append(decision)
            self.protection_events.append({
                "symbol": symbol,
                "side": decision.side,
                "reason": decision.reason,
                "triggerPrice": decision.trigger_price,
                "fillReferencePrice": decision.price,
                "exitFraction": exit_fraction,
                "time": _backtest_time_iso(decision.timestamp),
            })
        return decisions

    def mark_to_market(self, portal: MultiAssetDataPortal, timestamp: Any) -> float:
        total = float(self.portfolio.available_cash) + self.dividend_receivable
        for _, position in self.portfolio.positions.items():
            symbol = position.symbol
            price = portal.close_at(symbol, timestamp)
            if price is None:
                price = portal.current(symbol, "close", position.last_price)
            position.last_price = float(price or position.last_price or position.avg_cost)
            total += position.market_value
        self.portfolio.total_value = total
        return total

    def mark_to_market_before_fill(
        self,
        portal: MultiAssetDataPortal,
        timestamp: Any,
        *,
        price_overrides: Mapping[str, float] | None = None,
    ) -> float:
        """Value positions using only information available at the fill instant.

        Market orders execute at the current bar open, so a position with a
        bar at ``timestamp`` is marked at that open. Sparse instruments fall
        back to their last completed close through the portal's point-in-time
        visibility gate. Explicit execution prices cover intrabar protection
        fills and forced liquidations without exposing the bar close.
        """
        total = float(self.portfolio.available_cash) + self.dividend_receivable
        overrides = price_overrides or {}
        for position_key, position in self.portfolio.positions.items():
            raw_price = overrides.get(position_key)
            if raw_price is None:
                raw_price = overrides.get(position.symbol)
            try:
                price = float(raw_price) if raw_price is not None else None
            except (TypeError, ValueError):
                price = None
            if price is None or not math.isfinite(price) or price <= 0:
                price = portal.open_at(position.symbol, timestamp)
            if price is None or not math.isfinite(float(price)) or float(price) <= 0:
                price = portal.current(position.symbol, "close", position.last_price)
            position.last_price = float(price or position.last_price or position.avg_cost)
            total += position.market_value
        self.portfolio.total_value = total
        return total

    def record_equity(self, portal: MultiAssetDataPortal, timestamp: Any) -> None:
        value = self.mark_to_market(portal, timestamp)
        gross = sum(abs(item.market_value) for item in self.portfolio.positions.values())
        net = sum(item.market_value for item in self.portfolio.positions.values())
        snapshot = {
            "dividendReceivable": self.dividend_receivable,
            "time": _backtest_time_iso(timestamp),
            "value": round(value, 8),
            "cash": round(float(self.portfolio.available_cash), 8),
            "grossExposure": gross / value if value else 0.0,
            "netExposure": net / value if value else 0.0,
        }
        self.equity_curve.append(snapshot)
        self.holding_snapshots.append({
            **snapshot,
            "positions": {
                symbol: {
                    "quantity": position.amount,
                    "availableQuantity": position.available_amount,
                    "averageCost": position.avg_cost,
                    "lastPrice": position.last_price,
                    "marketValue": position.market_value,
                    "weight": position.market_value / value if value else 0.0,
                }
                for symbol, position in self.portfolio.positions.items()
            },
        })

    def _target_quantity(self, order: OrderIntent, current: Position, price: float, equity: float) -> float:
        notional_multiplier = self.leverage
        if order.kind == "quantity":
            return current.amount + order.value
        if order.kind == "value":
            return current.amount + order.value * notional_multiplier / price
        if order.kind == "target_quantity":
            return order.value
        if order.kind == "target_value":
            return order.value * notional_multiplier / price
        if order.kind == "target_percent":
            target_value = equity * order.value * notional_multiplier
            if target_value > 0:
                target_value /= (1.0 + self.slippage) * (1.0 + self.commission)
            return target_value / price
        raise StrategyV2ContractError(f"strategyV2.orderKindUnsupported:{order.kind}")

    def _gross_value(self, *, exclude: str = "") -> float:
        return sum(abs(item.market_value) for key, item in self.portfolio.positions.items() if key != exclude)

    def _record_closed_trade(
        self,
        *,
        execution: Mapping[str, Any],
        old_amount: float,
        old_cost: float,
        target_amount: float,
    ) -> None:
        symbol = str(execution.get("position_key") or execution["symbol"])
        delta = float(execution["quantity"]) * (1.0 if execution["side"] == "buy" else -1.0)
        closing_quantity = min(abs(old_amount), abs(delta)) if old_amount * delta < 0 else 0.0
        opening_quantity = max(0.0, abs(delta) - closing_quantity)
        total_quantity = max(abs(delta), 1e-12)
        fee = float(execution.get("commission") or 0.0)
        close_fee = fee * closing_quantity / total_quantity
        open_fee = fee - close_fee

        if closing_quantity > 1e-12:
            entry = self._entries.get(symbol) or {
                "time": execution["time"],
                "price": old_cost,
                "quantity": abs(old_amount),
                "commission": 0.0,
                "side": "long" if old_amount > 0 else "short",
            }
            entry_quantity = max(float(entry.get("quantity") or 0.0), closing_quantity)
            entry_fee = float(entry.get("commission") or 0.0) * closing_quantity / entry_quantity
            direction = 1.0 if old_amount > 0 else -1.0
            gross_profit = (
                float(execution["price"]) - float(entry.get("price") or old_cost)
            ) * closing_quantity * direction
            profit = gross_profit - entry_fee - close_fee
            account_entry_price = float(entry.get("price") or old_cost)
            account_entry_time = str(entry.get("time") or execution["time"])
            grid_match = self._consume_grid_entry(execution, closing_quantity, close_fee)
            trade = {
                "symbol": symbol,
                "side": str(entry.get("side") or ("long" if old_amount > 0 else "short")),
                "entry_time": account_entry_time,
                "exit_time": str(execution["time"]),
                "entry_price": account_entry_price,
                "exit_price": float(execution["price"]),
                "quantity": closing_quantity,
                "amount": closing_quantity,
                "profit": profit,
                "gross_profit": gross_profit,
                "entry_commission": entry_fee,
                "exit_commission": close_fee,
                "commission": entry_fee + close_fee,
                "balance": float(execution.get("balance") or 0.0),
                "close_reason": str(execution.get("reason") or "strategy"),
                "profit_basis": "account_average",
            }
            if grid_match is not None:
                trade.update({
                    "entry_time": grid_match["entry_time"],
                    "entry_price": grid_match["entry_price"],
                    "gross_profit": grid_match["gross_profit"],
                    "entry_commission": grid_match["entry_commission"],
                    "commission": grid_match["commission"],
                    "profit": grid_match["profit"],
                    "matched_entry_price": grid_match["entry_price"],
                    "grid_matched_profit": grid_match["profit"],
                    "grid_cell_index": grid_match["cell_index"],
                    "grid_cycle": grid_match["cycle"],
                    "profit_basis": "grid_cell",
                    "account_entry_time": account_entry_time,
                    "account_avg_entry_price": account_entry_price,
                    "account_gross_profit": gross_profit,
                    "account_realized_profit": profit,
                })
            self.closed_trades.append(trade)
            remaining = max(0.0, entry_quantity - closing_quantity)
            if remaining > 1e-12 and old_amount * target_amount >= 0:
                entry["quantity"] = remaining
                entry["commission"] = max(0.0, float(entry.get("commission") or 0.0) - entry_fee)
                self._entries[symbol] = entry
            else:
                self._entries.pop(symbol, None)

        if opening_quantity > 1e-12:
            opening_side = "long" if target_amount > 0 else "short"
            existing = self._entries.get(symbol)
            if existing and existing.get("side") == opening_side:
                previous_quantity = float(existing.get("quantity") or 0.0)
                combined_quantity = previous_quantity + opening_quantity
                existing["price"] = (
                    float(existing.get("price") or execution["price"]) * previous_quantity
                    + float(execution["price"]) * opening_quantity
                ) / combined_quantity
                existing["quantity"] = combined_quantity
                existing["commission"] = float(existing.get("commission") or 0.0) + open_fee
            else:
                self._entries[symbol] = {
                    "time": execution["time"],
                    "price": float(execution["price"]),
                    "quantity": opening_quantity,
                    "commission": open_fee,
                    "side": opening_side,
                }
            self._record_grid_entry(execution, opening_quantity, open_fee)

    @staticmethod
    def _grid_entry_key(
        position_key: str,
        identity: tuple[int, str, str, int],
    ) -> str:
        cell_index, position_side, _, cycle = identity
        return f"{position_key}|{cell_index}|{position_side}|{cycle}"

    def _record_grid_entry(
        self,
        execution: Mapping[str, Any],
        quantity: float,
        commission: float,
    ) -> None:
        identity = _grid_order_identity(execution.get("client_order_id"))
        if identity is None or identity[2] != "entry" or quantity <= 1e-12:
            return
        position_key = str(execution.get("position_key") or execution.get("symbol") or "")
        key = self._grid_entry_key(position_key, identity)
        current = self._grid_entries.get(key)
        if current is None:
            self._grid_entries[key] = {
                "cell_index": identity[0],
                "position_key": position_key,
                "position_side": identity[1],
                "cycle": identity[3],
                "entry_time": str(execution.get("time") or ""),
                "entry_price": float(execution.get("price") or 0.0),
                "quantity": float(quantity),
                "commission": float(commission),
            }
            return
        previous_quantity = float(current.get("quantity") or 0.0)
        combined_quantity = previous_quantity + float(quantity)
        if combined_quantity <= 1e-12:
            return
        current["entry_price"] = (
            float(current.get("entry_price") or 0.0) * previous_quantity
            + float(execution.get("price") or 0.0) * float(quantity)
        ) / combined_quantity
        current["quantity"] = combined_quantity
        current["commission"] = float(current.get("commission") or 0.0) + float(commission)

    def _consume_grid_entry(
        self,
        execution: Mapping[str, Any],
        closing_quantity: float,
        close_commission: float,
    ) -> dict[str, Any] | None:
        identity = _grid_order_identity(execution.get("client_order_id"))
        if identity is None or identity[2] != "exit" or closing_quantity <= 1e-12:
            return None
        position_key = str(execution.get("position_key") or execution.get("symbol") or "")
        key = self._grid_entry_key(position_key, identity)
        entry = self._grid_entries.get(key)
        available = float((entry or {}).get("quantity") or 0.0)
        if entry is None or available + 1e-10 < closing_quantity:
            return None

        entry_commission_total = float(entry.get("commission") or 0.0)
        entry_commission = entry_commission_total * closing_quantity / max(available, 1e-12)
        remaining = max(0.0, available - closing_quantity)
        if remaining <= 1e-12:
            self._grid_entries.pop(key, None)
        else:
            entry["quantity"] = remaining
            entry["commission"] = max(0.0, entry_commission_total - entry_commission)

        entry_price = float(entry.get("entry_price") or 0.0)
        exit_price = float(execution.get("price") or 0.0)
        direction = 1.0 if identity[1] == "long" else -1.0
        gross_profit = (exit_price - entry_price) * closing_quantity * direction
        commission = entry_commission + float(close_commission)
        return {
            "cell_index": identity[0],
            "cycle": identity[3],
            "entry_time": str(entry.get("entry_time") or execution.get("time") or ""),
            "entry_price": entry_price,
            "entry_commission": entry_commission,
            "commission": commission,
            "gross_profit": gross_profit,
            "profit": gross_profit - commission,
        }


class StrategyV2BacktestRunner:
    VERSION = "quantdinger-strategy-api-v2"
    PREFILL_VALUATION_POLICY = "explicit_fill_or_current_open_then_last_completed_close-v1"

    def __init__(
        self,
        *,
        code: str,
        frames: Mapping[str, pd.DataFrame],
        frequency_frames: Mapping[str, Mapping[str, pd.DataFrame]] | None = None,
        initial_capital: float,
        params: Mapping[str, Any] | None = None,
        leverage_enabled: bool = False,
        leverage: float = 1.0,
        commission: float = 0.0005,
        slippage: float = 0.0005,
        universe_resolver=None,
        instrument_rules: InstrumentRulesSnapshot | Mapping[str, InstrumentRules | Mapping[str, Any]] | None = None,
        custom_factor_resolver=None,
        discovery_snapshot: Mapping[str, Any] | None = None,
    ) -> None:
        self.program: CompiledStrategyV2 = compile_strategy_v2(
            code,
            discovery_snapshot=discovery_snapshot,
        )
        requested_leverage = max(1.0, float(leverage or 1.0)) if leverage_enabled else 1.0
        if requested_leverage > 1.0 and not self.program.manifest.leverage_allowed:
            raise StrategyV2ContractError("strategyV2.leverageNotAllowed")
        if requested_leverage > min(PLATFORM_MAX_LEVERAGE, self.program.manifest.max_leverage):
            raise StrategyV2ContractError("strategyV2.leverageExceedsStrategyLimit")
        self.portal = MultiAssetDataPortal(
            frames,
            frequency_frames=frequency_frames,
            driving_frequency=self.program.manifest.driving_frequency,
            universe_resolver=universe_resolver,
        )
        cash_markets = {market_of(key) for key, frame in self.portal.frames.items() if "equity_model" in frame}
        if len(cash_markets) > 1 or (cash_markets and any(market_of(key) not in cash_markets for key in self.portal.frames)):
            raise StrategyV2ContractError("strategyV2.equityMixedCurrencyUnsupported")
        if cash_markets and requested_leverage > 1:
            raise StrategyV2ContractError("strategyV2.equityBorrowUnsupported")
        self.broker = MultiAssetSimulationBroker(
            initial_capital=initial_capital,
            leverage=requested_leverage,
            commission=commission,
            slippage=slippage,
            instrument_rules=instrument_rules,
        )
        self.instrument_rules = instrument_rules
        runtime_params = dict(params or {})
        # Use the effective run leverage, independent of visual template defaults.
        runtime_params["_execution_leverage"] = self.broker.leverage
        runtime_params.setdefault("commission", self.broker.commission)
        runtime_params.setdefault("slippage", self.broker.slippage)
        self.context = StrategyRuntimeContext(
            portal=self.portal,
            portfolio=self.broker.portfolio,
            params=runtime_params,
            custom_factor_resolver=custom_factor_resolver,
        )
        self.logs: list[str] = []
        self._order_status_cursor = 0
        self._order_status_summaries: dict[str, dict[str, Any]] = {}
        self._bind_runtime_api()

    def run(self, *, start_date: Any = None, end_date: Any = None) -> dict[str, Any]:
        timestamps = self.portal.timestamps
        if start_date is not None:
            timestamps = timestamps[timestamps >= _utc_naive_timestamp(start_date)]
        if end_date is not None:
            timestamps = timestamps[timestamps <= _utc_naive_timestamp(end_date)]
        if timestamps.empty:
            raise StrategyV2ContractError("strategyV2.backtestRangeEmpty")

        local_daily = self.program.manifest.driving_frequency == "1d" and all(
            market_of(key) in ASIAN_EQUITY_MARKETS for key in self.portal.frames
        )
        session_key = next(iter(self.portal.frames)) if local_daily else None

        def schedule_clock(value):
            if session_key is None or value is None:
                return value
            return pd.Timestamp(session_date(session_key, value))

        previous: pd.Timestamp | None = None
        pending_orders: list[OrderIntent] = []
        for timestamp in timestamps:
            self.context.current_dt = pd.Timestamp(timestamp)
            self.context.previous_trading_date = previous
            if self.broker.bankrupt:
                self.portal.set_clock(timestamp, include_current=True)
                self.broker.record_equity(self.portal, timestamp)
                previous = pd.Timestamp(timestamp)
                continue
            self.portal.set_clock(timestamp, include_current=False)
            changed = self.broker.apply_equity_actions(self.portal, timestamp)
            if changed:
                for order in pending_orders:
                    if order.symbol in changed:
                        self.broker._append_order_event(self.broker._order_event(
                            "corporate_action", order, timestamp, "rejected", "corporate_action_requote_required"))
                pending_orders = [order for order in pending_orders if order.symbol not in changed]
                self.broker._deferred_protection_orders = [
                    order for order in self.broker._deferred_protection_orders if order.symbol not in changed]
                self.broker._deferred_protection_decisions = {
                    key: value for key, value in self.broker._deferred_protection_decisions.items()
                    if key.split("::", 1)[0] not in changed}
            if pending_orders:
                pending_orders = self.broker.execute(pending_orders, self.portal, timestamp)
                self._sync_order_statuses()

            self._invoke("before_trading_start", self.context, self.context.data)
            pending_orders = self._remove_cancelled_orders(pending_orders)
            opening_orders = self.context.flush_orders()
            for schedule in self.program.manifest.schedules:
                if self._schedule_due(
                    schedule,
                    schedule_clock(timestamp),
                    schedule_clock(previous),
                    self.program.manifest.driving_frequency,
                ):
                    self._invoke(schedule.callback, self.context, self.context.data)
                    pending_orders = self._remove_cancelled_orders(pending_orders)
                    opening_orders.extend(self.context.flush_orders())
            if self.program.manifest.strategy_type == "portfolio" and not self.program.manifest.schedules:
                self._invoke("on_rebalance", self.context, self.portal.panel())
                pending_orders = self._remove_cancelled_orders(pending_orders)
                opening_orders.extend(self.context.flush_orders())
            if opening_orders:
                pending_orders = _merge_pending(
                    pending_orders,
                    self.broker.execute(opening_orders, self.portal, timestamp),
                )
                self._sync_order_statuses()

            # Opening decisions must precede intrabar protection outcomes.
            # Include newly opened positions in this bar's protection pass.
            protection_decisions = self.broker.process_protections(self.portal, timestamp)
            self._sync_order_statuses()
            for decision in protection_decisions:
                self.context.set_last_exit_reason(decision.symbol, decision.reason)

            self.portal.set_clock(timestamp, include_current=True)
            if self.broker.liquidate_if_insolvent(self.portal, timestamp):
                pending_orders = []
                self.context.flush_orders()
                self.logs.extend(self.context.flush_logs())
                self.broker.record_equity(self.portal, timestamp)
                previous = pd.Timestamp(timestamp)
                continue
            self._invoke("handle_data", self.context, self.context.data)
            pending_orders = self._remove_cancelled_orders(pending_orders)
            pending_orders = _merge_pending(pending_orders, self.context.flush_orders())
            self._invoke("after_trading_end", self.context, self.context.data)
            pending_orders = self._remove_cancelled_orders(pending_orders)
            pending_orders = _merge_pending(pending_orders, self.context.flush_orders())
            self.logs.extend(self.context.flush_logs())
            self.broker.record_equity(self.portal, timestamp)
            previous = pd.Timestamp(timestamp)

        return self._result()

    def _remove_cancelled_orders(self, orders: list[OrderIntent]) -> list[OrderIntent]:
        cancelled = self.context.flush_cancelled_order_ids()
        if not cancelled:
            return orders
        self.broker.release_resting_order_references(cancelled)
        return [
            order
            for order in orders
            if str(order.client_order_id or "") not in cancelled
        ]

    def _sync_order_statuses(self) -> None:
        changed: dict[str, dict[str, Any]] = {}
        for event in self.broker.order_ledger[self._order_status_cursor:]:
            reference = str(event.get("clientOrderId") or "").strip()
            if not reference:
                continue
            current = self._order_status_summaries.setdefault(reference, {
                "client_order_id": reference,
                "status": "unknown",
                "filled_quantity": 0.0,
                "filled_notional": 0.0,
                "fee": 0.0,
                "reason": "",
            })
            quantity = max(0.0, float(event.get("filledQuantity") or 0.0))
            price = max(0.0, float(event.get("price") or 0.0))
            current["filled_quantity"] += quantity
            current["filled_notional"] += quantity * price
            current["fee"] += max(0.0, float(event.get("commission") or 0.0))
            current["status"] = str(event.get("status") or "unknown")
            current["reason"] = str(event.get("statusReason") or "")
            changed[reference] = current
        self._order_status_cursor = len(self.broker.order_ledger)
        self.context.update_order_statuses(changed)

    def _bind_runtime_api(self) -> None:
        ctx = self.context
        bindings = {
            "order": ctx.order,
            "order_value": ctx.order_value,
            "order_target": ctx.order_target,
            "order_target_value": ctx.order_target_value,
            "order_target_percent": ctx.order_target_percent,
            "set_default_protection": ctx.set_default_protection,
            "get_position": ctx.get_position,
            "get_positions": ctx.get_positions,
            "get_order_status": ctx.get_order_status,
            "cancel_order": ctx.cancel_order,
            "consume_last_exit_reason": ctx.consume_last_exit_reason,
            "get_history": ctx.get_history,
            "history": ctx.get_history,
            "get_index_stocks": ctx.get_index_stocks,
            "get_universe_stocks": ctx.get_universe_stocks,
            "indicator": ctx.indicator,
            "factor": ctx.factor,
            "get_factors": ctx.get_factors,
            "get_fundamentals": ctx.get_fundamentals,
            "is_trade": ctx.is_trade,
            "run_daily": lambda *args, **kwargs: None,
            "run_weekly": lambda *args, **kwargs: None,
            "run_monthly": lambda *args, **kwargs: None,
            "log": ctx.logger,
        }
        self.program.namespace.update(bindings)

    def _invoke(self, handler_name: str, *args: Any) -> Any:
        handler = self.program.handler(handler_name)
        if not callable(handler):
            return None
        try:
            return self.context.invoke_handler(handler_name, handler, args)
        except StrategyV2ContractError:
            raise
        except Exception as exc:
            raise StrategyV2ContractError(f"strategyV2.runtimeFailed:{handler_name}:{exc}") from exc

    @staticmethod
    def _schedule_due(
        schedule,
        current: pd.Timestamp,
        previous: pd.Timestamp | None,
        bar_frequency: str = "1d",
    ) -> bool:
        current = pd.Timestamp(current)
        previous = pd.Timestamp(previous) if previous is not None else None
        if schedule.frequency not in {"daily", "weekly", "monthly"}:
            return False

        occurrence = StrategyV2BacktestRunner._schedule_occurrence
        scheduled_at = occurrence(schedule, current, bar_frequency)
        if current < scheduled_at:
            if previous is None or schedule.frequency == "daily":
                return False
            # The target day of the previous period may have had no bar
            # (weekend, holiday).  Catch it up on the first bar after it, as
            # already happens when the gap stays inside one period.
            if schedule.frequency == "weekly":
                scheduled_at = occurrence(schedule, current - pd.DateOffset(days=7), bar_frequency)
            else:
                scheduled_at = occurrence(
                    schedule,
                    current.replace(day=1) - pd.DateOffset(days=1),
                    bar_frequency,
                )
            return previous < scheduled_at <= current
        if previous is None:
            return True
        if schedule.frequency == "daily" and not _is_intraday_frequency(bar_frequency):
            return current.date() != previous.date()
        return previous < scheduled_at <= current

    @staticmethod
    def _schedule_occurrence(
        schedule,
        anchor: pd.Timestamp,
        bar_frequency: str = "1d",
    ) -> pd.Timestamp:
        anchor = pd.Timestamp(anchor)
        timezone = anchor.tz
        local_anchor = anchor.tz_localize(None) if timezone is not None else anchor
        scheduled_date = local_anchor.normalize()
        if schedule.frequency == "weekly":
            target_weekday = max(1, min(7, int(schedule.weekday or 1))) - 1
            scheduled_date += pd.Timedelta(days=target_weekday - local_anchor.weekday())
        elif schedule.frequency == "monthly":
            target_day = max(1, int(schedule.monthday or 1))
            last_day = calendar.monthrange(local_anchor.year, local_anchor.month)[1]
            scheduled_date = pd.Timestamp(
                year=local_anchor.year,
                month=local_anchor.month,
                day=min(target_day, last_day),
            )
        if _is_intraday_frequency(bar_frequency) and schedule.time:
            scheduled_date += _parse_schedule_time(schedule.time)
        if timezone is not None:
            scheduled_date = scheduled_date.tz_localize(
                timezone,
                ambiguous=False,
                nonexistent="shift_forward",
            )
        return scheduled_date

    def _result(self) -> dict[str, Any]:
        initial = float(self.broker.portfolio.starting_cash)
        final = float(self.broker.portfolio.total_value)
        total_return = (final / initial - 1.0) * 100.0 if initial else 0.0
        equity_curve: list[dict[str, Any]] = []
        peak = initial
        peak_time = str(self.broker.equity_curve[0].get("time") or "") if self.broker.equity_curve else ""
        max_drawdown = 0.0
        max_drawdown_peak = initial
        max_drawdown_trough = initial
        max_drawdown_peak_time = ""
        max_drawdown_trough_time = ""
        for item in self.broker.equity_curve:
            value = float(item["value"])
            item_time = str(item.get("time") or "")
            if peak <= 0 or value > peak:
                peak = value
                peak_time = item_time
            drawdown = (value / peak - 1.0) * 100.0 if peak > 0 else 0.0
            equity_curve.append({**item, "drawdown": drawdown})
            if drawdown < max_drawdown:
                max_drawdown = drawdown
                max_drawdown_peak = peak
                max_drawdown_trough = value
                max_drawdown_peak_time = peak_time
                max_drawdown_trough_time = item_time
        values = [float(item["value"]) for item in equity_curve]
        closed_trades = list(self.broker.closed_trades)
        executions = list(self.broker.executions)
        profits = [float(item.get("profit") or 0.0) for item in closed_trades]
        account_realized_profits = [
            float(
                item.get("account_realized_profit")
                if item.get("account_realized_profit") is not None
                else item.get("profit") or 0.0
            )
            for item in closed_trades
        ]
        grid_matched_profits = [
            float(item.get("grid_matched_profit") or 0.0)
            for item in closed_trades
            if item.get("profit_basis") == "grid_cell"
        ]
        wins = [value for value in profits if value > 0]
        losses = [value for value in profits if value < 0]
        returns = pd.Series(values, dtype="float64").pct_change().dropna() if values else pd.Series(dtype="float64")
        volatility = float(returns.std(ddof=0)) if not returns.empty else 0.0
        periods_per_year = _periods_per_year(
            self.program.manifest.driving_frequency,
            self.program.manifest.markets,
        )
        sharpe_ratio = float(returns.mean() / volatility * math.sqrt(periods_per_year)) if volatility > 0 else 0.0
        annualized_volatility = volatility * math.sqrt(periods_per_year) * 100.0
        elapsed_days = 0.0
        if len(self.broker.equity_curve) > 1:
            first_time = pd.Timestamp(self.broker.equity_curve[0]["time"])
            last_time = pd.Timestamp(self.broker.equity_curve[-1]["time"])
            elapsed_days = max(0.0, (last_time - first_time).total_seconds() / 86400.0)
        annualized_return = 0.0
        annualized_return_available = elapsed_days >= 1.0 and initial > 0
        annualized_return_capped = False
        if annualized_return_available:
            annualized_return = (
                -100.0
                if final <= 0
                else math.expm1(
                    min(
                        math.log(max(final / initial, 1e-300)) * (365.25 / elapsed_days),
                        math.log(10_001.0),
                    )
                )
                * 100.0
            )
            annualized_return_capped = final > initial and annualized_return >= 1_000_000.0 - 1e-6
        win_rate = len(wins) / len(profits) * 100.0 if profits else 0.0
        average_win = sum(wins) / len(wins) if wins else 0.0
        average_loss = abs(sum(losses) / len(losses)) if losses else 0.0
        profit_loss_ratio = average_win / average_loss if average_loss > 0 else 0.0
        gross_profit = sum(wins)
        gross_loss = abs(sum(losses))
        profit_factor = gross_profit / gross_loss if gross_loss > 0 else (gross_profit if gross_profit > 0 else 0.0)
        average_profit = sum(profits) / len(profits) if profits else 0.0
        downside_metrics = calculate_downside_risk(returns, periods_per_year=periods_per_year)
        drawdown_details = calculate_drawdown_recovery(equity_curve, initial)
        calmar_ratio = calculate_calmar_ratio(
            annualized_return,
            max_drawdown,
            available=annualized_return_available,
        )
        tail_risk = calculate_tail_risk(returns)
        omega_ratio = calculate_omega_ratio(returns)
        attribution = self._attribution(initial)
        ledger_occurrences = sum(
            max(1, int(item.get("occurrenceCount") or 1))
            for item in self.broker.order_ledger
        )
        rules_snapshot = (
            self.instrument_rules.metadata()
            if isinstance(self.instrument_rules, InstrumentRulesSnapshot)
            else None
        )
        return {
            "initialCapital": initial,
            "corporateActions": list(self.broker.corporate_actions),
            "dividendReceivable": self.broker.dividend_receivable,
            "instrumentRulesSnapshot": rules_snapshot,
            "totalReturn": total_return,
            "total_return": total_return,
            "finalEquity": final,
            "maxDrawdown": max_drawdown,
            "maxDrawdownPeakEquity": max_drawdown_peak,
            "maxDrawdownTroughEquity": max_drawdown_trough,
            "maxDrawdownPeakTime": max_drawdown_peak_time,
            "maxDrawdownTroughTime": max_drawdown_trough_time,
            "totalTrades": len(closed_trades),
            "totalExecutions": len(executions),
            "sampleCount": len(equity_curve),
            "equityCurve": equity_curve,
            "holdingSnapshots": list(self.broker.holding_snapshots),
            "rebalanceRecords": list(self.broker.rebalance_records),
            "orderLedger": list(self.broker.order_ledger),
            "orderLedgerStats": {
                "storedEvents": len(self.broker.order_ledger),
                "eventOccurrences": ledger_occurrences,
                "compactedOccurrences": max(
                    0,
                    ledger_occurrences - len(self.broker.order_ledger),
                ),
            },
            "trades": closed_trades,
            "closedTrades": closed_trades,
            "rawTrades": executions,
            "executions": executions,
            "winRate": win_rate,
            "winningTrades": len(wins),
            "losingTrades": len(losses),
            "grossProfit": gross_profit,
            "grossLoss": gross_loss,
            "avgWin": average_win,
            "avgLoss": -average_loss if losses else 0.0,
            "profitFactor": profit_factor,
            "profitLossRatio": profit_loss_ratio,
            "bestTrade": max(profits) if profits else 0.0,
            "worstTrade": min(profits) if profits else 0.0,
            "avgTrade": average_profit,
            "averageProfit": average_profit,
            "accountRealizedProfit": sum(account_realized_profits),
            "gridMatchedProfit": sum(grid_matched_profits),
            "gridMatchedTradeCount": len(grid_matched_profits),
            "tradeProfitBasis": (
                "grid_cell_when_available"
                if grid_matched_profits
                else "account_average"
            ),
            "totalProfit": final - initial,
            "sharpeRatio": sharpe_ratio,
            "sortinoRatio": downside_metrics["sortinoRatio"],
            "calmarRatio": calmar_ratio,
            "omegaRatio": omega_ratio,
            "tailRiskStatus": tail_risk["status"],
            "tailRiskObservations": tail_risk["observations"],
            "tailRiskUnit": tail_risk["unit"],
            "valueAtRisk95": tail_risk["valueAtRisk95"],
            "valueAtRisk99": tail_risk["valueAtRisk99"],
            "valueAtRisk95Status": tail_risk["valueAtRisk95Status"],
            "valueAtRisk99Status": tail_risk["valueAtRisk99Status"],
            "cvar95": tail_risk["cvar95"],
            "cvar99": tail_risk["cvar99"],
            "parametricVaR95": tail_risk["parametricVaR95"],
            "parametricVaR99": tail_risk["parametricVaR99"],
            "tailRatio": tail_risk["tailRatio"],
            "skewness": tail_risk["skewness"],
            "kurtosis": tail_risk["kurtosis"],
            "downsideDeviation": downside_metrics["downsideDeviation"],
            "annualizedDownsideDeviation": downside_metrics["annualizedDownsideDeviation"],
            "maxDrawdownDurationDays": drawdown_details["maxDrawdownDurationDays"],
            "maxDrawdownRecoveryTime": drawdown_details["maxDrawdownRecoveryTime"],
            "maxDrawdownRecoveryDays": drawdown_details["maxDrawdownRecoveryDays"],
            "maxDrawdownRecovered": drawdown_details["maxDrawdownRecovered"],
            "recoveryFactor": drawdown_details["recoveryFactor"],
            "annualizedReturn": annualized_return,
            "annualizedReturnAvailable": annualized_return_available,
            "annualizedReturnCapped": annualized_return_capped,
            "annualizedVolatility": annualized_volatility,
            "periodsPerYear": periods_per_year,
            "totalCommission": sum(float(item.get("commission") or 0.0) for item in executions),
            "positions": {
                key: {
                    "amount": value.amount,
                    "avgCost": value.avg_cost,
                    "lastPrice": value.last_price,
                    "marketValue": value.market_value,
                }
                for key, value in self.broker.portfolio.positions.items()
            },
            "protectionEvents": list(self.broker.protection_events),
            "liquidated": self.broker.bankrupt,
            "liquidationEvents": list(self.broker.liquidation_events),
            "liquidationAdjustment": self.broker.liquidation_adjustment,
            "attribution": attribution,
            "logs": list(self.logs),
            "manifest": self.program.manifest.metadata(),
            "engine": {
                "version": self.VERSION,
                "preFillValuationPolicy": self.PREFILL_VALUATION_POLICY,
            },
            "audit": self._reconcile(),
        }

    def _attribution(self, initial: float) -> dict[str, Any]:
        commission_by_symbol: dict[str, float] = {}
        realized_by_symbol: dict[str, float] = {}
        for execution in self.broker.executions:
            symbol = str(execution.get("position_key") or execution.get("symbol") or "")
            commission_by_symbol[symbol] = commission_by_symbol.get(symbol, 0.0) + float(execution.get("commission") or 0.0)
        for trade in self.broker.closed_trades:
            symbol = str(trade.get("symbol") or "")
            account_profit = (
                trade.get("account_realized_profit")
                if trade.get("account_realized_profit") is not None
                else trade.get("profit")
            )
            realized_by_symbol[symbol] = (
                realized_by_symbol.get(symbol, 0.0) + float(account_profit or 0.0)
            )
        rows = []
        dividend_by_symbol: dict[str, float] = {}
        for action in self.broker.corporate_actions:
            if action["kind"] == "ex_date":
                key = action["position_key"]
                dividend_by_symbol[key] = dividend_by_symbol.get(key, 0.0) + action["receivable_delta"]
        for symbol in sorted(set(commission_by_symbol) | set(realized_by_symbol) | set(self.broker.portfolio.positions)):
            position = self.broker.portfolio.positions.get(symbol)
            unrealized = 0.0
            if position is not None:
                unrealized = (position.last_price - position.avg_cost) * position.amount
            realized = realized_by_symbol.get(symbol, 0.0)
            fee = commission_by_symbol.get(symbol, 0.0)
            open_fees = float((self.broker._entries.get(symbol) or {}).get("commission") or 0)
            rows.append({
                "symbol": symbol,
                "industry": "Unclassified",
                "realizedProfit": realized,
                "unrealizedProfit": unrealized,
                "dividendIncome": dividend_by_symbol.get(symbol, 0.0),
                "openPositionFees": open_fees,
                "commission": fee,
                "netContribution": (realized + unrealized + dividend_by_symbol.get(symbol, 0.0) - open_fees) / initial if initial else 0.0,
            })
        statuses = {
            name: sum(
                max(1, int(item.get("occurrenceCount") or 1))
                for item in self.broker.order_ledger
                if item.get("status") == name
            )
            for name in ("filled", "partial", "deferred", "rejected")
        }
        total_commission = sum(commission_by_symbol.values())
        return {
            "symbols": rows,
            "industries": [{
                "industry": "Unclassified",
                "netContribution": sum(float(item["netContribution"]) for item in rows),
                "commission": total_commission,
            }],
            "feeDrag": total_commission / initial if initial else 0.0,
            "orderStatus": statuses,
        }

    def _reconcile(self) -> dict[str, Any]:
        initial = float(self.broker.portfolio.starting_cash)
        cash = initial
        quantities: dict[str, float] = {}
        fee_mismatches: list[int] = []
        fill_mismatches: list[int] = []
        timing_mismatches: list[int] = []
        receivable = 0.0
        actions_by_index: dict[int, list[dict[str, Any]]] = {}
        for action in self.broker.corporate_actions:
            actions_by_index.setdefault(action["execution_index"], []).append(action)
        for index, execution in enumerate(self.broker.executions):
            for action in actions_by_index.pop(index, []):
                cash += action["cash_delta"]
                receivable += action["receivable_delta"]
                if action["kind"] == "ex_date":
                    key = action["position_key"]
                    quantities[key] = quantities.get(key, 0.0) * action["split_ratio"]
            side = str(execution.get("side") or "")
            quantity = float(execution.get("quantity") or 0.0)
            notional = float(execution.get("notional") or 0.0)
            fee = float(execution.get("commission") or 0.0)
            expected_fee = notional * self.broker.commission
            if execution.get("equity_model"):
                expected_fee = sum(equity_fees(
                    execution["symbol"], quantity if side == "buy" else -quantity,
                    execution["price"], execution["time"], self.broker.commission,
                    stamp_exempt=execution.get("stamp_exempt", False),
                ).values())
            if abs(fee - expected_fee) > max(1e-8, abs(expected_fee) * 1e-9):
                fee_mismatches.append(index)
            signed_quantity = quantity if side == "buy" else -quantity
            cash -= signed_quantity * float(execution.get("price") or 0.0) + fee
            symbol = str(execution.get("position_key") or execution.get("symbol") or "")
            quantities[symbol] = quantities.get(symbol, 0.0) + signed_quantity

            reference_price = float(execution.get("reference_price") or 0.0)
            fill_reference = str(execution.get("fill_reference") or "bar_open")
            if fill_reference == "limit":
                expected_price = float(execution.get("limit_price") or 0.0)
            elif fill_reference == "gap_open":
                expected_price = reference_price
            else:
                expected_price = reference_price * (
                    1.0 + self.broker.slippage if side == "buy" else 1.0 - self.broker.slippage
                )
            actual_price = float(execution.get("price") or 0.0)
            if reference_price <= 0 or abs(actual_price - expected_price) > max(1e-8, abs(expected_price) * 1e-9):
                fill_mismatches.append(index)
            signal_time = pd.Timestamp(execution.get("signal_time"))
            fill_time = pd.Timestamp(execution.get("time"))
            outside_session = (
                execution.get("equity_model") and frequency_seconds(self.portal.driving_frequency) < 86400
                and not is_equity_market_open(market_of(execution["symbol"]), fill_time.to_pydatetime())
            )
            if fill_time < signal_time or outside_session:
                timing_mismatches.append(index)

        for actions in actions_by_index.values():
            for action in actions:
                cash += action["cash_delta"]
                receivable += action["receivable_delta"]
                if action["kind"] == "ex_date":
                    key = action["position_key"]
                    quantities[key] = quantities.get(key, 0.0) * action["split_ratio"]
        position_mismatches = []
        for symbol in sorted(set(quantities) | set(self.broker.portfolio.positions)):
            actual = float((self.broker.portfolio.positions.get(symbol) or Position(symbol)).amount)
            if abs(quantities.get(symbol, 0.0) - actual) > 1e-8:
                position_mismatches.append(symbol)
        cash_before_liquidation_adjustment = cash
        cash += self.broker.liquidation_adjustment
        ledger_equity = cash + receivable + sum(position.market_value for position in self.broker.portfolio.positions.values())
        final_equity = float(self.broker.portfolio.total_value)
        equity_difference = ledger_equity - final_equity
        passed = not (
            fee_mismatches
            or fill_mismatches
            or timing_mismatches
            or position_mismatches
        ) and abs(equity_difference) <= 1e-6
        return {
            "passed": passed,
            "scope": ["fees", "fill_prices", "fill_timing", "positions", "cash", "final_equity"],
            "executionCount": len(self.broker.executions),
            "closedTradeCount": len(self.broker.closed_trades),
            "cashLedger": cash,
            "dividendReceivable": receivable,
            "cashLedgerBeforeLiquidationAdjustment": cash_before_liquidation_adjustment,
            "liquidationAdjustment": self.broker.liquidation_adjustment,
            "ledgerEquity": ledger_equity,
            "reportedEquity": final_equity,
            "equityDifference": equity_difference,
            "feeMismatchIndexes": fee_mismatches,
            "fillMismatchIndexes": fill_mismatches,
            "timingMismatchIndexes": timing_mismatches,
            "positionMismatchSymbols": position_mismatches,
        }


class LiveRiskSession:
    """Ledger-bound protection and deployment limits. Never loads strategy code or bars."""

    def __init__(self, *, initial_capital, deployment_risk=None, portal=None, params=None):
        self.portal = portal
        self.portfolio = PortfolioState(initial_capital, initial_capital, total_value=initial_capital)
        runtime_params = dict(params or {})
        if deployment_risk is not None:
            runtime_params["_deployment_equity_risk_managed"] = True
        self.context = StrategyRuntimeContext(
            portal=self.portal,
            portfolio=self.portfolio,
            params=runtime_params,
        )
        self.context.live_order_cancellation = True
        self.protection_engine = ProtectionEngine()
        self.protection_specs: dict[str, ProtectionSpec] = {}
        self.protection_states: dict[str, ProtectionState] = {}
        self._bound_protections: dict[str, ProtectionState] = {}
        self._protection_exit_pending: set[str] = set()
        self._protection_exit_targets: dict[str, float] = {}
        self._protection_exit_reasons: dict[str, str] = {}
        self._protection_exit_orders: dict[str, dict[str, Any]] = {}
        self.deployment_risk = dict(deployment_risk or {})
        self._deployment_equity_exit_pending = False
        self._deployment_equity_stop_reason = ""

    def session_snapshot(self):
        return {"protection": self.protection_snapshot()}

    def evaluate_equity_risk(self, *, timestamp=None):
        return self._evaluate_deployment_equity_risk(timestamp=timestamp)

    def _restore_bound_protections(self) -> None:
        # Keep references only for the last synchronized ledger. Mutations like
        # a new trailing peak or disabled exit reason are visible immediately.
        for key, state in self._bound_protections.items():
            position = self.portfolio.positions.get(key)
            if position is None or abs(position.amount) <= 1e-12:
                continue
            if (position.amount > 0) != (state.side == "long"):
                continue
            current = self.protection_states.setdefault(key, state)
            self.protection_specs.setdefault(key, current.spec)

    def synchronize_positions(
        self,
        positions: Mapping[str, Mapping[str, Any]],
        *,
        observed_at: object = None,
        available_cash: float | None = None,
        total_value: float | None = None,
    ) -> None:
        synced: dict[str, Position] = {}
        for raw_symbol, raw in positions.items():
            source_key = str(raw_symbol or "")
            source_symbol, separator, suffix = source_key.rpartition("::")
            suffix_side = _normalize_position_side(suffix) if separator else ""
            resolve_symbol = source_symbol if suffix_side else source_key
            try:
                symbol = self.portal.resolve_key(resolve_symbol) if self.portal is not None else resolve_symbol
            except Exception:
                symbol = str(resolve_symbol)
            amount = float(raw.get("amount") or 0.0)
            side = str(raw.get("side") or "long").strip().lower()
            if side == "short" and amount > 0:
                amount = -amount
            position_side = (
                suffix_side
                or _normalize_position_side(raw.get("position_side"))
            )
            key = _position_key(symbol, position_side)
            synced[key] = Position(
                symbol=symbol,
                amount=amount,
                avg_cost=float(raw.get("avg_cost") or 0.0),
                last_price=float(raw.get("last_price") or 0.0),
                position_side=position_side,
            )
        self.portfolio.positions = synced
        self._restore_bound_protections()
        # A filled leg owns its protection. An unfilled entry can have a spec
        # but no state yet, so do not drop unbound specs on a flat poll.
        for key, state in list(self.protection_states.items()):
            position = synced.get(key)
            flat = position is None or abs(position.amount) <= 1e-12
            if flat or (position.amount > 0) != (state.side == "long"):
                self.protection_states.pop(key)
                self.protection_specs.pop(key, None)
                self._protection_exit_pending.discard(key)
                self._protection_exit_orders.pop(key, None)
                self._protection_exit_targets.pop(key, None)
                self._protection_exit_reasons.pop(key, None)
        for symbol, position in synced.items():
            spec = self.protection_specs.get(symbol)
            if spec is None or abs(position.amount) <= 1e-12 or position.avg_cost <= 0:
                continue
            side = "long" if position.amount > 0 else "short"
            state = self.protection_states.get(symbol)
            if state is None or state.side != side:
                self.protection_states[symbol] = ProtectionState.open(
                    symbol=symbol,
                    side=side,
                    entry_price=position.avg_cost,
                    spec=spec,
                    opened_at=observed_at or self.context.current_dt or pd.Timestamp.now(tz="UTC"),
                )
            else:
                new_average = float(position.avg_cost)
                if (
                    symbol not in self._protection_exit_pending
                    and abs(new_average - state.entry_price)
                    > max(1e-12, abs(state.entry_price) * 1e-10)
                ):
                    state.apply_scale_in(
                        entry_price=new_average,
                        fill_price=float(position.last_price or new_average),
                        spec=spec,
                        scaled_at=observed_at or self.context.current_dt,
                    )
        for symbol in list(self._protection_exit_pending):
            position = synced.get(symbol)
            target = self._protection_exit_targets.get(symbol, 0.0)
            tracked = self._protection_exit_orders.get(symbol, {})
            status = self.context.get_order_status(tracked.get("client_order_id"))
            terminal = str(status.get("status") or "").lower()
            filled = max(0.0, float(status.get("filled_quantity") or 0.0))
            start_amount = float(tracked.get("start_amount") or 0.0)
            reconciled = position is None or (
                position.amount * start_amount >= 0
                and abs(position.amount) <= max(0.0, abs(start_amount) - filled) + 1e-12
            )
            reached = position is None or (
                position.amount * target >= 0
                and abs(position.amount) <= abs(target) + 1e-12
            )
            # A completed partial exit may be rounded down to the venue lot.
            # Require both terminal fill evidence and the matching ledger move;
            # a submitted/partially filled order must never unlock the leg.
            reached = reached or (
                target != 0 and terminal == "filled" and filled > 0 and reconciled
            )
            if reached:
                self._protection_exit_pending.discard(symbol)
                self._protection_exit_targets.pop(symbol, None)
                self._protection_exit_reasons.pop(symbol, None)
                self._protection_exit_orders.pop(symbol, None)
                state = self.protection_states.get(symbol)
                if position is not None and state is not None and position.avg_cost > 0:
                    state.entry_price = float(position.avg_cost)
                if (
                    position is None
                    or abs(position.amount) <= 1e-12
                    or state is None
                    or not state.has_active_protection
                ):
                    self.protection_specs.pop(symbol, None)
                    self.protection_states.pop(symbol, None)
            elif tracked and terminal in {"filled", "rejected", "failed", "cancelled", "canceled", "expired"}:
                if filled == 0 or reconciled:
                    self.release_protection_exit(position.symbol, position_side=position.position_side)
        self._bound_protections = self.protection_states.copy()
        if available_cash is not None:
            self.portfolio.available_cash = float(available_cash)
        if total_value is not None:
            self.portfolio.total_value = float(total_value)

    def evaluate_protections(
        self,
        prices: Mapping[str, float],
        *,
        timestamp: object = None,
    ) -> list[OrderIntent]:
        ts = pd.Timestamp(timestamp or pd.Timestamp.now(tz="UTC"))
        exits: list[OrderIntent] = []
        self._restore_bound_protections()
        for position_key, state in list(self.protection_states.items()):
            # A protection exit is dispatched asynchronously.  Do not enqueue
            # another close on every risk tick while the first one is still
            # pending; queued spot closes could otherwise consume unrelated
            # wallet inventory after the strategy-owned position is flat.
            if position_key in self._protection_exit_pending:
                continue
            position = self.portfolio.positions.get(position_key)
            if position is None or abs(position.amount) <= 1e-12:
                continue
            price = prices.get(position.symbol)
            if price is None:
                price = prices.get(position_key)
            if price is None:
                continue
            decision = self.protection_engine.evaluate_price(
                state,
                timestamp=ts,
                price=float(price or 0.0),
            )
            if decision is None:
                continue
            target_amount = position.amount * (
                1.0 - state.spec.exit_fraction_for(decision.reason)
            )
            if self._protection_exit_reasons.get(position_key) == decision.reason:
                target_amount = self._protection_exit_targets.get(position_key, target_amount)
            self.context._order_sequence += 1
            reference = f"protection-v2:{ts.isoformat()}:{self.context._order_sequence}"
            self.context.update_order_statuses({reference: {
                "client_order_id": reference, "status": "queued", "filled_quantity": 0.0,
            }})
            exits.append(OrderIntent(
                position.symbol,
                "target_quantity",
                target_amount,
                decision.reason,
                position_side=position.position_side,
                client_order_id=reference,
            ))
            self.context.set_last_exit_reason(position_key, decision.reason)
            self.context.set_last_exit_reason(position.symbol, decision.reason)
            self._protection_exit_pending.add(position_key)
            self._protection_exit_targets[position_key] = target_amount
            self._protection_exit_reasons[position_key] = decision.reason
            self._protection_exit_orders[position_key] = {
                "client_order_id": reference, "start_amount": position.amount,
            }
            state.disabled_reasons.add(decision.reason)
        return exits

    def _evaluate_deployment_equity_risk(
        self,
        *,
        timestamp: object = None,
    ) -> tuple[list[OrderIntent], list[str], str]:
        if self._deployment_equity_exit_pending:
            return [], [], self._deployment_equity_stop_reason
        try:
            take_profit = max(0.0, float(
                self.deployment_risk.get("equity_take_profit_pct") or 0.0
            ))
            stop_loss = max(0.0, float(
                self.deployment_risk.get("equity_stop_loss_pct") or 0.0
            ))
        except (TypeError, ValueError):
            return [], [], ""
        starting_equity = float(self.portfolio.starting_cash or 0.0)
        current_equity = float(self.portfolio.total_value or 0.0)
        if starting_equity <= 0 or not math.isfinite(current_equity):
            return [], [], ""
        total_return = current_equity / starting_equity - 1.0
        reason = ""
        if stop_loss > 0 and total_return <= -stop_loss:
            reason = "strategy_equity_stop_loss"
        elif take_profit > 0 and total_return >= take_profit:
            reason = "strategy_equity_take_profit"
        if not reason:
            return [], [], ""

        terminal_statuses = {
            "filled", "cancelled", "canceled", "rejected", "expired", "failed",
        }
        for reference in self.context.order_references():
            status = str(
                self.context.get_order_status(reference).get("status") or ""
            ).strip().lower()
            if status not in terminal_statuses:
                self.context.cancel_order(reference)

        self.context.current_dt = pd.Timestamp(timestamp or pd.Timestamp.now(tz="UTC"))
        orders: list[OrderIntent] = []
        for position_key, position in self.portfolio.positions.items():
            if abs(float(position.amount or 0.0)) <= 1e-12:
                continue
            orders.append(OrderIntent(
                position.symbol,
                "target_quantity",
                0.0,
                reason,
                position_side=position.position_side,
            ))
            self.context.set_last_exit_reason(position_key, reason)
            self.context.set_last_exit_reason(position.symbol, reason)
        self._deployment_equity_exit_pending = True
        self._deployment_equity_stop_reason = reason
        return orders, [], reason

    def release_equity_risk_exit(self) -> None:
        """Re-arm an equity exit after its async submission failed."""
        self._deployment_equity_exit_pending = False
        self._deployment_equity_stop_reason = ""

    def pending_protection_exit_symbols(self) -> set[str]:
        """Return symbols whose protection close has already been dispatched."""
        return set(self._protection_exit_pending)

    def release_protection_exit(
        self,
        symbol: object,
        *,
        position_side: object = "",
    ) -> None:
        """Allow a protection close to be retried after submission was rejected."""
        position_key = _position_key(symbol, position_side)
        self._protection_exit_pending.discard(position_key)
        self._protection_exit_orders.pop(position_key, None)
        # Retain the original target across cancellations and partial fills.
        reason = self._protection_exit_reasons.get(position_key, "")
        state = self.protection_states.get(position_key)
        if state is not None and reason:
            state.disabled_reasons.discard(reason)

    def protection_snapshot(self) -> dict[str, Any]:
        return {
            "specs": {symbol: spec.metadata() for symbol, spec in self.protection_specs.items()},
            "states": {symbol: state.metadata() for symbol, state in self.protection_states.items()},
            "exitPending": sorted(self._protection_exit_pending),
            "exitTargets": dict(self._protection_exit_targets),
            "exitReasons": dict(self._protection_exit_reasons),
            "exitOrders": {key: dict(value) for key, value in self._protection_exit_orders.items()},
        }

    def restore_protection_snapshot(self, values: Mapping[str, Any] | None) -> None:
        raw = values or {}
        specs: dict[str, ProtectionSpec] = {}
        for symbol, item in (raw.get("specs") or {}).items():
            spec = ProtectionSpec.from_value(item)
            if spec is not None:
                specs[str(symbol)] = spec
        states: dict[str, ProtectionState] = {}
        for symbol, item in (raw.get("states") or {}).items():
            if not isinstance(item, Mapping):
                continue
            state = ProtectionState.from_metadata(item)
            if state is not None:
                states[str(symbol)] = state
                specs.setdefault(str(symbol), state.spec)
        self.protection_specs = specs
        self.protection_states = states
        self._bound_protections = states.copy()
        # Older snapshots treated every zero-target strategy order as a
        # protection exit.  A rejected ordinary close could therefore leave an
        # orphaned latch that suppressed all future orders for the symbol, even
        # after a runtime restart.  A genuine protection exit always has both a
        # persisted spec and state, so discard legacy latches that do not.
        self._protection_exit_pending = {
            str(item)
            for item in (raw.get("exitPending") or [])
            if str(item) in specs and str(item) in states
        }
        self._protection_exit_targets = {}
        for symbol, target in dict(raw.get("exitTargets") or {}).items():
            key = str(symbol)
            if key not in specs or key not in states:
                continue
            try:
                value = float(target)
            except (TypeError, ValueError):
                continue
            if math.isfinite(value):
                self._protection_exit_targets[key] = value
        self._protection_exit_reasons = {
            str(symbol): str(reason)
            for symbol, reason in dict(raw.get("exitReasons") or {}).items()
            if str(symbol) in specs and str(symbol) in states
            and str(reason) in _PROTECTION_EXIT_REASONS
        }
        self._protection_exit_orders = {
            str(symbol): dict(value)
            for symbol, value in dict(raw.get("exitOrders") or {}).items()
            if str(symbol) in self._protection_exit_pending and isinstance(value, Mapping)
        }
        for tracked in self._protection_exit_orders.values():
            reference = str(tracked.get("client_order_id") or "")
            if reference:
                self.context.update_order_statuses({reference: {
                    "client_order_id": reference, "status": "unknown", "filled_quantity": 0.0,
                }})

    def _capture_protection_intents(self, orders: Iterable[OrderIntent]) -> None:
        for order in orders:
            position_key = _position_key(order.symbol, order.position_side)
            if order.protection is not None:
                self.protection_specs[position_key] = order.protection
                if position_key not in self._protection_exit_pending:
                    self._protection_exit_targets.pop(position_key, None)
                    self._protection_exit_reasons.pop(position_key, None)


class StrategyV2LiveSession(LiveRiskSession):
    """Stateful bar-event session shared by signal-only and live deployments."""

    def __init__(
        self,
        *,
        code: str,
        frames: Mapping[str, pd.DataFrame],
        frequency_frames: Mapping[str, Mapping[str, pd.DataFrame]] | None = None,
        initial_capital: float,
        params: Mapping[str, Any] | None = None,
        deployment_risk: Mapping[str, Any] | None = None,
        universe_resolver=None,
        schedule_timezone: str = "UTC",
        discovery_snapshot: Mapping[str, Any] | None = None,
    ) -> None:
        self.program = compile_strategy_v2(
            code,
            discovery_snapshot=discovery_snapshot,
        )
        self._universe_resolver = universe_resolver
        self.portal = MultiAssetDataPortal(
            frames,
            frequency_frames=frequency_frames,
            driving_frequency=self.program.manifest.driving_frequency,
            universe_resolver=universe_resolver,
        )
        super().__init__(initial_capital=initial_capital, deployment_risk=deployment_risk,
                         portal=self.portal, params=params)
        self.persist_strategy_state = (
            _truthy(self.program.namespace.get("PERSIST_RUNTIME_STATE"))
            or _truthy(self.context.params.get("persist_runtime_state"))
        )
        self.last_processed: pd.Timestamp | None = None
        self.schedule_timezone = _resolve_schedule_timezone(schedule_timezone)
        self.last_schedule_check: pd.Timestamp | None = None
        self._bind_runtime_api()

    def process(
        self,
        frames: Mapping[str, pd.DataFrame],
        *,
        frequency_frames: Mapping[str, Mapping[str, pd.DataFrame]] | None = None,
        schedule_time: Any = None,
    ) -> tuple[list[OrderIntent], list[str], pd.Timestamp]:
        portal = MultiAssetDataPortal(
            frames,
            frequency_frames=frequency_frames,
            driving_frequency=self.program.manifest.driving_frequency,
            universe_resolver=self._universe_resolver,
        )
        if portal.timestamps.empty:
            raise StrategyV2ContractError("strategyV2.noMarketData")
        timestamp = pd.Timestamp(portal.timestamps[-1])
        schedule_clock = self._schedule_clock(schedule_time)
        bar_advanced = self.last_processed is None or timestamp > self.last_processed

        self.portal = portal
        self.context.refresh_portal(portal)
        self.context.previous_trading_date = self.last_processed
        portal.set_clock(timestamp, include_current=True)

        if bar_advanced and (
            self.last_processed is None or timestamp.date() != self.last_processed.date()
        ):
            self.context.current_dt = timestamp
            self._invoke("before_trading_start", self.context, self.context.data)

        due_schedules = self._due_live_schedules(schedule_clock)
        for schedule_index, schedule, scheduled_at in due_schedules:
            # Schedule IDs must not depend on intervening bar/risk orders.
            self.context.current_dt = scheduled_at
            previous_scope = self.context._order_scope
            self.context._order_scope = (f"{scheduled_at.isoformat()}:{schedule_index}", {})
            try:
                self._invoke(schedule.callback, self.context, self.context.data)
            finally:
                self.context._order_scope = previous_scope
        if bar_advanced:
            self.context.current_dt = timestamp
            if self.program.manifest.strategy_type == "portfolio" and not self.program.manifest.schedules:
                self._invoke("on_rebalance", self.context, portal.panel())
            self._invoke("handle_data", self.context, self.context.data)
        orders = self.context.flush_orders()
        self._capture_protection_intents(orders)
        logs = self.context.flush_logs()
        self.last_schedule_check = max(self.last_schedule_check or schedule_clock, schedule_clock)
        if bar_advanced:
            self.last_processed = timestamp
        return orders, logs, timestamp

    def has_due_schedule(self, schedule_time: Any = None) -> bool:
        if not self.program.manifest.schedules:
            return False
        return bool(self._due_live_schedules(self._schedule_clock(schedule_time)))

    def _due_live_schedules(self, schedule_clock: pd.Timestamp):
        previous = self.last_schedule_check
        if previous is None or schedule_clock <= previous:
            return []
        due = []
        for schedule_index, schedule in enumerate(self.program.manifest.schedules):
            scheduled_at = StrategyV2BacktestRunner._schedule_occurrence(
                schedule,
                schedule_clock,
                "1m",
            )
            if scheduled_at > schedule_clock:
                if schedule.frequency == "monthly":
                    previous_period = schedule_clock.replace(day=1) - pd.DateOffset(days=1)
                else:
                    previous_period = schedule_clock - pd.DateOffset(
                        days=7 if schedule.frequency == "weekly" else 1,
                    )
                scheduled_at = StrategyV2BacktestRunner._schedule_occurrence(schedule, previous_period, "1m")
            if (
                previous < scheduled_at <= schedule_clock
                and schedule_clock - scheduled_at <= _LIVE_SCHEDULE_GRACE
            ):
                due.append((schedule_index, schedule, scheduled_at))
        return due

    def _schedule_clock(self, value: Any = None) -> pd.Timestamp:
        if value is None:
            return pd.Timestamp.now(tz=self.schedule_timezone)
        current = pd.Timestamp(value)
        if current.tzinfo is None:
            return current.tz_localize(self.schedule_timezone)
        return current.tz_convert(self.schedule_timezone)

    def evaluate_equity_risk(
        self,
        *,
        timestamp: object = None,
    ) -> tuple[list[OrderIntent], list[str], str]:
        """Evaluate deployment and source portfolio-wide risk on every live tick.

        Deployment limits are owned by the running strategy instance and apply
        to every Strategy API V2 source. Generated system templates may also
        expose ``_equity_risk_exit`` for their source-defined behaviour.
        """
        deployment_result = self._evaluate_deployment_equity_risk(timestamp=timestamp)
        if deployment_result[2]:
            return deployment_result
        callback = self.program.namespace.get("_equity_risk_exit")
        if not callable(callback):
            return [], [], ""
        self.context.current_dt = pd.Timestamp(timestamp or pd.Timestamp.now(tz="UTC"))
        callback(self.context)
        orders = self.context.flush_orders()
        self._capture_protection_intents(orders)
        logs = self.context.flush_logs()
        reason = str(
            getattr(self.program.state, "equity_stop_reason", "") or ""
        ).strip()
        if not reason and orders:
            reason = str(orders[0].reason or "").strip()
        return orders, logs, reason

    def evaluate_price_tick(
        self,
        prices: Mapping[str, float],
        *,
        timestamp: object = None,
    ) -> tuple[list[OrderIntent], list[str]]:
        """Run the optional live-price hook without advancing the K-line clock.

        System robot templates use this hook for price-level strategies such as
        martingale.  Indicator strategies deliberately omit it and therefore
        remain closed-bar driven.  The caller is responsible for freshness
        checks before invoking the hook so stale REST/stream cache values can
        never open or scale a position.
        """
        callback = self.program.namespace.get("on_price_tick")
        if not callable(callback):
            return [], []
        normalized: dict[str, float] = {}
        for raw_symbol, raw_price in (prices or {}).items():
            try:
                symbol = self.portal.resolve_key(raw_symbol)
                # Frame lookup supports bare ticker aliases. Never use that
                # fallback to relabel an explicit venue or product on a tick.
                if symbol != raw_symbol and "@" in str(raw_symbol):
                    incoming = parse_instrument(raw_symbol)
                    selected = parse_instrument(symbol)
                    if (incoming.exchange_id and incoming.exchange_id != selected.exchange_id) or (
                        incoming.market_type != selected.market_type
                    ):
                        continue
                price = float(raw_price or 0.0)
            except Exception:
                continue
            if price > 0 and math.isfinite(price):
                normalized[symbol] = price
        if not normalized:
            return [], []
        tick_time = pd.Timestamp(timestamp or pd.Timestamp.now(tz="UTC"))
        self.context.current_dt = tick_time
        callback(self.context, normalized)
        orders = self.context.flush_orders()
        self._capture_protection_intents(orders)
        return orders, self.context.flush_logs()

    def release_equity_risk_exit(self) -> None:
        super().release_equity_risk_exit()
        callback = self.program.namespace.get("_release_equity_risk_exit")
        if callable(callback):
            callback()

    def session_snapshot(self) -> dict[str, Any]:
        snapshot = {
            "version": 3,
            "protection": self.protection_snapshot(),
        }
        if self.context._cancelled_order_ids:
            snapshot["cancelRequests"] = sorted(self.context._cancelled_order_ids)
        # The processed bar belongs to the run, even when user state is transient.
        if self.last_processed is not None:
            snapshot["lastProcessed"] = pd.Timestamp(self.last_processed).isoformat()
        if (self.persist_strategy_state or self.program.manifest.schedules
                or self.program.manifest.strategy_type == "portfolio"):
            snapshot.setdefault("lastProcessed", None)
            snapshot["lastScheduleCheck"] = (
                pd.Timestamp(self.last_schedule_check).isoformat()
                if self.last_schedule_check is not None else None
            )
        if self.program.manifest.schedules:
            snapshot["orderSequence"] = int(self.context._order_sequence)
        if self.persist_strategy_state:
            snapshot.update({
                "strategyState": _snapshot_state_value(
                    dict(vars(self.program.state))
                ),
                "orderStatuses": self.context.order_status_snapshot(),
                "exitReasons": self.context.exit_reason_snapshot(),
            })
        return snapshot

    def restore_session_snapshot(self, values: Mapping[str, Any] | None) -> None:
        raw = dict(values or {})
        if not raw:
            return
        self.context._cancelled_order_ids.update(str(ref) for ref in raw.get("cancelRequests", []))
        protection = raw.get("protection")
        if isinstance(protection, Mapping):
            self.restore_protection_snapshot(protection)
        elif "states" in raw or "specs" in raw:
            # Backward compatibility with the old protection-only snapshot.
            self.restore_protection_snapshot(raw)
        if raw.get("lastProcessed"):
            self.last_processed = _snapshot_timestamp(raw["lastProcessed"])
        if raw.get("lastScheduleCheck") and (
            self.persist_strategy_state or self.program.manifest.schedules
            or self.program.manifest.strategy_type == "portfolio"
        ):
            self.last_schedule_check = _snapshot_timestamp(raw["lastScheduleCheck"])
        if self.program.manifest.schedules:
            try:
                self.context._order_sequence = max(
                    0,
                    int(raw.get("orderSequence") or 0),
                )
            except (TypeError, ValueError):
                self.context._order_sequence = 0
        if self.persist_strategy_state:
            strategy_state = raw.get("strategyState")
            if isinstance(strategy_state, Mapping):
                for name, value in _restore_state_value(strategy_state).items():
                    setattr(self.program.state, str(name), value)
            self.context.update_order_statuses(
                raw.get("orderStatuses")
                if isinstance(raw.get("orderStatuses"), Mapping)
                else {}
            )
            self.context.restore_exit_reasons(
                raw.get("exitReasons")
                if isinstance(raw.get("exitReasons"), Mapping)
                else {}
            )

    def _bind_runtime_api(self) -> None:
        ctx = self.context
        self.program.namespace.update({
            "order": ctx.order,
            "order_value": ctx.order_value,
            "order_target": ctx.order_target,
            "order_target_value": ctx.order_target_value,
            "order_target_percent": ctx.order_target_percent,
            "set_default_protection": ctx.set_default_protection,
            "get_position": ctx.get_position,
            "get_positions": ctx.get_positions,
            "get_order_status": ctx.get_order_status,
            "cancel_order": ctx.cancel_order,
            "consume_last_exit_reason": ctx.consume_last_exit_reason,
            "get_history": ctx.get_history,
            "history": ctx.get_history,
            "get_index_stocks": ctx.get_index_stocks,
            "get_universe_stocks": ctx.get_universe_stocks,
            "indicator": ctx.indicator,
            "factor": ctx.factor,
            "get_factors": ctx.get_factors,
            "get_fundamentals": ctx.get_fundamentals,
            "is_trade": ctx.is_trade,
            "run_daily": lambda *args, **kwargs: None,
            "run_weekly": lambda *args, **kwargs: None,
            "run_monthly": lambda *args, **kwargs: None,
            "log": ctx.logger,
        })

    def _invoke(self, handler_name: str, *args: Any) -> Any:
        handler = self.program.handler(handler_name)
        if not callable(handler):
            return None
        try:
            return self.context.invoke_handler(handler_name, handler, args)
        except Exception as exc:
            # Failed evaluations must not leak queued orders into risk/tick calls.
            for intent in self.context.flush_orders():
                status = self.context._order_statuses.get(intent.client_order_id, {})
                if status.get("status") == "queued":
                    self.context._order_statuses.pop(intent.client_order_id, None)
            if isinstance(exc, StrategyV2ContractError):
                raise
            raise StrategyV2ContractError(f"strategyV2.runtimeFailed:{handler_name}:{exc}") from exc


def _truthy(value: Any) -> bool:
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "y"}
    return bool(value) if value is not None and not pd.isna(value) else False


def _is_intraday_frequency(frequency: str) -> bool:
    normalized = str(frequency or "1d").strip().lower()
    return normalized.endswith("m") or normalized.endswith("h")


def _resolve_schedule_timezone(value: str) -> ZoneInfo:
    name = str(value or "UTC").strip() or "UTC"
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        return ZoneInfo("UTC")


def _parse_schedule_time(value: str) -> pd.Timedelta:
    try:
        hours, minutes = str(value or "00:00").split(":", 1)
        return pd.Timedelta(hours=int(hours), minutes=int(minutes))
    except (TypeError, ValueError):
        return pd.Timedelta(0)


def _merge_pending(current: Iterable[OrderIntent], incoming: Iterable[OrderIntent]) -> list[OrderIntent]:
    output = list(current)
    for order in incoming:
        if order.kind.startswith("target_"):
            output = [
                item for item in output
                if not (
                    item.symbol == order.symbol
                    and _normalize_position_side(item.position_side)
                    == _normalize_position_side(order.position_side)
                    and item.kind.startswith("target_")
                )
            ]
        output.append(order)
    return output


def _next_average_cost(old_amount: float, old_cost: float, delta: float, fill_price: float) -> float:
    new_amount = old_amount + delta
    if abs(new_amount) <= 1e-12:
        return 0.0
    if old_amount == 0 or old_amount * delta > 0:
        return (old_amount * old_cost + delta * fill_price) / new_amount
    if old_amount * new_amount < 0:
        return fill_price
    return old_cost


def _periods_per_year(frequency: str, markets: Iterable[str]) -> float:
    return periods_per_year(frequency, markets)


def _execution_identity(old_amount: float, target_amount: float, delta: float) -> tuple[str, str]:
    if old_amount >= 0 and target_amount >= 0:
        if delta > 0:
            return ("open_long" if abs(old_amount) <= 1e-12 else "add_long", "long")
        return ("close_long" if abs(target_amount) <= 1e-12 else "reduce_long", "long")
    if old_amount <= 0 and target_amount <= 0:
        if delta < 0:
            return ("open_short" if abs(old_amount) <= 1e-12 else "add_short", "short")
        return ("close_short" if abs(target_amount) <= 1e-12 else "reduce_short", "short")
    return ("reverse_to_long" if target_amount > 0 else "reverse_to_short", "long" if target_amount > 0 else "short")


def _fundamental_column(value: object) -> str:
    aliases = {
        "PE": "pe_ratio",
        "PB": "pb_ratio",
        "ROE": "return_on_equity",
        "MARKET_CAP": "market_cap",
        "REVENUE_GROWTH": "revenue_growth",
        "DEBT_TO_EQUITY": "debt_to_equity",
        "FREE_CASH_FLOW": "free_cash_flow",
    }
    raw = str(value or "").strip()
    return aliases.get(raw.upper(), raw.lower())

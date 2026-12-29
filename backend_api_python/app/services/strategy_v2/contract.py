"""Strategy API V2 compilation and manifest discovery."""

from __future__ import annotations

import ast
import hashlib
import math
import os
import threading
from collections import OrderedDict, namedtuple
from copy import deepcopy
from dataclasses import dataclass
from datetime import date, datetime
from types import SimpleNamespace
from typing import Any, Callable, Iterable, Mapping

from app.utils.safe_exec import (
    build_safe_builtins,
    safe_discover_strategy_isolated,
    safe_exec_with_validation,
)
from app.services.factors import FactorError, get_factor
from app.services.strategy_direction import (
    direction_mode_from_manifest,
    infer_direction_mode_from_code,
    normalize_direction_mode,
)

from .instruments import (
    is_index_reference,
    normalize_frequency,
    normalize_index_reference,
    normalize_pool_reference,
    parse_instrument,
)
from .protection import ProtectionSpec
from .frequencies import (
    FREQUENCY_SECONDS as FREQUENCY_SECONDS,
    SUPPORTED_SUBSCRIPTION_FREQUENCIES,
    unique_frequencies,
)
from .models import (
    InstrumentSpec,
    ScheduleSpec,
    StrategyManifest,
    SubscriptionSpec,
    UniverseSpec,
)


PLATFORM_MAX_LEVERAGE = 100.0


V2_HANDLER_NAMES = (
    "initialize",
    "before_trading_start",
    "handle_data",
    "after_trading_end",
    "on_rebalance",
)

def _parse_compile_timeout_seconds(default: float = 10.0) -> float:
    raw = os.getenv("STRATEGY_COMPILE_TIMEOUT_SECONDS")
    if raw is None or not str(raw).strip():
        return default
    try:
        value = float(str(raw).strip())
    except ValueError:
        return default
    if not math.isfinite(value):
        return default
    return max(10.0, value)


def _parse_discovery_max_concurrency(default: int = 2) -> int:
    raw = os.getenv("STRATEGY_DISCOVERY_MAX_CONCURRENCY")
    if raw is None or not str(raw).strip():
        return default
    try:
        value = int(str(raw).strip())
    except ValueError:
        return default
    return max(1, value)


STRATEGY_COMPILE_TIMEOUT_SECONDS = _parse_compile_timeout_seconds()
STRATEGY_DISCOVERY_MAX_CONCURRENCY = _parse_discovery_max_concurrency()
STRATEGY_COMPILE_MEMORY_MB = 512
MAX_STRATEGY_SOURCE_BYTES = 512 * 1024


class StrategyV2ContractError(ValueError):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


class _IsolatedDiscoveryFailure(RuntimeError):
    def __init__(self, result: dict[str, Any]):
        self.result = result
        super().__init__(str(result.get("error") or "strategyV2.compileFailed"))


def strategy_source_code_hash(code: str) -> str:
    """Return the canonical fingerprint used for a Strategy V2 source version.

    Compilation ignores surrounding whitespace, so persistence and readiness
    checks must do the same or an unchanged saved source can appear untested.
    """
    normalized = str(code or "").strip()
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


class StateNamespace(SimpleNamespace):
    """Per-run user state for Strategy API V2 code."""


class _DiscoveryLogger:
    """No-op logger used while the strategy manifest is being discovered."""

    def __call__(self, *_args: Any, **_kwargs: Any) -> None:
        return None

    def debug(self, *_args: Any, **_kwargs: Any) -> None:
        return None

    def info(self, *_args: Any, **_kwargs: Any) -> None:
        return None

    def warning(self, *_args: Any, **_kwargs: Any) -> None:
        return None

    warn = warning

    def error(self, *_args: Any, **_kwargs: Any) -> None:
        return None


@dataclass
class CompiledStrategyV2:
    code: str
    namespace: dict[str, Any]
    state: StateNamespace
    manifest: StrategyManifest
    discovered_handlers: tuple[str, ...] = ()
    discovery_snapshot: dict[str, Any] | None = None

    def handler(self, name: str) -> Callable[..., Any] | None:
        value = self.namespace.get(name)
        return value if callable(value) else None

    def has_handler(self, name: str) -> bool:
        return str(name) in self.discovered_handlers or callable(
            self.namespace.get(str(name))
        )


class DiscoveryContext:
    def __init__(self) -> None:
        self.universe_reference = ""
        self.instruments: list[InstrumentSpec] = []
        self.subscriptions: list[SubscriptionSpec] = []
        self.schedules: list[ScheduleSpec] = []
        self.benchmark: InstrumentSpec | None = None
        self.warmup_bars = 0
        self.leverage_allowed = False
        self.max_leverage = 1.0
        self.metadata: dict[str, Any] = {}
        self.current_dt = None
        self.previous_trading_date = None
        self.portfolio = SimpleNamespace(
            starting_cash=0.0,
            available_cash=0.0,
            total_value=0.0,
            positions={},
        )

    def set_universe(
        self,
        values: object = None,
        *,
        index: object = None,
        pool: object = None,
    ) -> None:
        if pool is not None:
            self.universe_reference = normalize_pool_reference(pool)
            self.instruments = []
            return
        source = index if index is not None else values
        if source is None:
            raise StrategyV2ContractError("strategyV2.universeRequired")
        if isinstance(source, str) and is_index_reference(source):
            self.universe_reference = normalize_index_reference(source)
            return
        self.instruments = _parse_many(source)

    def set_benchmark(self, value: object) -> None:
        self.benchmark = parse_instrument(value)

    def subscribe(
        self,
        symbols: object = None,
        *,
        frequency: object = "1d",
        fields: Iterable[object] | None = None,
    ) -> None:
        instruments = _parse_many(symbols) if symbols is not None else list(self.instruments)
        reference = "" if instruments else self.universe_reference
        self.subscriptions.append(SubscriptionSpec(
            instruments=tuple(instruments),
            universe_reference=reference,
            frequency=normalize_frequency(frequency),
            fields=tuple(str(item).strip().lower() for item in (fields or ("open", "high", "low", "close", "volume"))),
        ))

    def set_warmup(self, bars: object) -> None:
        self.warmup_bars = max(0, int(bars or 0))

    def allow_leverage(self, max_leverage: object = 1) -> None:
        value = min(PLATFORM_MAX_LEVERAGE, max(1.0, float(max_leverage or 1.0)))
        self.leverage_allowed = value > 1.0
        self.max_leverage = value if self.leverage_allowed else 1.0

    def set_metadata(self, *args: Any, **values: Any) -> None:
        if len(args) == 1 and isinstance(args[0], Mapping):
            self.metadata.update(args[0])
        elif len(args) == 2:
            self.metadata[str(args[0])] = args[1]
        elif args:
            raise TypeError(
                "set_metadata expects keyword arguments, a single key/value pair, or a mapping"
            )
        self.metadata.update(values)


class _ScheduleBindings:
    def __init__(self, context: DiscoveryContext):
        self.context = context

    def daily(self, *args: Any, **kwargs: Any) -> None:
        callback, time = _schedule_callback(args, kwargs)
        self.context.schedules.append(ScheduleSpec("daily", callback, time=time))

    def weekly(self, *args: Any, **kwargs: Any) -> None:
        callback, time = _schedule_callback(args, kwargs)
        weekday = kwargs.get("weekday", 1)
        self.context.schedules.append(ScheduleSpec("weekly", callback, time=time, weekday=int(weekday)))

    def monthly(self, *args: Any, **kwargs: Any) -> None:
        callback, time = _schedule_callback(args, kwargs)
        monthday = kwargs.get("monthday", 1)
        self.context.schedules.append(ScheduleSpec("monthly", callback, time=time, monthday=int(monthday)))


def compile_strategy_v2(
    code: str,
    *,
    discovery_snapshot: Mapping[str, Any] | None = None,
) -> CompiledStrategyV2:
    """Compile handlers only inside the isolated runtime process.

    Request, scheduler, and trading workers should use ``inspect_strategy_v2``.
    Outside the runtime worker this function intentionally returns the same
    metadata-only result for backward-compatible callers.
    """
    load_runtime_namespace = os.getenv("QD_STRATEGY_RUNTIME_WORKER") == "1"
    return _compile_strategy_v2(
        code,
        load_runtime_namespace=load_runtime_namespace,
        discovery_snapshot=discovery_snapshot,
    )


def inspect_strategy_v2(code: str) -> CompiledStrategyV2:
    """Return the validated manifest without loading user functions in-process."""
    return _compile_strategy_v2(
        code,
        load_runtime_namespace=False,
        discovery_snapshot=None,
    )


def _compile_strategy_v2(
    code: str,
    *,
    load_runtime_namespace: bool,
    discovery_snapshot: Mapping[str, Any] | None,
) -> CompiledStrategyV2:
    raw = str(code or "").strip()
    if not raw:
        raise StrategyV2ContractError("strategyV2.codeRequired")
    if len(raw.encode("utf-8")) > MAX_STRATEGY_SOURCE_BYTES:
        raise StrategyV2ContractError(
            f"strategyV2.codeTooLarge:{MAX_STRATEGY_SOURCE_BYTES // 1024}KiB"
        )
    _validate_dataframe_truthiness(raw)
    _validate_strategy_api_calls(raw)
    _validate_safe_module_top_level(raw)

    if discovery_snapshot is not None:
        expected_hash = strategy_source_code_hash(raw)
        if str(discovery_snapshot.get("codeHash") or "") != expected_hash:
            raise StrategyV2ContractError("strategyV2.discoverySnapshotMismatch")
        discovery_result = deepcopy(discovery_snapshot.get("response") or {})
    else:
        try:
            discovery_result = _discover_strategy_isolated_cached(
                raw,
                STRATEGY_COMPILE_TIMEOUT_SECONDS,
                STRATEGY_COMPILE_MEMORY_MB,
            )
        except _IsolatedDiscoveryFailure as exc:
            discovery_result = exc.result
    if not discovery_result.get("success"):
        raise StrategyV2ContractError(
            str(discovery_result.get("error") or "strategyV2.compileFailed")
        )
    discovery = _decode_discovery_value(deepcopy(discovery_result.get("result") or {}))

    context = DiscoveryContext()
    state = StateNamespace()
    namespace = _static_module_namespace(raw)
    if load_runtime_namespace:
        schedules = _ScheduleBindings(context)
        discovery_log = _DiscoveryLogger()
        namespace.update({
            "__builtins__": build_safe_builtins(),
            "g": state,
            "run_daily": schedules.daily,
            "run_weekly": schedules.weekly,
            "run_monthly": schedules.monthly,
            "get_index_stocks": lambda value, **_: [normalize_index_reference(value)],
            "get_universe_stocks": lambda *_args, **_kwargs: [],
            "get_position": lambda *_args, **_kwargs: SimpleNamespace(
                amount=0.0,
                avg_cost=0.0,
                last_price=0.0,
            ),
            "get_positions": lambda *_args, **_kwargs: {},
            "get_order_status": lambda *_args, **_kwargs: {
                "status": "unknown",
                "filled_quantity": 0.0,
                "filled_notional": 0.0,
                "fee": 0.0,
            },
            "cancel_order": lambda *_args, **_kwargs: False,
            "consume_last_exit_reason": lambda *_args, **_kwargs: "",
            "get_history": lambda *_args, **_kwargs: [],
            "history": lambda *_args, **_kwargs: [],
            "is_trade": lambda *_args, **_kwargs: False,
            "log": discovery_log,
        })
        result = safe_exec_with_validation(
            raw,
            namespace,
            namespace,
            timeout=STRATEGY_COMPILE_TIMEOUT_SECONDS,
        )
        if not result.get("success"):
            raise StrategyV2ContractError(
                str(result.get("error") or "strategyV2.compileFailed")
            )
        if not callable(namespace.get("initialize")):
            raise StrategyV2ContractError("strategyV2.initializeRequired")
    for name, value in dict(discovery.get("state") or {}).items():
        setattr(state, str(name), value)
    for item in list(discovery.get("calls") or []):
        call_name = str(item.get("name") or "")
        method = getattr(context, call_name, None)
        if not callable(method):
            raise StrategyV2ContractError("strategyV2.discoveryResultInvalid")
        method(*(item.get("args") or []), **(item.get("kwargs") or {}))
    for item in list(discovery.get("schedules") or []):
        context.schedules.append(ScheduleSpec(
            frequency=str(item.get("frequency") or ""),
            callback=str(item.get("callback") or "scheduled"),
            time=str(item.get("time") or ""),
            weekday=item.get("weekday"),
            monthday=item.get("monthday"),
        ))

    if not context.instruments and not context.universe_reference:
        raise StrategyV2ContractError("strategyV2.universeRequired")
    if not context.subscriptions:
        context.subscribe(frequency=context.metadata.get("frequency") or "1d")
    frequencies = unique_frequencies(item.frequency for item in context.subscriptions)
    unsupported = [
        item
        for item in frequencies
        if item not in SUPPORTED_SUBSCRIPTION_FREQUENCIES
    ]
    if unsupported:
        raise StrategyV2ContractError(
            f"strategyV2.frequencyUnsupported:{','.join(unsupported)}"
        )
    if len(frequencies) > 8:
        raise StrategyV2ContractError("strategyV2.tooManyFrequencies:8")
    undeclared_frequencies = sorted(
        _literal_requested_frequencies(raw) - set(frequencies)
    )
    if undeclared_frequencies:
        raise StrategyV2ContractError(
            f"strategyV2.frequencyNotSubscribed:{undeclared_frequencies[0]}"
        )

    discovered_handlers = tuple(
        str(name) for name in (discovery.get("handlers") or ())
    )
    handlers = tuple(
        name for name in V2_HANDLER_NAMES if name in discovered_handlers
    )
    if not any(name in handlers for name in ("handle_data", "on_rebalance")) and not context.schedules:
        raise StrategyV2ContractError("strategyV2.handlerRequired")

    factors, fundamentals = _discover_dependencies(raw)
    if context.leverage_allowed:
        if context.universe_reference or not context.instruments:
            raise StrategyV2ContractError("strategyV2.leverageCryptoSwapOnly")
        if any(item.market != "Crypto" or item.market_type != "swap" for item in context.instruments):
            raise StrategyV2ContractError("strategyV2.leverageCryptoSwapOnly")
    strategy_type = "portfolio" if (
        context.universe_reference
        or len(context.instruments) > 1
        or "on_rebalance" in handlers
    ) else "cta"
    metadata_manifest = {"metadata": dict(context.metadata)}
    declared_direction_mode = direction_mode_from_manifest(metadata_manifest)
    direction_keys = {
        "direction_mode",
        "directionMode",
        "trade_direction",
        "position_side",
        "side",
    }
    if any(key in context.metadata for key in direction_keys) and not declared_direction_mode:
        raise StrategyV2ContractError("strategyV2.directionModeInvalid")
    direction_mode = declared_direction_mode or infer_direction_mode_from_code(raw)
    if not direction_mode and context.instruments and all(
        item.market_type != "swap" and item.market != "Futures" for item in context.instruments
    ):
        direction_mode = "long_only"
    direction_mode = normalize_direction_mode(direction_mode)
    manifest = StrategyManifest(
        api_version=2,
        code_hash=strategy_source_code_hash(raw),
        strategy_type=strategy_type,
        universe=UniverseSpec(
            kind="dynamic" if context.universe_reference else "static",
            reference=context.universe_reference,
            instruments=tuple(context.instruments),
        ),
        subscriptions=tuple(context.subscriptions),
        schedules=tuple(context.schedules),
        benchmark=context.benchmark,
        handlers=handlers,
        factor_dependencies=tuple(sorted(factors)),
        fundamental_dependencies=tuple(sorted(fundamentals)),
        warmup_bars=context.warmup_bars,
        leverage_allowed=context.leverage_allowed,
        max_leverage=context.max_leverage,
        direction_mode=direction_mode,
        metadata_fields=dict(context.metadata),
    )
    return CompiledStrategyV2(
        raw,
        namespace,
        state,
        manifest,
        discovered_handlers=discovered_handlers,
        discovery_snapshot={
            "codeHash": strategy_source_code_hash(raw),
            "response": deepcopy(discovery_result),
        },
    )


def _static_module_namespace(code: str) -> dict[str, Any]:
    """Extract literal module constants without executing strategy source."""
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return {}
    values: dict[str, Any] = {}
    for node in tree.body:
        if isinstance(node, ast.Assign):
            value = _literal_static_value(node.value, values)
            if value is _STATIC_VALUE_MISSING:
                continue
            for target in node.targets:
                _bind_static_target(target, value, values)
        elif isinstance(node, ast.AnnAssign) and node.value is not None:
            value = _literal_static_value(node.value, values)
            if value is not _STATIC_VALUE_MISSING:
                _bind_static_target(node.target, value, values)
    return values


_STATIC_VALUE_MISSING = object()


def _literal_static_value(
    node: ast.AST,
    values: Mapping[str, Any],
) -> Any:
    if isinstance(node, ast.Name):
        return deepcopy(values.get(node.id, _STATIC_VALUE_MISSING))
    if not _is_safe_static_value(node):
        return _STATIC_VALUE_MISSING
    try:
        return ast.literal_eval(node)
    except (TypeError, ValueError):
        return _STATIC_VALUE_MISSING


def _bind_static_target(
    target: ast.AST,
    value: Any,
    values: dict[str, Any],
) -> None:
    if isinstance(target, ast.Name):
        values[target.id] = deepcopy(value)
        return
    if isinstance(target, (ast.Tuple, ast.List)) and isinstance(value, (tuple, list)):
        if len(target.elts) == len(value):
            for item, item_value in zip(target.elts, value):
                _bind_static_target(item, item_value, values)


_CacheInfo = namedtuple("_CacheInfo", ["hits", "misses", "maxsize", "currsize"])


class _InFlightDiscovery:
    def __init__(self) -> None:
        self.done = threading.Event()
        self.result: dict[str, Any] | None = None
        self.error: BaseException | None = None


class _DiscoveryCoordinator:
    """Lock-free-on-hit LRU cache with per-source singleflight and bounded cold starts."""

    def __init__(self, *, maxsize: int = 64, max_concurrency: int = 2) -> None:
        self.maxsize = max(1, int(maxsize))
        self.max_concurrency = max(1, int(max_concurrency))
        self._lock = threading.Lock()
        self._semaphore = threading.Semaphore(self.max_concurrency)
        self._cache: OrderedDict[tuple[str, float, int], dict[str, Any]] = OrderedDict()
        self._in_flight: dict[tuple[str, float, int], _InFlightDiscovery] = {}
        self._generation = 0
        self._hits = 0
        self._misses = 0

    def __call__(
        self,
        code: str,
        timeout: float,
        max_memory_mb: int,
    ) -> dict[str, Any]:
        """Reuse successful immutable discovery snapshots for repeated backtests."""
        key = (code, timeout, max_memory_mb)
        with self._lock:
            cached = self._cache.get(key)
            if cached is not None:
                self._cache.move_to_end(key)
                self._hits += 1
                return cached
            flight = self._in_flight.get(key)
            if flight is not None:
                self._hits += 1
                is_owner = False
            else:
                self._misses += 1
                flight = _InFlightDiscovery()
                self._in_flight[key] = flight
                generation = self._generation
                is_owner = True

        if not is_owner:
            flight.done.wait()
            if flight.error is not None:
                raise flight.error
            return flight.result or {}

        try:
            with self._semaphore:
                result = safe_discover_strategy_isolated(
                    code,
                    timeout=timeout,
                    max_memory_mb=max_memory_mb,
                )
            if not result.get("success"):
                raise _IsolatedDiscoveryFailure(result)
            flight.result = result
            with self._lock:
                if self._generation == generation:
                    self._cache[key] = result
                    self._cache.move_to_end(key)
                    while len(self._cache) > self.maxsize:
                        self._cache.popitem(last=False)
                if self._in_flight.get(key) is flight:
                    self._in_flight.pop(key, None)
            return result
        except BaseException as exc:
            flight.error = exc
            with self._lock:
                if self._in_flight.get(key) is flight:
                    self._in_flight.pop(key, None)
            raise
        finally:
            flight.done.set()

    def cache_clear(self) -> None:
        with self._lock:
            self._generation += 1
            self._cache.clear()
            self._hits = 0
            self._misses = 0

    def cache_info(self) -> _CacheInfo:
        with self._lock:
            return _CacheInfo(self._hits, self._misses, self.maxsize, len(self._cache))


_discover_strategy_isolated_cached = _DiscoveryCoordinator(
    maxsize=64,
    max_concurrency=STRATEGY_DISCOVERY_MAX_CONCURRENCY,
)


def _validate_safe_module_top_level(code: str) -> None:
    """Keep parent-side module loading declarative and allocation-bounded."""
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return

    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if node.decorator_list:
                raise StrategyV2ContractError("strategyV2.topLevelDecoratorNotAllowed")
            defaults = list(node.args.defaults) + [
                value for value in node.args.kw_defaults if value is not None
            ]
            if any(not _is_safe_static_value(value) for value in defaults):
                raise StrategyV2ContractError("strategyV2.functionDefaultMustBeLiteral")
            annotations = [
                argument.annotation
                for argument in (
                    list(node.args.posonlyargs)
                    + list(node.args.args)
                    + list(node.args.kwonlyargs)
                    + ([node.args.vararg] if node.args.vararg else [])
                    + ([node.args.kwarg] if node.args.kwarg else [])
                )
                if argument.annotation is not None
            ]
            if node.returns is not None:
                annotations.append(node.returns)
            if any(not _is_safe_annotation(value) for value in annotations):
                raise StrategyV2ContractError("strategyV2.functionAnnotationInvalid")
            continue
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            continue
        if isinstance(node, ast.Expr):
            if isinstance(node.value, ast.Constant) and isinstance(node.value.value, str):
                continue
            raise StrategyV2ContractError("strategyV2.topLevelExecutableNotAllowed")
        if isinstance(node, ast.Assign):
            if (
                any(not _is_safe_assignment_target(target) for target in node.targets)
                or not _is_safe_static_value(node.value)
            ):
                raise StrategyV2ContractError("strategyV2.topLevelValueMustBeLiteral")
            continue
        if isinstance(node, ast.AnnAssign):
            if (
                not _is_safe_assignment_target(node.target)
                or not _is_safe_annotation(node.annotation)
                or (node.value is not None and not _is_safe_static_value(node.value))
            ):
                raise StrategyV2ContractError("strategyV2.topLevelValueMustBeLiteral")
            continue
        if isinstance(node, ast.Pass):
            continue
        raise StrategyV2ContractError("strategyV2.topLevelExecutableNotAllowed")


def _is_safe_static_value(node: ast.AST) -> bool:
    if isinstance(node, ast.Name):
        return True
    if isinstance(node, ast.Constant):
        return isinstance(node.value, (str, bytes, int, float, complex, bool, type(None)))
    if isinstance(node, (ast.List, ast.Tuple, ast.Set)):
        return all(_is_safe_static_value(item) for item in node.elts)
    if isinstance(node, ast.Dict):
        return all(
            key is not None
            and _is_safe_static_value(key)
            and _is_safe_static_value(value)
            for key, value in zip(node.keys, node.values)
        )
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.UAdd, ast.USub)):
        return isinstance(node.operand, ast.Constant) and isinstance(
            node.operand.value,
            (int, float, complex),
        )
    return False


def _is_safe_assignment_target(node: ast.AST) -> bool:
    if isinstance(node, ast.Name):
        return True
    if isinstance(node, (ast.Tuple, ast.List)):
        return all(_is_safe_assignment_target(item) for item in node.elts)
    return False


def _is_safe_annotation(node: ast.AST) -> bool:
    if isinstance(node, ast.Name):
        return True
    if isinstance(node, ast.Constant):
        return isinstance(node.value, (str, type(None)))
    if isinstance(node, ast.Attribute):
        return _is_safe_annotation(node.value)
    if isinstance(node, ast.Subscript):
        return _is_safe_annotation(node.value) and _is_safe_annotation(node.slice)
    if isinstance(node, (ast.Tuple, ast.List)):
        return all(_is_safe_annotation(item) for item in node.elts)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.BitOr):
        return _is_safe_annotation(node.left) and _is_safe_annotation(node.right)
    return False


def _decode_discovery_value(value: Any) -> Any:
    if isinstance(value, list):
        return [_decode_discovery_value(item) for item in value]
    if not isinstance(value, dict):
        return value
    kind = value.get("__quantdinger_strategy_type__")
    if kind == "tuple":
        return tuple(_decode_discovery_value(item) for item in value.get("items") or [])
    if kind == "set":
        return {_decode_discovery_value(item) for item in value.get("items") or []}
    if kind == "namespace":
        return SimpleNamespace(**{
            str(key): _decode_discovery_value(item)
            for key, item in dict(value.get("values") or {}).items()
        })
    if kind == "datetime":
        return datetime.fromisoformat(str(value.get("value") or ""))
    if kind == "date":
        return date.fromisoformat(str(value.get("value") or ""))
    return {
        str(key): _decode_discovery_value(item)
        for key, item in value.items()
    }


def canonical_source_metadata(
    code: str,
    metadata: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Compile source code and persist only the current runtime contract."""
    manifest = inspect_strategy_v2(code).manifest.metadata()
    canonical = dict(metadata or {})
    canonical.pop("apiVersion", None)
    canonical.pop("api_version", None)
    canonical.pop("strategyManifest", None)
    canonical["strategy_manifest"] = manifest
    return canonical, manifest


_DATAFRAME_API_NAMES = {
    "get_history",
    "history",
    "get_factors",
    "get_fundamentals",
    "indicator",
    "factor",
}

_ORDER_API_ARGUMENTS = {
    "order": ("symbol", "amount"),
    "order_value": ("symbol", "value"),
    "order_target": ("symbol", "amount"),
    "order_target_value": ("symbol", "value"),
    "order_target_percent": ("symbol", "percent"),
}

_ORDER_API_OPTION_NAMES = {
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
}

_UNSUPPORTED_STRATEGY_API_NAMES = {
    "get_current_data": "data.current",
}

_RUNTIME_GLOBAL_CALL_NAMES = {
    "factor",
    "get_factors",
    "get_fundamentals",
    "get_history",
    "get_index_stocks",
    "get_position",
    "get_positions",
    "get_order_status",
    "consume_last_exit_reason",
    "cancel_order",
    "get_universe_stocks",
    "history",
    "indicator",
    "is_trade",
    "log",
    "order",
    "order_target",
    "order_target_percent",
    "order_target_value",
    "order_value",
    "run_daily",
    "run_monthly",
    "run_weekly",
    "set_default_protection",
}

_POSITION_API_ATTRIBUTES = {
    "amount",
    "avg_cost",
    "last_price",
    "market_value",
    "position_side",
    "symbol",
}

_CANONICAL_SYMBOL_PREFIXES = (
    "CNStock:",
    "Crypto:",
    "Forex:",
    "Future:",
    "Futures:",
    "USStock:",
)


def _validate_dataframe_truthiness(code: str) -> None:
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return
    dataframe_names: set[str] = set()
    for node in ast.walk(tree):
        if not isinstance(node, (ast.Assign, ast.AnnAssign)):
            continue
        value = node.value
        if not isinstance(value, ast.Call):
            continue
        call_name = ""
        if isinstance(value.func, ast.Name):
            call_name = value.func.id
        elif isinstance(value.func, ast.Attribute):
            call_name = value.func.attr
        if call_name not in _DATAFRAME_API_NAMES:
            continue
        targets = node.targets if isinstance(node, ast.Assign) else [node.target]
        for target in targets:
            if isinstance(target, ast.Name):
                dataframe_names.add(target.id)
    if not dataframe_names:
        return
    for node in ast.walk(tree):
        test = node.test if isinstance(node, (ast.If, ast.While, ast.IfExp)) else None
        if test is not None and _uses_direct_boolean_name(test, dataframe_names):
            raise StrategyV2ContractError("strategyV2.dataframeTruthAmbiguous")


def _uses_direct_boolean_name(node: ast.AST, names: set[str]) -> bool:
    if isinstance(node, ast.Name):
        return node.id in names
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
        return _uses_direct_boolean_name(node.operand, names)
    if isinstance(node, ast.BoolOp):
        return any(_uses_direct_boolean_name(value, names) for value in node.values)
    return False


def _validate_strategy_api_calls(code: str) -> None:
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return
    _validate_initialize_context_params(tree)
    _validate_global_call_names(tree)
    static_values = _collect_static_api_values(tree)
    single_frame_names: set[str] = set()
    position_names: set[str] = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        call_name, call_owner = _api_call_identity(node)
        if call_owner == "" and call_name in _UNSUPPORTED_STRATEGY_API_NAMES:
            replacement = _UNSUPPORTED_STRATEGY_API_NAMES[call_name]
            raise StrategyV2ContractError(
                f"strategyV2.apiCallInvalid:{call_name}:use:{replacement}"
            )
        if call_name in _ORDER_API_ARGUMENTS and call_owner in {"", "context"}:
            _validate_order_call(node, call_name, static_values)
        elif call_name == "set_default_protection" and call_owner in {"", "context"}:
            if node.args:
                raise StrategyV2ContractError("strategyV2.apiCallInvalid:set_default_protection:keywordOnly")
            validate_protection_keys(_call_keywords(node), call_name)
        elif call_name in {"get_history", "history"} and call_owner == "":
            _validate_get_history_call(node, call_name, static_values)
        elif call_name == "history" and call_owner == "data":
            _validate_data_history_call(node, static_values)
        if _history_call_returns_single_frame(node, call_name, call_owner, static_values):
            parent_target = _assigned_name_for_call(tree, node)
            if parent_target:
                single_frame_names.add(parent_target)
        if call_name == "get_position" and call_owner in {"", "context"}:
            parent_target = _assigned_name_for_call(tree, node)
            if parent_target:
                position_names.add(parent_target)
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Attribute)
            and isinstance(node.value, ast.Name)
            and node.value.id in position_names
            and node.attr not in _POSITION_API_ATTRIBUTES
        ):
            raise StrategyV2ContractError(
                f"strategyV2.apiCallInvalid:get_position:unsupportedAttribute:{node.attr}"
            )
        if isinstance(node, ast.Subscript):
            if isinstance(node.value, ast.Call):
                call_name, call_owner = _api_call_identity(node.value)
                if _history_call_returns_single_frame(
                    node.value,
                    call_name,
                    call_owner,
                    static_values,
                ):
                    kind, _ = _static_api_value(node.slice, static_values)
                    if kind == "symbol":
                        raise StrategyV2ContractError(
                            "strategyV2.apiCallInvalid:history:singleSymbolResultIsDataFrame"
                        )
            if not isinstance(node.value, ast.Name):
                continue
            if node.value.id in position_names:
                raise StrategyV2ContractError(
                    "strategyV2.apiCallInvalid:get_position:returnsPositionObject"
                )
            if node.value.id not in single_frame_names:
                continue
            kind, _ = _static_api_value(node.slice, static_values)
            if kind != "symbol":
                continue
            raise StrategyV2ContractError(
                "strategyV2.apiCallInvalid:history:singleSymbolResultIsDataFrame"
            )
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and isinstance(node.func.value, ast.Name)
            and node.func.value.id in position_names
            and node.func.attr in {"get", "items", "keys", "values"}
        ):
            raise StrategyV2ContractError(
                "strategyV2.apiCallInvalid:get_position:returnsPositionObject"
            )
        if isinstance(node, ast.Compare):
            operands = [node.left, *node.comparators]
            for index, operator in enumerate(node.ops):
                if not isinstance(operator, (ast.In, ast.NotIn)):
                    continue
                container = operands[index + 1]
                if isinstance(container, ast.Name) and container.id in position_names:
                    raise StrategyV2ContractError(
                        "strategyV2.apiCallInvalid:get_position:returnsPositionObject"
                    )


def handler_calls(function: ast.FunctionDef | ast.AsyncFunctionDef) -> list[ast.Call]:
    calls: list[ast.Call] = []

    class FunctionBodyVisitor(ast.NodeVisitor):
        def visit_Call(self, node: ast.Call) -> None:  # noqa: N802
            calls.append(node)
            self.generic_visit(node)

        def visit_FunctionDef(self, _node: ast.FunctionDef) -> None:  # noqa: N802
            return

        def visit_AsyncFunctionDef(self, _node: ast.AsyncFunctionDef) -> None:  # noqa: N802
            return

        def visit_Lambda(self, _node: ast.Lambda) -> None:  # noqa: N802
            return

    visitor = FunctionBodyVisitor()
    for statement in function.body:
        visitor.visit(statement)
    return calls


def _known_mapping(values: object) -> Mapping:
    if isinstance(values, ast.Dict):
        return {
            key.value: value for key, value in zip(values.keys, values.values)
            if isinstance(key, ast.Constant)
        }
    return values if isinstance(values, Mapping) else {}


def validate_protection_keys(values: object, api: str) -> None:
    """Validate known literal keys during compilation and dynamic keys before queueing."""
    rules = _known_mapping(values)
    unknown = set(rules) - set(ProtectionSpec.__dataclass_fields__) - {"trailing"}
    trailing = _known_mapping(rules.get("trailing"))
    for key in set(trailing) - {"pct", "points", "activation_pct", "activation_points"}:
        unknown.add(f"trailing.{key}")
    if unknown:
        raise StrategyV2ContractError(
            f"strategyV2.apiCallInvalid:{api}:unsupportedArgument:{min(map(str, unknown))}"
        )


def _validate_initialize_context_params(tree: ast.AST) -> None:
    for node in tree.body if isinstance(tree, ast.Module) else ():
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) or node.name != "initialize":
            continue
        positional = [*node.args.posonlyargs, *node.args.args]
        context_name = positional[0].arg if positional else "context"
        for call in handler_calls(node):
            name, owner = _api_call_identity(call)
            if name == "set_default_protection" and owner in {"", context_name}:
                raise StrategyV2ContractError("strategyV2.aiDefaultProtectionInitializeUnsupported")
        for child in ast.walk(node):
            if (
                isinstance(child, ast.Attribute)
                and child.attr == "params"
                and isinstance(child.value, ast.Name)
                and child.value.id == context_name
            ):
                raise StrategyV2ContractError("strategyV2.initializeParamsUnavailable")


def _validate_global_call_names(tree: ast.AST) -> None:
    defined_names = (
        set(build_safe_builtins())
        | _RUNTIME_GLOBAL_CALL_NAMES
        | set(_UNSUPPORTED_STRATEGY_API_NAMES)
    )
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            defined_names.add(node.name)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
            defined_names.update(arg.arg for arg in node.args.posonlyargs)
            defined_names.update(arg.arg for arg in node.args.args)
            defined_names.update(arg.arg for arg in node.args.kwonlyargs)
            if node.args.vararg:
                defined_names.add(node.args.vararg.arg)
            if node.args.kwarg:
                defined_names.add(node.args.kwarg.arg)
        if isinstance(node, (ast.Assign, ast.AnnAssign, ast.NamedExpr)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            for target in targets:
                defined_names.update(_assigned_names(target))
        if isinstance(node, (ast.For, ast.AsyncFor, ast.comprehension)):
            defined_names.update(_assigned_names(node.target))
        if isinstance(node, ast.With):
            for item in node.items:
                if item.optional_vars is not None:
                    defined_names.update(_assigned_names(item.optional_vars))
        if isinstance(node, ast.ExceptHandler) and node.name:
            defined_names.add(node.name)
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            for alias in node.names:
                defined_names.add(alias.asname or alias.name.split(".")[0])

    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Name):
            continue
        call_name = node.func.id
        if call_name in defined_names:
            continue
        raise StrategyV2ContractError(
            f"strategyV2.apiCallInvalid:{call_name}:undefinedGlobal"
        )


def _assigned_names(node: ast.AST) -> set[str]:
    if isinstance(node, ast.Name):
        return {node.id}
    if isinstance(node, (ast.Tuple, ast.List)):
        output: set[str] = set()
        for item in node.elts:
            output.update(_assigned_names(item))
        return output
    return set()


def _collect_static_api_values(tree: ast.AST) -> dict[str, tuple[str, int | None]]:
    assignments: list[tuple[str, ast.AST]] = []
    for node in ast.walk(tree):
        if not isinstance(node, (ast.Assign, ast.AnnAssign)):
            continue
        targets = node.targets if isinstance(node, ast.Assign) else [node.target]
        for target in targets:
            key = _static_target_key(target)
            if key:
                assignments.append((key, node.value))
    values: dict[str, tuple[str, int | None]] = {}
    for _ in range(len(assignments) + 1):
        changed = False
        for key, value in assignments:
            resolved = _static_api_value(value, values)
            if resolved[0] != "unknown" and values.get(key) != resolved:
                values[key] = resolved
                changed = True
        if not changed:
            break
    return values


def _static_target_key(node: ast.AST) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if (
        isinstance(node, ast.Attribute)
        and isinstance(node.value, ast.Name)
        and node.value.id == "g"
    ):
        return f"g.{node.attr}"
    return ""


def _static_api_value(
    node: ast.AST | None,
    values: dict[str, tuple[str, int | None]],
) -> tuple[str, int | None]:
    if node is None:
        return "unknown", None
    if isinstance(node, ast.Constant):
        if isinstance(node.value, bool):
            return "boolean", None
        if isinstance(node.value, (int, float)):
            return "number", None
        if isinstance(node.value, str):
            raw = node.value.strip()
            if raw.startswith(_CANONICAL_SYMBOL_PREFIXES):
                return "symbol", None
            return "string", None
    if isinstance(node, ast.Name):
        if node.id == "context":
            return "context", None
        return values.get(node.id, ("unknown", None))
    if (
        isinstance(node, ast.Attribute)
        and isinstance(node.value, ast.Name)
        and node.value.id == "g"
    ):
        return values.get(f"g.{node.attr}", ("unknown", None))
    if isinstance(node, (ast.List, ast.Tuple, ast.Set)):
        items = [_static_api_value(item, values) for item in node.elts]
        if items and all(kind == "symbol" for kind, _ in items):
            return "symbols", len(items)
        return "collection", len(items)
    return "unknown", None


def _api_call_identity(node: ast.Call) -> tuple[str, str]:
    if isinstance(node.func, ast.Name):
        return node.func.id, ""
    if isinstance(node.func, ast.Attribute):
        owner = node.func.value.id if isinstance(node.func.value, ast.Name) else ""
        return node.func.attr, owner
    return "", ""


def _call_keywords(node: ast.Call) -> dict[str, ast.AST]:
    return {item.arg: item.value for item in node.keywords if item.arg}


def _literal_requested_frequencies(code: str) -> set[str]:
    """Return statically declared timeframe reads that verification can prove."""
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return set()
    requested: set[str] = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        call_name, call_owner = _api_call_identity(node)
        keywords = _call_keywords(node)
        value: ast.AST | None = None
        if call_name in {"get_history", "history"} and not call_owner:
            value = node.args[1] if len(node.args) > 1 else keywords.get("frequency")
        elif call_owner == "data" and call_name in {"history", "current"}:
            value = keywords.get("frequency")
        elif not call_owner and call_name in {
            "factor",
            "get_factors",
            "indicator",
        }:
            value = keywords.get("frequency")
        if isinstance(value, ast.Constant) and isinstance(value.value, str):
            requested.add(normalize_frequency(value.value))
    return requested


def _validate_order_call(
    node: ast.Call,
    call_name: str,
    static_values: dict[str, tuple[str, int | None]],
) -> None:
    required = _ORDER_API_ARGUMENTS[call_name]
    keywords = _call_keywords(node)
    if "protection" in keywords:
        validate_protection_keys(keywords["protection"], call_name)
    unsupported = sorted(set(keywords) - set(required) - _ORDER_API_OPTION_NAMES)
    if unsupported:
        raise StrategyV2ContractError(
            f"strategyV2.apiCallInvalid:{call_name}:unsupportedArgument:{unsupported[0]}"
        )
    if len(node.args) > 2:
        raise StrategyV2ContractError(
            f"strategyV2.apiCallInvalid:{call_name}:expectedSymbolAndValue"
        )
    for index, argument_name in enumerate(required):
        if index < len(node.args) and argument_name in keywords:
            raise StrategyV2ContractError(
                f"strategyV2.apiCallInvalid:{call_name}:duplicateArgument:{argument_name}"
            )
        if index >= len(node.args) and argument_name not in keywords:
            raise StrategyV2ContractError(
                f"strategyV2.apiCallInvalid:{call_name}:missingArgument:{argument_name}"
            )
    symbol_node = node.args[0] if node.args else keywords.get("symbol")
    value_node = node.args[1] if len(node.args) > 1 else keywords.get(required[1])
    symbol_kind, _ = _static_api_value(symbol_node, static_values)
    value_kind, _ = _static_api_value(value_node, static_values)
    if symbol_kind in {"context", "number", "boolean"} or value_kind in {
        "context",
        "symbol",
        "symbols",
    }:
        raise StrategyV2ContractError(
            f"strategyV2.apiCallInvalid:{call_name}:expectedSymbolAndValue"
        )


def _validate_get_history_call(
    node: ast.Call,
    call_name: str,
    static_values: dict[str, tuple[str, int | None]],
) -> None:
    keywords = _call_keywords(node)
    if "fields" in keywords:
        raise StrategyV2ContractError(
            f"strategyV2.apiCallInvalid:{call_name}:unsupportedArgument:fields"
        )
    if len(node.args) > 4:
        raise StrategyV2ContractError(
            f"strategyV2.apiCallInvalid:{call_name}:expectedCountFirst"
        )
    positional_names = ("count", "frequency", "field", "security_list")
    for index, name in enumerate(positional_names):
        if len(node.args) > index and name in keywords:
            raise StrategyV2ContractError(
                f"strategyV2.apiCallInvalid:{call_name}:duplicateArgument:{name}"
            )
    count_node = node.args[0] if node.args else keywords.get("count")
    if count_node is None:
        raise StrategyV2ContractError(
            f"strategyV2.apiCallInvalid:{call_name}:missingArgument:count"
        )
    count_kind, _ = _static_api_value(count_node, static_values)
    if count_kind in {"context", "string", "symbol", "symbols", "collection", "boolean"}:
        raise StrategyV2ContractError(
            f"strategyV2.apiCallInvalid:{call_name}:expectedCountFirst"
        )
    security_node = node.args[3] if len(node.args) > 3 else keywords.get("security_list")
    security_kind, _ = _static_api_value(security_node, static_values)
    if security_kind in {"context", "number", "boolean"}:
        raise StrategyV2ContractError(
            f"strategyV2.apiCallInvalid:{call_name}:invalidSecurityList"
        )


def _validate_data_history_call(
    node: ast.Call,
    static_values: dict[str, tuple[str, int | None]],
) -> None:
    keywords = _call_keywords(node)
    unsupported = set(keywords) - {"symbols", "count", "fields", "frequency"}
    if unsupported:
        name = sorted(unsupported)[0]
        raise StrategyV2ContractError(
            f"strategyV2.apiCallInvalid:data.history:unsupportedArgument:{name}"
        )
    if len(node.args) > 3:
        raise StrategyV2ContractError(
            "strategyV2.apiCallInvalid:data.history:expectedSymbolsThenCount"
        )
    positional_names = ("symbols", "count", "fields")
    for index, name in enumerate(positional_names):
        if len(node.args) > index and name in keywords:
            raise StrategyV2ContractError(
                f"strategyV2.apiCallInvalid:data.history:duplicateArgument:{name}"
            )
    symbols_node = node.args[0] if node.args else keywords.get("symbols")
    count_node = node.args[1] if len(node.args) > 1 else keywords.get("count")
    if symbols_node is None or count_node is None:
        raise StrategyV2ContractError(
            "strategyV2.apiCallInvalid:data.history:expectedSymbolsThenCount"
        )
    symbols_kind, _ = _static_api_value(symbols_node, static_values)
    count_kind, _ = _static_api_value(count_node, static_values)
    if symbols_kind in {"context", "number", "boolean"} or count_kind in {
        "context",
        "string",
        "symbol",
        "symbols",
        "collection",
        "boolean",
    }:
        raise StrategyV2ContractError(
            "strategyV2.apiCallInvalid:data.history:expectedSymbolsThenCount"
        )


def _history_call_returns_single_frame(
    node: ast.Call,
    call_name: str,
    call_owner: str,
    static_values: dict[str, tuple[str, int | None]],
) -> bool:
    keywords = _call_keywords(node)
    target_node: ast.AST | None = None
    if call_name in {"get_history", "history"} and call_owner == "":
        target_node = node.args[3] if len(node.args) > 3 else keywords.get("security_list")
    elif call_name == "history" and call_owner == "data":
        target_node = node.args[0] if node.args else keywords.get("symbols")
    kind, count = _static_api_value(target_node, static_values)
    return kind == "symbol" or (kind == "symbols" and count == 1)


def _assigned_name_for_call(tree: ast.AST, target_call: ast.Call) -> str:
    for node in ast.walk(tree):
        if not isinstance(node, (ast.Assign, ast.AnnAssign)) or node.value is not target_call:
            continue
        targets = node.targets if isinstance(node, ast.Assign) else [node.target]
        if len(targets) == 1 and isinstance(targets[0], ast.Name):
            return targets[0].id
    return ""


def is_strategy_v2_code(code: str) -> bool:
    raw = str(code or "")
    return "def initialize(" in raw and "context.set_universe(" in raw and any(
        token in raw for token in ("context.subscribe(", "run_daily(", "run_weekly(", "run_monthly(")
    )


def _parse_many(values: object) -> list[InstrumentSpec]:
    if values is None:
        return []
    if isinstance(values, str):
        values = [values]
    if isinstance(values, dict):
        values = list(values.keys())
    try:
        raw_values = list(values)
    except TypeError:
        raw_values = [values]
    unique: dict[str, InstrumentSpec] = {}
    for value in raw_values:
        if is_index_reference(value):
            continue
        item = parse_instrument(value)
        unique[item.key] = item
    return list(unique.values())


def _schedule_callback(args: tuple[Any, ...], kwargs: dict[str, Any]) -> tuple[str, str]:
    callback = kwargs.get("callback")
    for value in args:
        if callable(value):
            callback = value
            break
    if not callable(callback):
        raise StrategyV2ContractError("strategyV2.scheduleCallbackRequired")
    return str(getattr(callback, "__name__", "scheduled")), str(kwargs.get("time") or "")


def _discover_dependencies(code: str) -> tuple[set[str], set[str]]:
    factors: set[str] = set()
    fundamentals: set[str] = set()
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return factors, fundamentals
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        name = ""
        if isinstance(node.func, ast.Name):
            name = node.func.id
        elif isinstance(node.func, ast.Attribute):
            name = node.func.attr
        if name not in {"indicator", "factor", "get_factors", "get_fundamentals"}:
            continue
        dependency_arg = 1 if name == "get_factors" else 0
        literals = _literal_strings(node.args[dependency_arg]) if len(node.args) > dependency_arg else []
        if name == "get_fundamentals":
            fundamentals.update(literals)
            continue
        for literal in literals:
            try:
                definition = get_factor(literal.lower())
            except FactorError:
                factors.add(literal)
                continue
            if definition.factor_type == "fundamental":
                fundamentals.update(field.upper() for field in definition.required_fields)
            else:
                factors.add(literal)
    return factors, fundamentals


def _literal_strings(node: ast.AST) -> list[str]:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return [node.value.strip().upper()]
    if isinstance(node, (ast.List, ast.Tuple, ast.Set)):
        values: list[str] = []
        for item in node.elts:
            values.extend(_literal_strings(item))
        return values
    return []

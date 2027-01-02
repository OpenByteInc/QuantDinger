"""Built-in technical and point-in-time fundamental factors."""

from __future__ import annotations

import math
from dataclasses import asdict, dataclass, field
from typing import Any, Callable, Mapping, Optional

import numpy as np
import pandas as pd


_ZERO_EPS = 1e-12


class FactorError(ValueError):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class FactorDefinition:
    factor_id: str
    version: str
    name_i18n_key: str
    description_i18n_key: str
    category: str
    factor_type: str
    required_fields: tuple[str, ...]
    default_params: dict[str, Any] = field(default_factory=dict)
    parameter_schema: dict[str, dict[str, Any]] = field(default_factory=dict)
    direction_hint: str = "neutral"
    supported_contexts: tuple[str, ...] = ("portfolio",)
    default_warmup_bars: int = 0
    compute: Callable[[pd.DataFrame, Mapping[str, Any]], float] = field(repr=False, compare=False, default=None)

    def metadata(self) -> dict:
        value = asdict(self)
        value.pop("compute", None)
        return value


def _int_param(params: Mapping[str, Any], key: str, default: int) -> int:
    value = params.get(key)
    if isinstance(value, bool) or value is None:
        return default
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return default
    return parsed if parsed >= 1 else default


def _technical_warmup(factor_id: str, params: Mapping[str, Any]) -> int:
    period = _int_param(params, "period", 1)
    if factor_id in {
        "momentum",
        "roc",
        "rsi",
        "realized_volatility",
        "downside_volatility",
        "skewness",
        "kurtosis",
        "mfi",
        "supertrend",
        "force_index",
        "amihud_illiquidity",
    }:
        return period + 1
    if factor_id == "ema_slope":
        return period + _int_param(params, "slope_period", 1)
    if factor_id == "macd":
        return max(
            _int_param(params, "fast_period", 12),
            _int_param(params, "slow_period", 26),
        ) + _int_param(params, "signal_period", 9)
    if factor_id == "stochastic":
        return period + _int_param(params, "smooth_k", 1) + _int_param(params, "smooth_d", 1) - 2
    if factor_id == "trix":
        return period * 3 + 1
    if factor_id == "dema":
        return period * 2
    if factor_id == "tema":
        return period * 3
    if factor_id == "zlema":
        return period + max(1, (period - 1) // 2)
    if factor_id == "hma":
        return period + int(math.sqrt(period))
    if factor_id == "keltner_channels":
        return max(period, _int_param(params, "atr_period", 10))
    if factor_id in {"cmo", "efficiency_ratio", "kama", "ulcer_index", "choppiness", "vortex"}:
        return period + 1
    if factor_id in {"ppo", "awesome_oscillator"}:
        return max(_int_param(params, "fast_period", 2), _int_param(params, "slow_period", period))
    if factor_id == "ultimate_oscillator":
        return (
            max(
                _int_param(params, "fast_period", 7),
                _int_param(params, "medium_period", 14),
                _int_param(params, "slow_period", 28),
            )
            + 1
        )
    if factor_id == "tsi":
        return _int_param(params, "slow_period", 25) + _int_param(params, "fast_period", 13) + 1
    if factor_id == "adx":
        return period * 2
    if factor_id == "chaikin_oscillator":
        return max(_int_param(params, "fast_period", 3), _int_param(params, "slow_period", 10))
    if factor_id in {"obv", "ad_line"}:
        return period + 1
    return max(1, period)


def _technical(
    factor_id: str,
    category: str,
    fields: tuple[str, ...],
    params: dict,
    direction: str,
    compute: Callable,
) -> FactorDefinition:
    return FactorDefinition(
        factor_id=factor_id,
        version="1.0.0",
        name_i18n_key=f"factor.{factor_id}.name",
        description_i18n_key=f"factor.{factor_id}.description",
        category=category,
        factor_type="technical",
        required_fields=fields,
        default_params=params,
        parameter_schema=_parameter_schema(factor_id, params),
        direction_hint=direction,
        supported_contexts=("cta", "portfolio"),
        default_warmup_bars=_technical_warmup(factor_id, params),
        compute=compute,
    )


_OUTPUT_OPTIONS = {
    "ad_line": ("value", "slope"),
    "adx": ("adx", "plus_di", "minus_di"),
    "aroon": ("up", "down", "oscillator"),
    "bollinger_bands": ("upper", "middle", "lower", "bandwidth", "position"),
    "donchian_channels": ("upper", "middle", "lower", "position"),
    "elder_ray": ("bull", "bear"),
    "kdj": ("k", "d", "j"),
    "keltner_channels": ("upper", "middle", "lower", "position"),
    "macd": ("line", "signal", "histogram"),
    "obv": ("value", "slope"),
    "stochastic": ("k", "d"),
    "supertrend": ("direction", "line"),
    "vwap": ("value", "distance"),
    "vortex": ("plus", "minus", "oscillator"),
}


def _parameter_schema(factor_id: str, params: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    schema: dict[str, dict[str, Any]] = {}
    for key, value in params.items():
        if key == "output" and factor_id in _OUTPUT_OPTIONS:
            schema[key] = {"type": "enum", "options": list(_OUTPUT_OPTIONS[factor_id])}
        elif isinstance(value, bool):
            schema[key] = {"type": "boolean"}
        elif isinstance(value, int):
            schema[key] = {"type": "integer", "minimum": 1, "maximum": 5000, "step": 1}
        elif isinstance(value, float):
            schema[key] = {"type": "number", "minimum": 0.000001, "step": 0.1}
        else:
            schema[key] = {"type": "string"}
    return schema


def _fundamental(
    factor_id: str,
    category: str,
    fields: tuple[str, ...],
    direction: str,
    compute: Callable,
) -> FactorDefinition:
    return FactorDefinition(
        factor_id=factor_id,
        version="1.0.0",
        name_i18n_key=f"factor.{factor_id}.name",
        description_i18n_key=f"factor.{factor_id}.description",
        category=category,
        factor_type="fundamental",
        required_fields=fields,
        default_params={},
        direction_hint=direction,
        supported_contexts=("portfolio",),
        compute=compute,
    )


_FACTORS = {
    definition.factor_id: definition
    for definition in (
        _technical("sma", "trend", ("close",), {"period": 20}, "neutral", lambda f, p: _sma(f, p)),
        _technical("ema", "trend", ("close",), {"period": 20}, "neutral", lambda f, p: _ema(f, p)),
        _technical(
            "sma_distance",
            "trend",
            ("close",),
            {"period": 20},
            "higher_is_bullish",
            lambda f, p: _ma_distance(f, p, exponential=False),
        ),
        _technical(
            "ema_distance",
            "trend",
            ("close",),
            {"period": 20},
            "higher_is_bullish",
            lambda f, p: _ma_distance(f, p, exponential=True),
        ),
        _technical("momentum", "momentum", ("close",), {"period": 60}, "higher_is_bullish", lambda f, p: _return(f, p)),
        _technical("roc", "momentum", ("close",), {"period": 12}, "higher_is_bullish", lambda f, p: _return(f, p)),
        _technical("rsi", "momentum", ("close",), {"period": 14}, "neutral", lambda f, p: _rsi(f, p)),
        _technical(
            "macd",
            "trend",
            ("close",),
            {"fast_period": 12, "slow_period": 26, "signal_period": 9, "output": "histogram"},
            "higher_is_bullish",
            lambda f, p: _macd(f, p),
        ),
        _technical(
            "bollinger_bands",
            "volatility",
            ("close",),
            {"period": 20, "stddev": 2.0, "output": "position"},
            "neutral",
            lambda f, p: _bollinger(f, p),
        ),
        _technical(
            "stochastic",
            "momentum",
            ("high", "low", "close"),
            {"period": 14, "smooth_k": 3, "smooth_d": 3, "output": "k"},
            "neutral",
            lambda f, p: _stochastic(f, p),
        ),
        _technical(
            "kdj",
            "momentum",
            ("high", "low", "close"),
            {"period": 9, "k_period": 3, "d_period": 3, "output": "j"},
            "neutral",
            lambda f, p: _kdj(f, p),
        ),
        _technical("cci", "momentum", ("high", "low", "close"), {"period": 20}, "neutral", lambda f, p: _cci(f, p)),
        _technical(
            "williams_r",
            "momentum",
            ("high", "low", "close"),
            {"period": 14},
            "neutral",
            lambda f, p: _williams_r(f, p),
        ),
        _technical(
            "mfi", "volume", ("high", "low", "close", "volume"), {"period": 14}, "neutral", lambda f, p: _mfi(f, p)
        ),
        _technical(
            "adx",
            "trend",
            ("high", "low", "close"),
            {"period": 14, "output": "adx"},
            "neutral",
            lambda f, p: _adx(f, p),
        ),
        _technical(
            "aroon",
            "trend",
            ("high", "low"),
            {"period": 25, "output": "oscillator"},
            "higher_is_bullish",
            lambda f, p: _aroon(f, p),
        ),
        _technical("trix", "trend", ("close",), {"period": 15}, "higher_is_bullish", lambda f, p: _trix(f, p)),
        _technical(
            "supertrend",
            "trend",
            ("high", "low", "close"),
            {"period": 10, "multiplier": 3.0, "output": "direction"},
            "higher_is_bullish",
            lambda f, p: _supertrend(f, p),
        ),
        _technical("atr", "volatility", ("high", "low", "close"), {"period": 14}, "neutral", lambda f, p: _atr(f, p)),
        _technical(
            "realized_volatility",
            "risk",
            ("close",),
            {"period": 20},
            "lower_is_bullish",
            lambda f, p: _realized_vol(f, p),
        ),
        _technical("skewness", "risk", ("close",), {"period": 20}, "neutral", lambda f, p: _skewness(f, p)),
        _technical("kurtosis", "risk", ("close",), {"period": 20}, "lower_is_bullish", lambda f, p: _kurtosis(f, p)),
        _technical(
            "ema_slope",
            "trend",
            ("close",),
            {"period": 20, "slope_period": 5},
            "higher_is_bullish",
            lambda f, p: _ema_slope(f, p),
        ),
        _technical(
            "atr_pct", "risk", ("high", "low", "close"), {"period": 14}, "lower_is_bullish", lambda f, p: _atr_pct(f, p)
        ),
        _technical(
            "downside_volatility",
            "risk",
            ("close",),
            {"period": 20},
            "lower_is_bullish",
            lambda f, p: _downside_volatility(f, p),
        ),
        _technical(
            "max_drawdown", "risk", ("close",), {"period": 60}, "higher_is_bullish", lambda f, p: _max_drawdown(f, p)
        ),
        _technical(
            "donchian_channels",
            "volatility",
            ("high", "low", "close"),
            {"period": 20, "output": "position"},
            "neutral",
            lambda f, p: _donchian(f, p),
        ),
        _technical(
            "keltner_channels",
            "volatility",
            ("high", "low", "close"),
            {"period": 20, "atr_period": 10, "multiplier": 2.0, "output": "position"},
            "neutral",
            lambda f, p: _keltner(f, p),
        ),
        _technical(
            "volume_zscore",
            "liquidity",
            ("volume",),
            {"period": 20},
            "neutral",
            lambda f, p: _zscore_last(f["volume"], p),
        ),
        _technical(
            "volume_ratio",
            "liquidity",
            ("volume",),
            {"period": 20},
            "higher_is_bullish",
            lambda f, p: _volume_ratio(f, p),
        ),
        _technical(
            "mean_reversion_zscore",
            "reversal",
            ("close",),
            {"period": 20},
            "lower_is_bullish",
            lambda f, p: _zscore_last(f["close"], p),
        ),
        _technical(
            "turnover_proxy",
            "liquidity",
            ("close", "volume"),
            {"period": 20},
            "higher_is_bullish",
            lambda f, p: _turnover(f, p),
        ),
        _technical(
            "obv",
            "volume",
            ("close", "volume"),
            {"period": 20, "output": "slope"},
            "higher_is_bullish",
            lambda f, p: _obv(f, p),
        ),
        _technical(
            "ad_line",
            "volume",
            ("high", "low", "close", "volume"),
            {"period": 20, "output": "slope"},
            "higher_is_bullish",
            lambda f, p: _ad_line(f, p),
        ),
        _technical(
            "chaikin_oscillator",
            "volume",
            ("high", "low", "close", "volume"),
            {"fast_period": 3, "slow_period": 10},
            "higher_is_bullish",
            lambda f, p: _chaikin(f, p),
        ),
        _technical(
            "vwap",
            "volume",
            ("high", "low", "close", "volume"),
            {"period": 20, "output": "distance"},
            "higher_is_bullish",
            lambda f, p: _vwap(f, p),
        ),
        _technical(
            "cmf",
            "volume",
            ("high", "low", "close", "volume"),
            {"period": 20},
            "higher_is_bullish",
            lambda f, p: _cmf(f, p),
        ),
        _technical("dema", "trend", ("close",), {"period": 20}, "neutral", lambda f, p: _dema(f, p)),
        _technical("tema", "trend", ("close",), {"period": 20}, "neutral", lambda f, p: _tema(f, p)),
        _technical("zlema", "trend", ("close",), {"period": 20}, "neutral", lambda f, p: _zlema(f, p)),
        _technical("hma", "trend", ("close",), {"period": 20}, "neutral", lambda f, p: _hma(f, p)),
        _technical(
            "kama",
            "trend",
            ("close",),
            {"period": 10, "fast_period": 2, "slow_period": 30},
            "neutral",
            lambda f, p: _kama(f, p),
        ),
        _technical(
            "ppo",
            "momentum",
            ("close",),
            {"fast_period": 12, "slow_period": 26},
            "higher_is_bullish",
            lambda f, p: _ppo(f, p),
        ),
        _technical("cmo", "momentum", ("close",), {"period": 14}, "neutral", lambda f, p: _cmo(f, p)),
        _technical(
            "awesome_oscillator",
            "momentum",
            ("high", "low"),
            {"fast_period": 5, "slow_period": 34},
            "higher_is_bullish",
            lambda f, p: _awesome_oscillator(f, p),
        ),
        _technical(
            "ultimate_oscillator",
            "momentum",
            ("high", "low", "close"),
            {"fast_period": 7, "medium_period": 14, "slow_period": 28},
            "neutral",
            lambda f, p: _ultimate_oscillator(f, p),
        ),
        _technical(
            "tsi", "momentum", ("close",), {"slow_period": 25, "fast_period": 13}, "neutral", lambda f, p: _tsi(f, p)
        ),
        _technical(
            "vortex",
            "trend",
            ("high", "low", "close"),
            {"period": 14, "output": "oscillator"},
            "higher_is_bullish",
            lambda f, p: _vortex(f, p),
        ),
        _technical(
            "choppiness",
            "trend",
            ("high", "low", "close"),
            {"period": 14},
            "lower_is_bullish",
            lambda f, p: _choppiness(f, p),
        ),
        _technical(
            "efficiency_ratio",
            "trend",
            ("close",),
            {"period": 10},
            "higher_is_bullish",
            lambda f, p: _efficiency_ratio(f, p),
        ),
        _technical(
            "elder_ray",
            "momentum",
            ("high", "low", "close"),
            {"period": 13, "output": "bull"},
            "neutral",
            lambda f, p: _elder_ray(f, p),
        ),
        _technical(
            "force_index",
            "volume",
            ("close", "volume"),
            {"period": 13},
            "higher_is_bullish",
            lambda f, p: _force_index(f, p),
        ),
        _technical(
            "ulcer_index", "risk", ("close",), {"period": 14}, "lower_is_bullish", lambda f, p: _ulcer_index(f, p)
        ),
        _technical(
            "parkinson_volatility",
            "risk",
            ("high", "low"),
            {"period": 20},
            "lower_is_bullish",
            lambda f, p: _parkinson_volatility(f, p),
        ),
        _technical(
            "garman_klass_volatility",
            "risk",
            ("open", "high", "low", "close"),
            {"period": 20},
            "lower_is_bullish",
            lambda f, p: _garman_klass_volatility(f, p),
        ),
        _technical(
            "amihud_illiquidity",
            "liquidity",
            ("close", "volume"),
            {"period": 20},
            "lower_is_bullish",
            lambda f, p: _amihud_illiquidity(f, p),
        ),
        _fundamental(
            "market_cap", "size", ("market_cap",), "lower_is_bullish", lambda f, p: _last_value(f, "market_cap")
        ),
        _fundamental(
            "earnings_yield",
            "valuation",
            ("net_income", "market_cap"),
            "higher_is_bullish",
            lambda f, p: _ratio_last(f, "net_income", "market_cap"),
        ),
        _fundamental(
            "book_to_price",
            "valuation",
            ("shareholder_equity", "market_cap"),
            "higher_is_bullish",
            lambda f, p: _ratio_last(f, "shareholder_equity", "market_cap"),
        ),
        _fundamental(
            "return_on_equity",
            "quality",
            ("net_income", "shareholder_equity"),
            "higher_is_bullish",
            lambda f, p: _ratio_last(f, "net_income", "shareholder_equity"),
        ),
        _fundamental(
            "revenue_growth",
            "growth",
            ("revenue_growth",),
            "higher_is_bullish",
            lambda f, p: _last_value(f, "revenue_growth"),
        ),
        _fundamental(
            "debt_to_equity",
            "quality",
            ("total_debt", "shareholder_equity"),
            "lower_is_bullish",
            lambda f, p: _ratio_last(f, "total_debt", "shareholder_equity"),
        ),
        _fundamental(
            "free_cash_flow_yield",
            "cashflow",
            ("free_cash_flow", "market_cap"),
            "higher_is_bullish",
            lambda f, p: _ratio_last(f, "free_cash_flow", "market_cap"),
        ),
        _fundamental(
            "return_on_assets",
            "quality",
            ("net_income", "total_assets"),
            "higher_is_bullish",
            lambda f, p: _ratio_last(f, "net_income", "total_assets"),
        ),
        _fundamental(
            "gross_margin",
            "quality",
            ("gross_profit", "revenue"),
            "higher_is_bullish",
            lambda f, p: _ratio_last(f, "gross_profit", "revenue"),
        ),
        _fundamental(
            "operating_margin",
            "quality",
            ("operating_income", "revenue"),
            "higher_is_bullish",
            lambda f, p: _ratio_last(f, "operating_income", "revenue"),
        ),
        _fundamental(
            "net_margin",
            "quality",
            ("net_income", "revenue"),
            "higher_is_bullish",
            lambda f, p: _ratio_last(f, "net_income", "revenue"),
        ),
        _fundamental(
            "current_ratio",
            "quality",
            ("current_assets", "current_liabilities"),
            "neutral",
            lambda f, p: _ratio_last(f, "current_assets", "current_liabilities"),
        ),
        _fundamental(
            "cash_ratio",
            "quality",
            ("cash_and_equivalents", "current_liabilities"),
            "neutral",
            lambda f, p: _ratio_last(f, "cash_and_equivalents", "current_liabilities"),
        ),
        _fundamental(
            "liabilities_to_assets",
            "quality",
            ("total_liabilities", "total_assets"),
            "lower_is_bullish",
            lambda f, p: _ratio_last(f, "total_liabilities", "total_assets"),
        ),
        _fundamental(
            "asset_turnover",
            "quality",
            ("revenue", "total_assets"),
            "higher_is_bullish",
            lambda f, p: _ratio_last(f, "revenue", "total_assets"),
        ),
        _fundamental(
            "operating_cash_flow_yield",
            "cashflow",
            ("operating_cash_flow", "market_cap"),
            "higher_is_bullish",
            lambda f, p: _ratio_last(f, "operating_cash_flow", "market_cap"),
        ),
        _fundamental(
            "sales_yield",
            "valuation",
            ("revenue", "market_cap"),
            "higher_is_bullish",
            lambda f, p: _ratio_last(f, "revenue", "market_cap"),
        ),
        _fundamental(
            "earnings_per_share",
            "quality",
            ("earnings_per_share",),
            "neutral",
            lambda f, p: _last_value(f, "earnings_per_share"),
        ),
    )
}


def list_factors(*, category: str = "", factor_type: str = "") -> list[dict]:
    values = []
    for definition in _FACTORS.values():
        if category and definition.category != category:
            continue
        if factor_type and definition.factor_type != factor_type:
            continue
        values.append(definition.metadata())
    return sorted(values, key=lambda item: (item["factor_type"], item["category"], item["factor_id"]))


def get_factor(factor_id: str) -> FactorDefinition:
    definition = _FACTORS.get(str(factor_id or "").strip())
    if definition is None:
        raise FactorError("factor.notFound")
    return definition


def factor_warmup_bars(factor_id: str, params: Optional[Mapping[str, Any]] = None) -> int:
    definition = get_factor(factor_id)
    if definition.factor_type != "technical":
        return definition.default_warmup_bars
    merged = {**definition.default_params, **dict(params or {})}
    return _technical_warmup(definition.factor_id, merged)


def compute_factor(factor_id: str, frame: pd.DataFrame, params: Optional[Mapping[str, Any]] = None) -> float:
    definition = get_factor(factor_id)
    if not isinstance(frame, pd.DataFrame) or frame.empty:
        raise FactorError("factor.noData")
    missing = set(definition.required_fields) - set(frame.columns)
    if missing:
        raise FactorError("factor.missingFields")
    merged = {**definition.default_params, **dict(params or {})}
    try:
        value = float(definition.compute(frame, merged))
    except FactorError:
        raise
    except Exception as exc:
        raise FactorError("factor.computeFailed") from exc
    return value if math.isfinite(value) else float("nan")


def compute_panel_factor(
    factor_id: str,
    panel: Mapping[str, pd.DataFrame],
    params: Optional[Mapping[str, Any]] = None,
) -> dict[str, float]:
    if not isinstance(panel, Mapping):
        raise FactorError("factor.panelMustBeMapping")
    if not panel:
        return {}
    definition = get_factor(factor_id)
    required = set(definition.required_fields)
    merged = {**definition.default_params, **dict(params or {})}

    # Fast 2D vectorized batch path for aligned finite float64 panels.
    batch_result = _try_compute_panel_batch(definition.factor_id, panel, required, merged)
    if batch_result is not None:
        return batch_result

    output: dict[str, float] = {}
    for symbol, frame in panel.items():
        if not isinstance(frame, pd.DataFrame) or frame.empty:
            continue
        if required and not required.issubset(frame.columns):
            continue
        try:
            value = float(definition.compute(frame, merged))
        except FactorError as exc:
            if exc.code in {"factor.noData", "factor.missingFields", "factor.insufficientHistory"}:
                continue
            raise
        except Exception as exc:
            raise FactorError("factor.computeFailed") from exc
        if math.isfinite(value):
            output[str(symbol)] = value
    return output


def _period(params: Mapping[str, Any], key: str = "period", minimum: int = 2) -> int:
    raw = params.get(key)
    if isinstance(raw, bool):
        raise FactorError("factor.invalidParameter")
    try:
        value = int(raw or minimum)
    except (TypeError, ValueError) as exc:
        raise FactorError("factor.invalidParameter") from exc
    if value < minimum or value > 5000:
        raise FactorError("factor.invalidParameter")
    return value


def _numeric_array(series: pd.Series) -> np.ndarray:
    if isinstance(series.dtype, np.dtype) and series.dtype == np.float64:
        arr = series.to_numpy(copy=False)
        if bool(np.isfinite(arr).all()):
            return arr
        return arr[np.isfinite(arr)]
    cleaned = pd.to_numeric(series, errors="coerce").to_numpy(dtype=np.float64, na_value=np.nan)
    return cleaned[np.isfinite(cleaned)]


def _tail_or_clean(series: pd.Series, count: int) -> np.ndarray | None:
    """Return the trailing `count` finite values in O(count) when finite, else full filtered array."""
    if isinstance(series.dtype, np.dtype) and series.dtype == np.float64:
        arr = series.to_numpy(copy=False)
        if arr.size >= count:
            tail = arr[-count:]
            if bool(np.isfinite(tail).all()):
                return tail
        return arr[np.isfinite(arr)]
    return _numeric_array(series)


def _numeric(series: pd.Series) -> pd.Series:
    if isinstance(series.dtype, np.dtype) and series.dtype == np.float64:
        arr = series.to_numpy(copy=False)
        valid = np.isfinite(arr)
        if bool(valid.all()):
            return series
        return series.iloc[np.flatnonzero(valid)]
    return pd.to_numeric(series, errors="coerce").replace([np.inf, -np.inf], np.nan).dropna()


def _require_array(series: pd.Series, count: int) -> np.ndarray:
    arr = _numeric_array(series)
    if arr.size < count:
        raise FactorError("factor.insufficientHistory")
    return arr


def _return(frame: pd.DataFrame, params: Mapping[str, Any]) -> float:
    period = _period(params)
    values = _tail_or_clean(frame["close"], period + 1)
    if values.size <= period:
        raise FactorError("factor.insufficientHistory")
    return float(values[-1] / values[-period - 1] - 1.0)


def _realized_vol(frame: pd.DataFrame, params: Mapping[str, Any]) -> float:
    period = _period(params)
    values = _tail_or_clean(frame["close"], period + 1)
    if values.size <= period:
        raise FactorError("factor.insufficientHistory")
    tail = values[-(period + 1) :]
    returns = tail[1:] / tail[:-1] - 1.0
    return float(np.std(returns, ddof=1) * math.sqrt(252.0))


def _skewness(frame: pd.DataFrame, params: Mapping[str, Any]) -> float:
    period = _period(params)
    returns = _require(frame["close"], period + 1).pct_change().dropna()
    if len(returns) < period:
        raise FactorError("factor.insufficientHistory")
    return float(returns.iloc[-period:].skew())


def _kurtosis(frame: pd.DataFrame, params: Mapping[str, Any]) -> float:
    period = _period(params)
    returns = _require(frame["close"], period + 1).pct_change().dropna()
    if len(returns) < period:
        raise FactorError("factor.insufficientHistory")
    return float(returns.iloc[-period:].kurt())


def _ema_slope(frame: pd.DataFrame, params: Mapping[str, Any]) -> float:
    period = _period(params)
    slope_period = _period(params, "slope_period", minimum=1)
    arr = _require_array(frame["close"], period + slope_period)
    ema = _ema_array(arr, period)
    base = float(ema[-slope_period - 1])
    return float(ema[-1] / base - 1.0) if base else float("nan")


def _atr_pct(frame: pd.DataFrame, params: Mapping[str, Any]) -> float:
    clean_close = _numeric_array(frame["close"])
    if clean_close.size == 0:
        raise FactorError("factor.insufficientHistory")
    last_close = float(clean_close[-1])
    return float(_atr(frame, params) / last_close) if last_close else float("nan")


def _zscore_last(series: pd.Series, params: Mapping[str, Any]) -> float:
    period = _period(params)
    values = _tail_or_clean(series, period)
    if values.size < period:
        raise FactorError("factor.insufficientHistory")
    window = values[-period:]
    std = float(np.std(window, ddof=1))
    return float((window[-1] - float(np.mean(window))) / std) if std > 0.0 else 0.0


def _turnover(frame: pd.DataFrame, params: Mapping[str, Any]) -> float:
    period = _period(params)
    close = _tail_or_clean(frame["close"], period)
    volume = _tail_or_clean(frame["volume"], period)
    if close.size == frame["close"].size and volume.size == frame["volume"].size and close.size >= period:
        prod = close[-period:] * volume[-period:]
        return float(np.mean(prod))
    raw_close = pd.to_numeric(frame["close"], errors="coerce").to_numpy(dtype=np.float64, na_value=np.nan)
    raw_vol = pd.to_numeric(frame["volume"], errors="coerce").to_numpy(dtype=np.float64, na_value=np.nan)
    with np.errstate(invalid="ignore", over="ignore"):
        prod_all = raw_close * raw_vol
    values = prod_all[np.isfinite(prod_all)]
    if values.size < period:
        raise FactorError("factor.insufficientHistory")
    return float(np.mean(values[-period:]))


def _ratio_last(frame: pd.DataFrame, numerator: str, denominator: str) -> float:
    numerator_value = _last_value(frame, numerator)
    denominator_value = _last_value(frame, denominator)
    return numerator_value / denominator_value if denominator_value else float("nan")


def _growth_last(frame: pd.DataFrame, field: str) -> float:
    values = _numeric_array(frame[field])
    if values.size < 2:
        raise FactorError("factor.insufficientHistory")
    previous = float(values[-2])
    return float(values[-1] / previous - 1.0) if previous else float("nan")


def _last_value(frame: pd.DataFrame, field: str) -> float:
    series = frame[field]
    if isinstance(series.dtype, np.dtype) and series.dtype == np.float64:
        arr = series.to_numpy(copy=False)
        if arr.size == 0 or not math.isfinite(float(arr[-1])):
            raise FactorError("factor.insufficientHistory")
        return float(arr[-1])
    values = pd.to_numeric(series, errors="coerce").replace([np.inf, -np.inf], np.nan)
    if values.empty or pd.isna(values.iloc[-1]):
        raise FactorError("factor.insufficientHistory")
    return float(values.iloc[-1])


def _positive_float(params: Mapping[str, Any], key: str, default: float) -> float:
    try:
        value = float(params.get(key, default))
    except (TypeError, ValueError) as exc:
        raise FactorError("factor.invalidParameter") from exc
    if not math.isfinite(value) or value <= 0:
        raise FactorError("factor.invalidParameter")
    return value


def _choice(params: Mapping[str, Any], key: str, allowed: set[str], default: str) -> str:
    value = str(params.get(key, default) or default).strip().lower()
    if value not in allowed:
        raise FactorError("factor.invalidParameter")
    return value


def _require(values: pd.Series, count: int) -> pd.Series:
    clean = _numeric(values)
    if len(clean) < count:
        raise FactorError("factor.insufficientHistory")
    return clean


def _ema_array(arr: np.ndarray, period: int) -> np.ndarray:
    """Compute EMA series starting at index `period - 1` from a finite 1D float64 array."""
    n = arr.size
    if n < period:
        raise FactorError("factor.insufficientHistory")
    seed = float(arr[:period].mean())
    if n == period:
        return np.array([seed], dtype=np.float64)
    mult = 2.0 / (period + 1.0)
    if n < 512:
        out = np.empty(n - period + 1, dtype=np.float64)
        out[0] = seed
        prev = seed
        for idx, val in enumerate(arr[period:].tolist(), 1):
            prev = (val - prev) * mult + prev
            out[idx] = prev
        return out
    buf = arr[period - 1 :].copy()
    buf[0] = seed
    return pd.Series(buf).ewm(alpha=mult, adjust=False).mean().to_numpy(copy=False)


def _ema_last(arr: np.ndarray, period: int) -> float:
    """Compute terminal EMA value from a finite 1D float64 array with zero heap churn."""
    n = arr.size
    if n < period:
        raise FactorError("factor.insufficientHistory")
    seed = float(arr[:period].mean())
    if n == period:
        return seed
    prev = seed
    mult = 2.0 / (period + 1.0)
    for val in arr[period:].tolist():
        prev = (val - prev) * mult + prev
    return prev


def _ema_values(values: pd.Series, period: int) -> pd.Series:
    arr = _numeric_array(values)
    ema = _ema_array(arr, period)
    output = np.full(arr.size, np.nan, dtype=np.float64)
    output[period - 1 :] = ema
    return pd.Series(output, dtype=np.float64)


def _sma(frame: pd.DataFrame, params: Mapping[str, Any]) -> float:
    period = _period(params)
    values = _tail_or_clean(frame["close"], period)
    if values.size < period:
        raise FactorError("factor.insufficientHistory")
    return float(np.mean(values[-period:]))


def _ema(frame: pd.DataFrame, params: Mapping[str, Any]) -> float:
    period = _period(params)
    arr = _require_array(frame["close"], period)
    return _ema_last(arr, period)


def _ma_distance(frame: pd.DataFrame, params: Mapping[str, Any], *, exponential: bool) -> float:
    period = _period(params)
    arr = _require_array(frame["close"], period)
    average = _ema_last(arr, period) if exponential else float(np.mean(arr[-period:]))
    latest = float(arr[-1])
    return latest / average - 1.0 if average else float("nan")


def _rsi(frame: pd.DataFrame, params: Mapping[str, Any]) -> float:
    period = _period(params)
    arr = _require_array(frame["close"], period + 1)
    deltas = np.diff(arr)
    gains = np.where(deltas > 0.0, deltas, 0.0)
    losses = np.where(deltas < 0.0, -deltas, 0.0)
    n = deltas.size
    if n == period:
        avg_gain = float(gains.mean())
        avg_loss = float(losses.mean())
    elif n < 512:
        p_minus_1 = period - 1
        avg_gain = float(gains[:period].mean())
        avg_loss = float(losses[:period].mean())
        for g_val, l_val in zip(gains[period:].tolist(), losses[period:].tolist()):
            avg_gain = (avg_gain * p_minus_1 + g_val) / period
            avg_loss = (avg_loss * p_minus_1 + l_val) / period
    else:
        g_buf = gains[period - 1 :].copy()
        l_buf = losses[period - 1 :].copy()
        g_buf[0] = float(gains[:period].mean())
        l_buf[0] = float(losses[:period].mean())
        alpha = 1.0 / float(period)
        avg_gain = float(pd.Series(g_buf).ewm(alpha=alpha, adjust=False).mean().iloc[-1])
        avg_loss = float(pd.Series(l_buf).ewm(alpha=alpha, adjust=False).mean().iloc[-1])
    if avg_loss <= 0.0:
        return 100.0
    return 100.0 - 100.0 / (1.0 + avg_gain / avg_loss)


def _macd(frame: pd.DataFrame, params: Mapping[str, Any]) -> float:
    fast = _period(params, "fast_period", minimum=2)
    slow = _period(params, "slow_period", minimum=2)
    signal = _period(params, "signal_period", minimum=2)
    if fast >= slow:
        raise FactorError("factor.invalidParameter")
    arr = _require_array(frame["close"], slow + signal - 1)
    fast_values = _ema_array(arr, fast)
    slow_values = _ema_array(arr, slow)
    line = fast_values[fast_values.size - slow_values.size :] - slow_values
    signal_value = _ema_last(line, signal)
    macd_value = float(line[-1])
    output = _choice(params, "output", {"line", "signal", "histogram"}, "histogram")
    if output == "line":
        return macd_value
    if output == "signal":
        return signal_value
    return macd_value - signal_value


def compute_bollinger_series(frame: pd.DataFrame, params: Mapping[str, Any]) -> pd.Series:
    """Compute causal prefix-equivalent values without rescanning every prefix."""
    merged = {**get_factor("bollinger_bands").default_params, **dict(params)}
    period = _period(merged)
    multiplier = _positive_float(merged, "stddev", 2.0)
    output = _choice(merged, "output", {"upper", "middle", "lower", "bandwidth", "position"}, "position")
    if "close" not in frame:
        raise FactorError("factor.missingFields")
    # Reindex by row position so repeated or non-monotone timestamps cannot leak a later close.
    values = _numeric(frame["close"].reset_index(drop=True))
    window = values.rolling(period, min_periods=period)
    middle = window.mean()
    deviation = multiplier * window.std(ddof=0)
    upper, lower = middle + deviation, middle - deviation
    if output == "upper":
        result = upper
    elif output == "middle":
        result = middle
    elif output == "lower":
        result = lower
    elif output == "bandwidth":
        result = (upper - lower) / middle.replace(0, np.nan)
    else:
        width = upper - lower
        result = ((values - lower) / width.where(width > 0)).where(width != 0, 0.5)
    # Scalar factors ignore invalid closes and retain the last valid window.
    aligned = result.reindex(pd.RangeIndex(len(frame)), method="ffill")
    return aligned.set_axis(frame.index).replace([np.inf, -np.inf], np.nan)


def _bollinger(frame: pd.DataFrame, params: Mapping[str, Any]) -> float:
    period = _period(params)
    multiplier = _positive_float(params, "stddev", 2.0)
    values = _tail_or_clean(frame["close"], period)
    if values.size < period:
        raise FactorError("factor.insufficientHistory")
    window = values[-period:]
    middle = float(np.mean(window))
    std = float(np.std(window, ddof=0))
    upper = middle + multiplier * std
    lower = middle - multiplier * std
    output = _choice(params, "output", {"upper", "middle", "lower", "bandwidth", "position"}, "position")
    if output == "upper":
        return upper
    if output == "middle":
        return middle
    if output == "lower":
        return lower
    if output == "bandwidth":
        return (upper - lower) / middle if middle else float("nan")
    return (float(values[-1]) - lower) / (upper - lower) if upper > lower else 0.5


def _raw_hlc(frame: pd.DataFrame) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    h = frame["high"]
    l = frame["low"]
    c = frame["close"]
    if (
        isinstance(h.dtype, np.dtype)
        and h.dtype == np.float64
        and isinstance(l.dtype, np.dtype)
        and l.dtype == np.float64
        and isinstance(c.dtype, np.dtype)
        and c.dtype == np.float64
    ):
        return (
            h.to_numpy(copy=False),
            l.to_numpy(copy=False),
            c.to_numpy(copy=False),
        )
    return (
        pd.to_numeric(h, errors="coerce").to_numpy(dtype=np.float64, na_value=np.nan),
        pd.to_numeric(l, errors="coerce").to_numpy(dtype=np.float64, na_value=np.nan),
        pd.to_numeric(c, errors="coerce").to_numpy(dtype=np.float64, na_value=np.nan),
    )


def _true_range_array(high: np.ndarray, low: np.ndarray, close: np.ndarray) -> np.ndarray:
    n = high.size
    if n == 0:
        return np.empty(0, dtype=np.float64)
    hl = high - low
    tr = np.empty(n, dtype=np.float64)
    tr[0] = hl[0]
    if n > 1:
        with np.errstate(invalid="ignore"):
            hc = np.abs(high[1:] - close[:-1])
            lc = np.abs(low[1:] - close[:-1])
            tr[1:] = np.fmax(hl[1:], np.fmax(hc, lc))
    return tr[~np.isnan(tr)]


def _true_range(frame: pd.DataFrame) -> pd.Series:
    high, low, close = _raw_hlc(frame)
    return pd.Series(_true_range_array(high, low, close), dtype=np.float64)


def _wilder_array(arr: np.ndarray, period: int) -> np.ndarray:
    n = arr.size
    if n < period:
        raise FactorError("factor.insufficientHistory")
    seed = float(arr[:period].mean())
    if n == period:
        return np.array([seed], dtype=np.float64)
    alpha = 1.0 / float(period)
    if n < 512:
        out = np.empty(n - period + 1, dtype=np.float64)
        out[0] = seed
        prev = seed
        p_minus_1 = period - 1
        for idx, val in enumerate(arr[period:].tolist(), 1):
            prev = (prev * p_minus_1 + val) / period
            out[idx] = prev
        return out
    buf = arr[period - 1 :].copy()
    buf[0] = seed
    return pd.Series(buf).ewm(alpha=alpha, adjust=False).mean().to_numpy(copy=False)


def _wilder_last(values: pd.Series | np.ndarray, period: int) -> float:
    arr = values if isinstance(values, np.ndarray) else _numeric_array(values)
    n = arr.size
    if n < period:
        raise FactorError("factor.insufficientHistory")
    result = float(arr[:period].mean())
    if n == period:
        return result
    p_minus_1 = period - 1
    for value in arr[period:].tolist():
        result = (result * p_minus_1 + value) / period
    return result


def _atr(frame: pd.DataFrame, params: Mapping[str, Any]) -> float:
    period = _period(params)
    high, low, close = _raw_hlc(frame)
    tr = _true_range_array(high, low, close)
    return _wilder_last(tr, period)


def _stochastic(frame: pd.DataFrame, params: Mapping[str, Any]) -> float:
    period = _period(params)
    smooth_k = _period(params, "smooth_k", minimum=1)
    smooth_d = _period(params, "smooth_d", minimum=1)
    required = period + smooth_k + smooth_d - 2
    if len(frame) < required:
        raise FactorError("factor.insufficientHistory")
    tail_len = min(len(frame), required)
    high = pd.to_numeric(frame["high"], errors="coerce").iloc[-tail_len:]
    low = pd.to_numeric(frame["low"], errors="coerce").iloc[-tail_len:]
    close = pd.to_numeric(frame["close"], errors="coerce").iloc[-tail_len:]
    highest = high.rolling(period).max()
    lowest = low.rolling(period).min()
    raw_k = 100.0 * (close - lowest) / (highest - lowest).replace(0, np.nan)
    k = raw_k.rolling(smooth_k).mean()
    d = k.rolling(smooth_d).mean()
    output = _choice(params, "output", {"k", "d"}, "k")
    value = d.iloc[-1] if output == "d" else k.iloc[-1]
    if not math.isfinite(float(value)):
        raise FactorError("factor.insufficientHistory")
    return float(value)


def _kdj(frame: pd.DataFrame, params: Mapping[str, Any]) -> float:
    period = _period(params)
    k_period = _period(params, "k_period", minimum=1)
    d_period = _period(params, "d_period", minimum=1)
    n = len(frame)
    if n < period:
        raise FactorError("factor.insufficientHistory")
    high, low, close = _raw_hlc(frame)
    if bool(np.isinf(high).any() or np.isinf(low).any()):
        # Rolling extrema treat infinity as missing; preserve the scalar contract.
        highs = [float(np.nanmax(high[max(0, i - period + 1) : i + 1])) for i in range(n)]
        lows = [float(np.nanmin(low[max(0, i - period + 1) : i + 1])) for i in range(n)]
    elif (
        n <= 128
        and period <= 32
        and bool(np.isfinite(high).all() and np.isfinite(low).all() and np.isfinite(close).all())
    ):
        h_list = high.tolist()
        l_list = low.tolist()
        c_list = close.tolist()
        k_value = 50.0
        d_value = 50.0
        km1 = k_period - 1
        dm1 = d_period - 1
        for index in range(period - 1, n):
            start = index - period + 1
            highest = max(h_list[start : index + 1])
            lowest = min(l_list[start : index + 1])
            rsv = 50.0 if highest <= lowest else (c_list[index] - lowest) / (highest - lowest) * 100.0
            k_value = (km1 * k_value + rsv) / k_period
            d_value = (dm1 * d_value + k_value) / d_period
        output = _choice(params, "output", {"k", "d", "j"}, "j")
        return {"k": k_value, "d": d_value, "j": 3.0 * k_value - 2.0 * d_value}[output]
    else:
        highs = pd.Series(high).rolling(period, min_periods=1).max().to_numpy(copy=False).tolist()
        lows = pd.Series(low).rolling(period, min_periods=1).min().to_numpy(copy=False).tolist()
    closes = close.tolist()
    k_value = 50.0
    d_value = 50.0
    km1 = k_period - 1
    dm1 = d_period - 1
    for index in range(period - 1, n):
        highest = highs[index]
        lowest = lows[index]
        c_val = closes[index]
        if math.isnan(highest) or math.isnan(lowest) or math.isnan(c_val):
            rsv = 50.0 if not (highest > lowest) else math.nan
        else:
            rsv = 50.0 if highest <= lowest else (c_val - lowest) / (highest - lowest) * 100.0
        k_value = (km1 * k_value + rsv) / k_period
        d_value = (dm1 * d_value + k_value) / d_period
    output = _choice(params, "output", {"k", "d", "j"}, "j")
    return {"k": k_value, "d": d_value, "j": 3.0 * k_value - 2.0 * d_value}[output]


def _cci(frame: pd.DataFrame, params: Mapping[str, Any]) -> float:
    period = _period(params)
    if len(frame) >= period:
        high, low, close = _raw_hlc(frame)
        if (
            bool(np.isfinite(high[-period:]).all())
            and bool(np.isfinite(low[-period:]).all())
            and bool(np.isfinite(close[-period:]).all())
        ):
            typical = (high[-period:] + low[-period:] + close[-period:]) / 3.0
            mean = float(np.mean(typical))
            deviation = float(np.mean(np.abs(typical - mean)))
            return (float(typical[-1]) - mean) / (0.015 * deviation) if deviation > 0.0 else 0.0
    typical_s = (
        pd.to_numeric(frame["high"], errors="coerce")
        + pd.to_numeric(frame["low"], errors="coerce")
        + pd.to_numeric(frame["close"], errors="coerce")
    ) / 3.0
    values = _require_array(typical_s, period)[-period:]
    mean = float(np.mean(values))
    deviation = float(np.mean(np.abs(values - mean)))
    return (float(values[-1]) - mean) / (0.015 * deviation) if deviation > 0.0 else 0.0


def _williams_r(frame: pd.DataFrame, params: Mapping[str, Any]) -> float:
    period = _period(params)
    if len(frame) < period:
        raise FactorError("factor.insufficientHistory")
    high, low, close = _raw_hlc(frame)
    clean_close = close[np.isfinite(close)]
    if clean_close.size == 0:
        raise FactorError("factor.insufficientHistory")
    high_win = high[-period:]
    low_win = low[-period:]
    high_max = float(np.nanmax(high_win)) if bool((~np.isnan(high_win)).any()) else float("nan")
    low_min = float(np.nanmin(low_win)) if bool((~np.isnan(low_win)).any()) else float("nan")
    last_close = float(clean_close[-1])
    if not (high_max > low_min):
        return -50.0
    return -100.0 * (high_max - last_close) / (high_max - low_min)


def _mfi(frame: pd.DataFrame, params: Mapping[str, Any]) -> float:
    period = _period(params)
    if len(frame) < period + 1:
        raise FactorError("factor.insufficientHistory")
    high, low, close = _raw_hlc(frame)
    if (
        bool(np.isfinite(high[-(period + 1) :]).all())
        and bool(np.isfinite(low[-(period + 1) :]).all())
        and bool(np.isfinite(close[-(period + 1) :]).all())
    ):
        typical = (high[-(period + 1) :] + low[-(period + 1) :] + close[-(period + 1) :]) / 3.0
        vol_s = pd.to_numeric(frame["volume"], errors="coerce").to_numpy(dtype=np.float64, na_value=np.nan)[
            -(period + 1) :
        ]
        vol_clean = np.where(np.isnan(vol_s), 0.0, vol_s)
        flow = typical * vol_clean
        diffs = np.diff(typical)
        positive = float(flow[1:][diffs > 0.0].sum())
        negative = float(flow[1:][diffs < 0.0].sum())
        if negative <= 0.0:
            return 100.0
        return 100.0 - 100.0 / (1.0 + positive / negative)
    typical_s = (
        pd.to_numeric(frame["high"], errors="coerce")
        + pd.to_numeric(frame["low"], errors="coerce")
        + pd.to_numeric(frame["close"], errors="coerce")
    ) / 3.0
    flow_s = typical_s * pd.to_numeric(frame["volume"], errors="coerce").fillna(0.0)
    direction = typical_s.diff()
    positive = float(flow_s.where(direction > 0, 0.0).iloc[-period:].sum())
    negative = float(flow_s.where(direction < 0, 0.0).iloc[-period:].sum())
    if negative <= 0.0:
        return 100.0
    return 100.0 - 100.0 / (1.0 + positive / negative)


def _adx_components(frame: pd.DataFrame, period: int) -> tuple[float, float, float]:
    n = len(frame)
    if n < period + 1:
        raise FactorError("factor.insufficientHistory")
    high, low, close = _raw_hlc(frame)
    all_finite = bool(np.isfinite(high).all() and np.isfinite(low).all() and np.isfinite(close).all())
    if all_finite:
        hl = high[1:] - low[1:]
        hc = np.abs(high[1:] - close[:-1])
        lc = np.abs(low[1:] - close[:-1])
        tr = np.maximum(hl, np.maximum(hc, lc))
        up = high[1:] - high[:-1]
        down = low[:-1] - low[1:]
        plus_dm = np.where((up > down) & (up > 0.0), up, 0.0)
        minus_dm = np.where((down > up) & (down > 0.0), down, 0.0)
    else:
        tr_list: list[float] = []
        plus_list: list[float] = []
        minus_list: list[float] = []
        for index in range(1, n):
            tr_list.append(
                max(
                    float(high[index] - low[index]),
                    abs(float(high[index] - close[index - 1])),
                    abs(float(low[index] - close[index - 1])),
                )
            )
            u = float(high[index] - high[index - 1])
            d = float(low[index - 1] - low[index])
            plus_list.append(u if u > d and u > 0 else 0.0)
            minus_list.append(d if d > u and d > 0 else 0.0)
        tr = np.array(tr_list, dtype=np.float64)
        plus_dm = np.array(plus_list, dtype=np.float64)
        minus_dm = np.array(minus_list, dtype=np.float64)

    m = tr.size
    if m < period:
        raise FactorError("factor.insufficientHistory")
    tr_l = tr.tolist()
    p_l = plus_dm.tolist()
    m_l = minus_dm.tolist()
    smooth_tr = sum(tr_l[:period])
    smooth_plus = sum(p_l[:period])
    smooth_minus = sum(m_l[:period])
    dx_values: list[float] = []
    plus_di = 100.0 * smooth_plus / smooth_tr if smooth_tr else 0.0
    minus_di = 100.0 * smooth_minus / smooth_tr if smooth_tr else 0.0
    total = plus_di + minus_di
    dx_values.append(100.0 * abs(plus_di - minus_di) / total if total else 0.0)
    for index in range(period, m):
        smooth_tr = smooth_tr - smooth_tr / period + tr_l[index]
        smooth_plus = smooth_plus - smooth_plus / period + p_l[index]
        smooth_minus = smooth_minus - smooth_minus / period + m_l[index]
        plus_di = 100.0 * smooth_plus / smooth_tr if smooth_tr else 0.0
        minus_di = 100.0 * smooth_minus / smooth_tr if smooth_tr else 0.0
        total = plus_di + minus_di
        dx_values.append(100.0 * abs(plus_di - minus_di) / total if total else 0.0)
    adx_value = dx_values[0]
    for value in dx_values[1:]:
        adx_value = (adx_value * (period - 1) + value) / period
    return adx_value, plus_di, minus_di


def _adx(frame: pd.DataFrame, params: Mapping[str, Any]) -> float:
    values = _adx_components(frame, _period(params))
    output = _choice(params, "output", {"adx", "plus_di", "minus_di"}, "adx")
    return values[{"adx": 0, "plus_di": 1, "minus_di": 2}[output]]


def _aroon(frame: pd.DataFrame, params: Mapping[str, Any]) -> float:
    period = _period(params)
    if len(frame) < period:
        raise FactorError("factor.insufficientHistory")
    high = pd.to_numeric(frame["high"], errors="coerce").iloc[-period:].to_numpy()
    low = pd.to_numeric(frame["low"], errors="coerce").iloc[-period:].to_numpy()
    up = 100.0 * (int(np.argmax(high)) + 1) / period
    down = 100.0 * (int(np.argmin(low)) + 1) / period
    output = _choice(params, "output", {"up", "down", "oscillator"}, "oscillator")
    return {"up": up, "down": down, "oscillator": up - down}[output]


def _trix(frame: pd.DataFrame, params: Mapping[str, Any]) -> float:
    period = _period(params)
    arr = _require_array(frame["close"], period * 3 + 1)
    first = _ema_array(arr, period)
    second = _ema_array(first, period)
    third = _ema_array(second, period)
    if third.size < 2 or math.isclose(float(third[-2]), 0.0, abs_tol=_ZERO_EPS):
        raise FactorError("factor.insufficientHistory")
    return float(third[-1] / third[-2] - 1.0)


def _supertrend(frame: pd.DataFrame, params: Mapping[str, Any]) -> float:
    period = _period(params)
    multiplier = _positive_float(params, "multiplier", 3.0)
    n = len(frame)
    if n < period + 1:
        raise FactorError("factor.insufficientHistory")
    high, low, close = _raw_hlc(frame)
    tr = _true_range_array(high, low, close)
    atr_full = np.full(n, np.nan, dtype=np.float64)
    if tr.size >= period:
        atr_w = _wilder_array(tr, period)
        atr_full[period - 1 : period - 1 + atr_w.size] = atr_w
    h_list = high.tolist()
    l_list = low.tolist()
    c_list = close.tolist()
    a_list = atr_full.tolist()
    direction = 1
    final_upper = float("nan")
    final_lower = float("nan")
    line = float("nan")
    for index in range(period - 1, n):
        atr_v = a_list[index]
        midpoint = (h_list[index] + l_list[index]) / 2.0
        basic_upper = midpoint + multiplier * atr_v
        basic_lower = midpoint - multiplier * atr_v
        if index == period - 1:
            final_upper, final_lower = basic_upper, basic_lower
        else:
            prev_c = c_list[index - 1]
            curr_c = c_list[index]
            final_upper = basic_upper if basic_upper < final_upper or prev_c > final_upper else final_upper
            final_lower = basic_lower if basic_lower > final_lower or prev_c < final_lower else final_lower
            if direction < 0 and curr_c > final_upper:
                direction = 1
            elif direction > 0 and curr_c < final_lower:
                direction = -1
        line = final_lower if direction > 0 else final_upper
    output = _choice(params, "output", {"direction", "line"}, "direction")
    return float(direction if output == "direction" else line)


def _downside_volatility(frame: pd.DataFrame, params: Mapping[str, Any]) -> float:
    period = _period(params)
    values = _tail_or_clean(frame["close"], period + 1)
    if values.size <= period:
        raise FactorError("factor.insufficientHistory")
    tail = values[-(period + 1) :]
    returns = tail[1:] / tail[:-1] - 1.0
    downside = np.where(returns < 0.0, returns, 0.0)
    return float(math.sqrt(float(np.mean(downside * downside))) * math.sqrt(252.0))


def _max_drawdown(frame: pd.DataFrame, params: Mapping[str, Any]) -> float:
    period = _period(params)
    values = _tail_or_clean(frame["close"], period)
    if values.size < period:
        raise FactorError("factor.insufficientHistory")
    window = values[-period:]
    peaks = np.maximum.accumulate(window)
    return float(np.min(window / peaks - 1.0))


def _donchian(frame: pd.DataFrame, params: Mapping[str, Any]) -> float:
    period = _period(params)
    if len(frame) < period:
        raise FactorError("factor.insufficientHistory")
    high, low, close = _raw_hlc(frame)
    upper = float(pd.Series(high[-period:]).max())
    lower = float(pd.Series(low[-period:]).min())
    middle = (upper + lower) / 2.0
    output = _choice(params, "output", {"upper", "middle", "lower", "position"}, "position")
    if output == "upper":
        return upper
    if output == "middle":
        return middle
    if output == "lower":
        return lower
    clean_close = close[np.isfinite(close)]
    if clean_close.size == 0:
        raise FactorError("factor.insufficientHistory")
    last_close = float(clean_close[-1])
    return (last_close - lower) / (upper - lower) if upper > lower else 0.5


def _keltner(frame: pd.DataFrame, params: Mapping[str, Any]) -> float:
    period = _period(params)
    atr_period = _period(params, "atr_period", minimum=2)
    multiplier = _positive_float(params, "multiplier", 2.0)
    high, low, close = _raw_hlc(frame)
    clean_close = close[np.isfinite(close)]
    middle = _ema_last(clean_close, period)
    atr_value = _wilder_last(_true_range_array(high, low, close), atr_period)
    upper = middle + multiplier * atr_value
    lower = middle - multiplier * atr_value
    output = _choice(params, "output", {"upper", "middle", "lower", "position"}, "position")
    if output == "upper":
        return upper
    if output == "middle":
        return middle
    if output == "lower":
        return lower
    last_close = float(clean_close[-1])
    return (last_close - lower) / (upper - lower) if upper > lower else 0.5


def _volume_ratio(frame: pd.DataFrame, params: Mapping[str, Any]) -> float:
    period = _period(params)
    values = _tail_or_clean(frame["volume"], period)
    if values.size < period:
        raise FactorError("factor.insufficientHistory")
    window = values[-period:]
    average = float(np.mean(window))
    return float(window[-1]) / average if average else float("nan")


def _normalized_slope(values: pd.Series | np.ndarray, volumes: pd.Series | np.ndarray, period: int) -> float:
    n_vals = values.size if isinstance(values, np.ndarray) else len(values)
    if n_vals <= period:
        raise FactorError("factor.insufficientHistory")
    vol_arr = _numeric_array(volumes) if isinstance(volumes, pd.Series) else volumes
    denominator = float(np.abs(vol_arr[-period:]).sum())
    if isinstance(values, np.ndarray):
        diff = float(values[-1] - values[-period - 1])
    else:
        diff = float(values.iloc[-1] - values.iloc[-period - 1])
    return diff / denominator if denominator else 0.0


def _obv_array(close: np.ndarray, volume: np.ndarray) -> np.ndarray:
    vol = np.where(np.isnan(volume), 0.0, volume)
    if close.size <= 1:
        return np.zeros(close.size, dtype=np.float64)
    out = np.empty(close.size, dtype=np.float64)
    out[0] = 0.0
    direction = np.sign(np.diff(close))
    direction = np.where(np.isnan(direction), 0.0, direction)
    np.cumsum(direction * vol[1:], out=out[1:])
    return out


def _obv_series(frame: pd.DataFrame) -> pd.Series:
    close = pd.to_numeric(frame["close"], errors="coerce").to_numpy(dtype=np.float64, na_value=np.nan)
    volume = pd.to_numeric(frame["volume"], errors="coerce").to_numpy(dtype=np.float64, na_value=np.nan)
    return pd.Series(_obv_array(close, volume), dtype=np.float64)


def _obv(frame: pd.DataFrame, params: Mapping[str, Any]) -> float:
    period = _period(params)
    close = pd.to_numeric(frame["close"], errors="coerce").to_numpy(dtype=np.float64, na_value=np.nan)
    volume = pd.to_numeric(frame["volume"], errors="coerce").to_numpy(dtype=np.float64, na_value=np.nan)
    values = _obv_array(close, volume)
    output = _choice(params, "output", {"value", "slope"}, "slope")
    return float(values[-1]) if output == "value" else _normalized_slope(values, volume, period)


def _ad_array(high: np.ndarray, low: np.ndarray, close: np.ndarray, volume: np.ndarray) -> np.ndarray:
    vol = np.where(np.isnan(volume), 0.0, volume)
    with np.errstate(divide="ignore", invalid="ignore"):
        spread = high - low
        mult = np.where(np.abs(spread) > _ZERO_EPS, ((close - low) - (high - close)) / spread, 0.0)
    mult = np.where(np.isnan(mult), 0.0, mult)
    return np.cumsum(mult * vol)


def _ad_series(frame: pd.DataFrame) -> pd.Series:
    high, low, close = _raw_hlc(frame)
    volume = pd.to_numeric(frame["volume"], errors="coerce").to_numpy(dtype=np.float64, na_value=np.nan)
    return pd.Series(_ad_array(high, low, close, volume), dtype=np.float64)


def _ad_line(frame: pd.DataFrame, params: Mapping[str, Any]) -> float:
    period = _period(params)
    high, low, close = _raw_hlc(frame)
    volume = pd.to_numeric(frame["volume"], errors="coerce").to_numpy(dtype=np.float64, na_value=np.nan)
    values = _ad_array(high, low, close, volume)
    output = _choice(params, "output", {"value", "slope"}, "slope")
    return float(values[-1]) if output == "value" else _normalized_slope(values, volume, period)


def _chaikin(frame: pd.DataFrame, params: Mapping[str, Any]) -> float:
    fast = _period(params, "fast_period", minimum=2)
    slow = _period(params, "slow_period", minimum=2)
    if fast >= slow:
        raise FactorError("factor.invalidParameter")
    high, low, close = _raw_hlc(frame)
    volume = pd.to_numeric(frame["volume"], errors="coerce").to_numpy(dtype=np.float64, na_value=np.nan)
    ad = _ad_array(high, low, close, volume)
    clean_ad = ad[np.isfinite(ad)]
    fast_value = _ema_last(clean_ad, fast)
    slow_value = _ema_last(clean_ad, slow)
    clean_vol = volume[np.isfinite(volume)]
    if clean_vol.size < slow:
        raise FactorError("factor.insufficientHistory")
    scale = float(np.mean(clean_vol[-slow:]))
    return (fast_value - slow_value) / scale if scale else 0.0


def _vwap(frame: pd.DataFrame, params: Mapping[str, Any]) -> float:
    period = _period(params)
    if len(frame) < period:
        raise FactorError("factor.insufficientHistory")
    high, low, close = _raw_hlc(frame)
    volume = pd.to_numeric(frame["volume"], errors="coerce").to_numpy(dtype=np.float64, na_value=np.nan)[-(period):]
    vol_clean = np.where(np.isnan(volume), 0.0, volume)
    denominator = float(vol_clean.sum())
    if denominator <= 0.0:
        return float("nan")
    typical = (high[-period:] + low[-period:] + close[-period:]) / 3.0
    finite_typical = np.isfinite(typical)
    if not bool(finite_typical.any()):
        return float("nan")
    denom = float(vol_clean[finite_typical].sum())
    if denom <= 0.0:
        return float("nan")
    value = float(np.sum(typical[finite_typical] * vol_clean[finite_typical]) / denom)
    output = _choice(params, "output", {"value", "distance"}, "distance")
    clean_close = close[np.isfinite(close)]
    if clean_close.size == 0:
        raise FactorError("factor.insufficientHistory")
    last_close = float(clean_close[-1])
    return value if output == "value" else last_close / value - 1.0


def _cmf(frame: pd.DataFrame, params: Mapping[str, Any]) -> float:
    period = _period(params)
    if len(frame) < period:
        raise FactorError("factor.insufficientHistory")
    high, low, close = _raw_hlc(frame)
    h_w = high[-period:]
    l_w = low[-period:]
    c_w = close[-period:]
    volume = pd.to_numeric(frame["volume"], errors="coerce").to_numpy(dtype=np.float64, na_value=np.nan)[-period:]
    vol_clean = np.where(np.isnan(volume), 0.0, volume)
    denominator = float(vol_clean.sum())
    if math.isclose(denominator, 0.0, abs_tol=_ZERO_EPS):
        return 0.0
    with np.errstate(divide="ignore", invalid="ignore"):
        spread = h_w - l_w
        mult = np.where(np.abs(spread) > _ZERO_EPS, ((c_w - l_w) - (h_w - c_w)) / spread, 0.0)
    mult = np.where(np.isnan(mult), 0.0, mult)
    return float(np.sum(mult * vol_clean) / denominator)


def _dema(frame: pd.DataFrame, params: Mapping[str, Any]) -> float:
    period = _period(params)
    arr = _require_array(frame["close"], period)
    first = _ema_array(arr, period)
    second = _ema_last(first, period)
    return 2.0 * float(first[-1]) - second


def _tema(frame: pd.DataFrame, params: Mapping[str, Any]) -> float:
    period = _period(params)
    arr = _require_array(frame["close"], period)
    first = _ema_array(arr, period)
    second = _ema_array(first, period)
    third = _ema_last(second, period)
    return 3.0 * float(first[-1]) - 3.0 * float(second[-1]) + third


def _zlema(frame: pd.DataFrame, params: Mapping[str, Any]) -> float:
    period = _period(params)
    lag = max(1, (period - 1) // 2)
    arr = _require_array(frame["close"], period + lag)
    adjusted = arr[lag:] + (arr[lag:] - arr[:-lag])
    return _ema_last(adjusted, period)


def _wma_convolve_tail(arr: np.ndarray, period: int, out_len: int) -> np.ndarray:
    weights = np.arange(1.0, float(period + 1.0), dtype=np.float64)
    norm_rev = (weights / float(weights.sum()))[::-1]
    return np.convolve(arr[-(period + out_len - 1) :], norm_rev, mode="valid")


def _wma_values(values: pd.Series, period: int) -> pd.Series:
    arr = _require_array(values, period)
    weights = np.arange(1.0, float(period + 1.0), dtype=np.float64)
    conv = np.convolve(arr, (weights / float(weights.sum()))[::-1], mode="valid")
    output = np.full(arr.size, np.nan, dtype=np.float64)
    output[period - 1 :] = conv
    return pd.Series(output, dtype=np.float64)


def _hma_array(arr: np.ndarray, period: int) -> float:
    half_period = max(1, period // 2)
    root_period = max(1, int(math.sqrt(period)))
    if arr.size < period + root_period:
        raise FactorError("factor.insufficientHistory")
    half_tail = _wma_convolve_tail(arr, half_period, root_period)
    full_tail = _wma_convolve_tail(arr, period, root_period)
    raw = 2.0 * half_tail - full_tail
    w_root = np.arange(1.0, float(root_period + 1.0), dtype=np.float64)
    return float(np.dot(raw, w_root) / float(w_root.sum()))


def _hma(frame: pd.DataFrame, params: Mapping[str, Any]) -> float:
    period = _period(params)
    half_period = max(1, period // 2)
    root_period = max(1, int(math.sqrt(period)))
    arr = _require_array(frame["close"], period + root_period)
    return _hma_array(arr, period)


def _kama(frame: pd.DataFrame, params: Mapping[str, Any]) -> float:
    period = _period(params)
    fast = _period(params, "fast_period", minimum=1)
    slow = _period(params, "slow_period", minimum=2)
    if fast >= slow:
        raise FactorError("factor.invalidParameter")
    arr = _require_array(frame["close"], period + 1)
    n = arr.size
    abs_diffs = np.abs(np.diff(arr))
    cs = np.empty(n, dtype=np.float64)
    cs[0] = 0.0
    np.cumsum(abs_diffs, out=cs[1:])
    changes = np.abs(arr[period:] - arr[:-period])
    volatilities = cs[period:] - cs[:-period]
    vals = arr[period:].tolist()
    ch_list = changes.tolist()
    vol_list = volatilities.tolist()
    kama = sum(arr[:period].tolist()) / period
    fast_constant = 2.0 / (fast + 1.0)
    slow_constant = 2.0 / (slow + 1.0)
    diff_c = fast_constant - slow_constant
    for x, change, volatility in zip(vals, ch_list, vol_list):
        efficiency = change / volatility if volatility else 0.0
        smoothing = (efficiency * diff_c + slow_constant) ** 2
        kama += smoothing * (x - kama)
    return kama


def _ppo(frame: pd.DataFrame, params: Mapping[str, Any]) -> float:
    fast = _period(params, "fast_period", minimum=2)
    slow = _period(params, "slow_period", minimum=2)
    if fast >= slow:
        raise FactorError("factor.invalidParameter")
    arr = _require_array(frame["close"], slow)
    fast_value = _ema_last(arr, fast)
    slow_value = _ema_last(arr, slow)
    return 100.0 * (fast_value - slow_value) / slow_value if slow_value else float("nan")


def _cmo(frame: pd.DataFrame, params: Mapping[str, Any]) -> float:
    period = _period(params)
    values = _tail_or_clean(frame["close"], period + 1)
    if values.size <= period:
        raise FactorError("factor.insufficientHistory")
    tail = values[-(period + 1) :]
    changes = np.diff(tail)
    gains = float(np.where(changes > 0.0, changes, 0.0).sum())
    losses = float(np.where(changes < 0.0, -changes, 0.0).sum())
    total = gains + losses
    return 100.0 * (gains - losses) / total if total else 0.0


def _awesome_oscillator(frame: pd.DataFrame, params: Mapping[str, Any]) -> float:
    fast = _period(params, "fast_period", minimum=2)
    slow = _period(params, "slow_period", minimum=2)
    if fast >= slow:
        raise FactorError("factor.invalidParameter")
    median = (pd.to_numeric(frame["high"], errors="coerce") + pd.to_numeric(frame["low"], errors="coerce")) / 2.0
    values = _tail_or_clean(median, slow)
    if values.size < slow:
        raise FactorError("factor.insufficientHistory")
    return float(np.mean(values[-fast:]) - np.mean(values[-slow:]))


def _ultimate_oscillator(frame: pd.DataFrame, params: Mapping[str, Any]) -> float:
    fast = _period(params, "fast_period", minimum=2)
    medium = _period(params, "medium_period", minimum=2)
    slow = _period(params, "slow_period", minimum=2)
    if not fast < medium < slow:
        raise FactorError("factor.invalidParameter")
    if len(frame) < slow + 1:
        raise FactorError("factor.insufficientHistory")
    high, low, close = _raw_hlc(frame)
    tail_n = slow + 1
    if (
        bool(np.isfinite(high[-tail_n:]).all())
        and bool(np.isfinite(low[-tail_n:]).all())
        and bool(np.isfinite(close[-tail_n:]).all())
    ):
        h = high[-tail_n:]
        l = low[-tail_n:]
        c = close[-tail_n:]
        prev = c[:-1]
        bp = c[1:] - np.minimum(l[1:], prev)
        tr = np.maximum(h[1:], prev) - np.minimum(l[1:], prev)
        # Prefix sums for O(1) average over fast/medium/slow
        cs_bp = np.empty(slow + 1, dtype=np.float64)
        cs_tr = np.empty(slow + 1, dtype=np.float64)
        cs_bp[0] = 0.0
        cs_tr[0] = 0.0
        np.cumsum(bp, out=cs_bp[1:])
        np.cumsum(tr, out=cs_tr[1:])

        def avg(length: int) -> float:
            denom = float(cs_tr[-1] - cs_tr[-1 - length])
            return float(cs_bp[-1] - cs_bp[-1 - length]) / denom if denom else 0.0

        return 100.0 * (4.0 * avg(fast) + 2.0 * avg(medium) + avg(slow)) / 7.0
    high_s = pd.to_numeric(frame["high"], errors="coerce")
    low_s = pd.to_numeric(frame["low"], errors="coerce")
    close_s = pd.to_numeric(frame["close"], errors="coerce")
    previous = close_s.shift(1)
    buying_pressure = close_s - pd.concat([low_s, previous], axis=1).min(axis=1)
    true_range = pd.concat([high_s, previous], axis=1).max(axis=1) - pd.concat([low_s, previous], axis=1).min(axis=1)

    def average(length: int) -> float:
        denominator = float(true_range.iloc[-length:].sum())
        return float(buying_pressure.iloc[-length:].sum()) / denominator if denominator else 0.0

    return 100.0 * (4.0 * average(fast) + 2.0 * average(medium) + average(slow)) / 7.0


def _tsi(frame: pd.DataFrame, params: Mapping[str, Any]) -> float:
    slow = _period(params, "slow_period", minimum=2)
    fast = _period(params, "fast_period", minimum=2)
    arr = _require_array(frame["close"], slow + fast + 1)
    momentum = np.diff(arr)
    abs_momentum = np.abs(momentum)
    numerator = _ema_last(_ema_array(momentum, slow), fast)
    denominator = _ema_last(_ema_array(abs_momentum, slow), fast)
    return 100.0 * numerator / denominator if denominator else 0.0


def _vortex(frame: pd.DataFrame, params: Mapping[str, Any]) -> float:
    period = _period(params)
    if len(frame) < period + 1:
        raise FactorError("factor.insufficientHistory")
    high, low, close = _raw_hlc(frame)
    true_range = _true_range_array(high, low, close)[-period:]
    denominator = float(true_range.sum())
    if denominator <= 0.0:
        return 0.0
    with np.errstate(invalid="ignore"):
        plus = float(np.nansum(np.abs(high[-period:] - low[-period - 1 : -1]))) / denominator
        minus = float(np.nansum(np.abs(low[-period:] - high[-period - 1 : -1]))) / denominator
    output = _choice(params, "output", {"plus", "minus", "oscillator"}, "oscillator")
    return {"plus": plus, "minus": minus, "oscillator": plus - minus}[output]


def _choppiness(frame: pd.DataFrame, params: Mapping[str, Any]) -> float:
    period = _period(params)
    if len(frame) < period + 1:
        raise FactorError("factor.insufficientHistory")
    high, low, close = _raw_hlc(frame)
    price_range = float(pd.Series(high[-period:]).max() - pd.Series(low[-period:]).min())
    if price_range <= 0.0:
        return 100.0
    tr_sum = float(_true_range_array(high, low, close)[-period:].sum())
    return 100.0 * math.log10(tr_sum / price_range) / math.log10(period)


def _efficiency_ratio(frame: pd.DataFrame, params: Mapping[str, Any]) -> float:
    period = _period(params)
    values = _tail_or_clean(frame["close"], period + 1)
    if values.size <= period:
        raise FactorError("factor.insufficientHistory")
    tail = values[-(period + 1) :]
    change = abs(float(tail[-1] - tail[0]))
    volatility = float(np.abs(np.diff(tail)).sum())
    return change / volatility if volatility else 0.0


def _elder_ray(frame: pd.DataFrame, params: Mapping[str, Any]) -> float:
    period = _period(params)
    average = _ema_last(_require_array(frame["close"], period), period)
    output = _choice(params, "output", {"bull", "bear"}, "bull")
    field = "high" if output == "bull" else "low"
    vals = _numeric_array(frame[field])
    if vals.size == 0:
        raise FactorError("factor.insufficientHistory")
    return float(vals[-1]) - average


def _force_index(frame: pd.DataFrame, params: Mapping[str, Any]) -> float:
    period = _period(params)
    close = pd.to_numeric(frame["close"], errors="coerce").to_numpy(dtype=np.float64, na_value=np.nan)
    volume = pd.to_numeric(frame["volume"], errors="coerce").to_numpy(dtype=np.float64, na_value=np.nan)
    if close.size < 2:
        raise FactorError("factor.insufficientHistory")
    with np.errstate(invalid="ignore"):
        raw = np.diff(close) * volume[1:]
    clean = raw[np.isfinite(raw)]
    return _ema_last(clean, period)


def _ulcer_index(frame: pd.DataFrame, params: Mapping[str, Any]) -> float:
    period = _period(params)
    values = _tail_or_clean(frame["close"], period)
    if values.size < period:
        raise FactorError("factor.insufficientHistory")
    window = values[-period:]
    drawdown = 100.0 * (window / np.maximum.accumulate(window) - 1.0)
    return float(math.sqrt(float(np.mean(drawdown * drawdown))))


def _parkinson_volatility(frame: pd.DataFrame, params: Mapping[str, Any]) -> float:
    period = _period(params)
    high = _tail_or_clean(frame["high"], period)
    low = _tail_or_clean(frame["low"], period)
    if high.size < period or low.size < period:
        raise FactorError("factor.insufficientHistory")
    h_w = high[-period:]
    l_w = low[-period:]
    with np.errstate(divide="ignore", invalid="ignore"):
        ratios = np.where(np.abs(l_w) > _ZERO_EPS, h_w / l_w, np.nan)
        log_hl = np.log(ratios)
    variance = (
        float(np.nanmean(log_hl * log_hl) / (4.0 * math.log(2.0))) if bool(np.isfinite(log_hl).any()) else float("nan")
    )
    return math.sqrt(max(0.0, variance) * 252.0)


def _garman_klass_volatility(frame: pd.DataFrame, params: Mapping[str, Any]) -> float:
    period = _period(params)
    high = _tail_or_clean(frame["high"], period)
    low = _tail_or_clean(frame["low"], period)
    open_values = _tail_or_clean(frame["open"], period)
    close = _tail_or_clean(frame["close"], period)
    if high.size < period or low.size < period or open_values.size < period or close.size < period:
        raise FactorError("factor.insufficientHistory")
    h_w = high[-period:]
    l_w = low[-period:]
    o_w = open_values[-period:]
    c_w = close[-period:]
    with np.errstate(divide="ignore", invalid="ignore"):
        log_hl = np.where(np.abs(l_w) > _ZERO_EPS, np.log(h_w / l_w), np.nan)
        log_co = np.where(np.abs(o_w) > _ZERO_EPS, np.log(c_w / o_w), np.nan)
        terms = 0.5 * (log_hl * log_hl) - (2.0 * math.log(2.0) - 1.0) * (log_co * log_co)
    mean_var = float(np.nanmean(terms)) if bool(np.isfinite(terms).any()) else float("nan")
    return math.sqrt(max(0.0, mean_var) * 252.0)


def _amihud_illiquidity(frame: pd.DataFrame, params: Mapping[str, Any]) -> float:
    period = _period(params)
    raw_close = pd.to_numeric(frame["close"], errors="coerce").replace([np.inf, -np.inf], np.nan)
    raw_volume = pd.to_numeric(frame["volume"], errors="coerce").replace([np.inf, -np.inf], np.nan)
    valid_close = raw_close.notna().to_numpy()
    close_values = raw_close.to_numpy(dtype=float)[valid_close]
    if len(close_values) < period + 1:
        raise FactorError("factor.insufficientHistory")
    tail_close = close_values[-(period + 1) :]
    prev_close = tail_close[:-1]
    curr_close = tail_close[1:]
    curr_volume = raw_volume.to_numpy(dtype=float)[valid_close][-period:]
    with np.errstate(divide="ignore", invalid="ignore"):
        abs_returns = np.abs(curr_close / prev_close - 1.0)
        traded_value = curr_close * curr_volume
        ratio = abs_returns / np.where(traded_value > 0.0, traded_value, np.nan)
    finite = ratio[np.isfinite(ratio)]
    if finite.size == 0:
        return float("nan")
    return float(finite.mean())


_BATCH_MIN_BARS: dict[str, Callable[[Mapping[str, Any]], int]] = {
    "sma": lambda p: _period(p),
    "ema": lambda p: _period(p),
    "ema_distance": lambda p: _period(p),
    "sma_distance": lambda p: _period(p),
    "ema_slope": lambda p: _period(p) + _period(p, "slope_period", minimum=1),
    "momentum": lambda p: _period(p) + 1,
    "roc": lambda p: _period(p) + 1,
    "rsi": lambda p: _period(p) + 1,
    "macd": lambda p: _period(p, "slow_period", minimum=2) + _period(p, "signal_period", minimum=2) - 1,
    "ppo": lambda p: _period(p, "slow_period", minimum=2),
    "bollinger_bands": lambda p: _period(p),
    "realized_volatility": lambda p: _period(p) + 1,
    "downside_volatility": lambda p: _period(p) + 1,
    "max_drawdown": lambda p: _period(p),
    "ulcer_index": lambda p: _period(p),
    "cmo": lambda p: _period(p) + 1,
    "efficiency_ratio": lambda p: _period(p) + 1,
    "volume_ratio": lambda p: _period(p),
    "volume_zscore": lambda p: _period(p),
    "mean_reversion_zscore": lambda p: _period(p),
    "dema": lambda p: 2 * _period(p) - 1,
    "tema": lambda p: 3 * _period(p) - 2,
    "trix": lambda p: _period(p) * 3 + 1,
    "zlema": lambda p: _period(p) + max(1, (_period(p) - 1) // 2),
    "hma": lambda p: _period(p) + max(1, int(math.sqrt(_period(p)))),
    "kama": lambda p: _period(p) + 1,
    "tsi": lambda p: _period(p, "slow_period", minimum=2) + _period(p, "fast_period", minimum=2) + 1,
    "kdj": lambda p: _period(p),
    "adx": lambda p: _period(p) + 1,
    "atr": lambda p: _period(p),
    "atr_pct": lambda p: _period(p),
    "keltner_channels": lambda p: max(_period(p), _period(p, "atr_period", minimum=2)),
    "obv": lambda p: _period(p) + 1,
    "ad_line": lambda p: _period(p) + 1,
    "chaikin_oscillator": lambda p: _period(p, "slow_period", minimum=2),
    "elder_ray": lambda p: _period(p),
    "force_index": lambda p: _period(p) + 1,
    "amihud_illiquidity": lambda p: _period(p) + 1,
    "parkinson_volatility": lambda p: _period(p),
    "garman_klass_volatility": lambda p: _period(p),
}


def _batch_ema_2d(mat: np.ndarray, period: int, scratch: np.ndarray) -> np.ndarray:
    n_bars, n_syms = mat.shape
    out = np.empty((n_bars - period + 1, n_syms), dtype=np.float64)
    prev = mat[:period].mean(axis=0)
    out[0] = prev
    mult = 2.0 / (period + 1.0)
    for t in range(period, n_bars):
        np.subtract(mat[t], prev, out=scratch)
        scratch *= mult
        prev += scratch
        out[t - period + 1] = prev
    return out


def _batch_ema_last_2d(mat: np.ndarray, period: int, scratch: np.ndarray) -> np.ndarray:
    n_bars = mat.shape[0]
    prev = mat[:period].mean(axis=0)
    mult = 2.0 / (period + 1.0)
    for t in range(period, n_bars):
        np.subtract(mat[t], prev, out=scratch)
        scratch *= mult
        prev += scratch
    return prev


def _batch_wilder_2d(mat: np.ndarray, period: int, scratch: np.ndarray) -> np.ndarray:
    n_bars, n_syms = mat.shape
    out = np.empty((n_bars - period + 1, n_syms), dtype=np.float64)
    prev = mat[:period].mean(axis=0)
    out[0] = prev
    p_minus_1 = float(period - 1)
    inv_p = 1.0 / float(period)
    for t in range(period, n_bars):
        prev *= p_minus_1
        prev += mat[t]
        prev *= inv_p
        out[t - period + 1] = prev
    return out


def _batch_wilder_last_2d(mat: np.ndarray, period: int, scratch: np.ndarray) -> np.ndarray:
    n_bars = mat.shape[0]
    prev = mat[:period].mean(axis=0)
    p_minus_1 = float(period - 1)
    for t in range(period, n_bars):
        prev *= p_minus_1
        prev += mat[t]
        prev /= float(period)
    return prev


def _batch_true_range_2d(high: np.ndarray, low: np.ndarray, close: np.ndarray) -> np.ndarray:
    tr = np.empty_like(close)
    np.subtract(high[0], low[0], out=tr[0])
    if close.shape[0] > 1:
        hl = high[1:] - low[1:]
        hc = np.abs(high[1:] - close[:-1])
        lc = np.abs(low[1:] - close[:-1])
        np.maximum(hl, np.maximum(hc, lc), out=tr[1:])
    return tr


def _try_compute_panel_batch(
    factor_id: str,
    panel: Mapping[str, pd.DataFrame],
    required: set[str],
    merged: Mapping[str, Any],
) -> dict[str, float] | None:
    min_bars_fn = _BATCH_MIN_BARS.get(factor_id)
    if min_bars_fn is None or len(panel) < 8:
        return None
    min_bars = min_bars_fn(merged)

    # Validate factor-specific parameter invariants upfront so invalid params raise identically.
    if factor_id == "macd":
        if _period(merged, "fast_period", minimum=2) >= _period(merged, "slow_period", minimum=2):
            raise FactorError("factor.invalidParameter")
    elif factor_id == "ppo":
        if _period(merged, "fast_period", minimum=2) >= _period(merged, "slow_period", minimum=2):
            raise FactorError("factor.invalidParameter")
    elif factor_id == "chaikin_oscillator":
        if _period(merged, "fast_period", minimum=2) >= _period(merged, "slow_period", minimum=2):
            raise FactorError("factor.invalidParameter")
    elif factor_id == "kama":
        if _period(merged, "fast_period", minimum=1) >= _period(merged, "slow_period", minimum=2):
            raise FactorError("factor.invalidParameter")

    clean_symbols: list[str] = []
    clean_frames: list[pd.DataFrame] = []
    fallback_symbols: list[tuple[str, pd.DataFrame]] = []
    common_len: int | None = None

    for symbol, frame in panel.items():
        if not isinstance(frame, pd.DataFrame) or frame.empty:
            continue
        if required and not required.issubset(frame.columns):
            continue
        n_rows = len(frame)
        if n_rows < min_bars:
            continue
        ok = True
        for col in required:
            s = frame[col]
            if not (isinstance(s.dtype, np.dtype) and s.dtype == np.float64):
                ok = False
                break
        if not ok:
            fallback_symbols.append((str(symbol), frame))
            continue
        if common_len is None:
            common_len = n_rows
            clean_symbols.append(str(symbol))
            clean_frames.append(frame)
        elif n_rows == common_len:
            clean_symbols.append(str(symbol))
            clean_frames.append(frame)
        else:
            fallback_symbols.append((str(symbol), frame))

    if common_len is None or len(clean_frames) < 8:
        return None

    # Process wide universes in L3-resident symbol chunks (up to 256 symbols per chunk)
    # to keep peak memory bounded without multiplying per-bar Python dispatch overhead.
    chunk_size = 256
    if len(clean_frames) <= chunk_size:
        chunk_result = _eval_panel_chunk(factor_id, clean_frames, required, merged, common_len)
        if chunk_result is None:
            return None
        output_map: dict[str, float] = {}
        for sym, val in zip(clean_symbols, chunk_result.tolist()):
            if math.isfinite(val):
                output_map[sym] = float(val)
    else:
        output_map = {}
        for start in range(0, len(clean_frames), chunk_size):
            end = min(start + chunk_size, len(clean_frames))
            chunk_vals = _eval_panel_chunk(factor_id, clean_frames[start:end], required, merged, common_len)
            if chunk_vals is None:
                return None
            for sym, val in zip(clean_symbols[start:end], chunk_vals.tolist()):
                if math.isfinite(val):
                    output_map[sym] = float(val)

    if fallback_symbols:
        definition = get_factor(factor_id)
        for sym, frame in fallback_symbols:
            try:
                val = float(definition.compute(frame, merged))
            except FactorError as exc:
                if exc.code in {"factor.noData", "factor.missingFields", "factor.insufficientHistory"}:
                    continue
                raise
            except Exception as exc:
                raise FactorError("factor.computeFailed") from exc
            if math.isfinite(val):
                output_map[sym] = val

    return output_map


def _eval_panel_chunk(
    factor_id: str,
    chunk_frames: list[pd.DataFrame],
    required: set[str],
    merged: Mapping[str, Any],
    common_len: int,
) -> np.ndarray | None:
    n_syms = len(chunk_frames)
    fields: dict[str, np.ndarray] = {}
    for col in required:
        mat = np.empty((common_len, n_syms), dtype=np.float64)
        for j, frame in enumerate(chunk_frames):
            mat[:, j] = frame[col].to_numpy(copy=False)
        if not bool(np.isfinite(mat).all()):
            return None
        fields[col] = mat

    scratch = np.empty(n_syms, dtype=np.float64)
    values: np.ndarray | None = None

    if factor_id == "sma":
        period = _period(merged)
        values = fields["close"][-period:].mean(axis=0)
    elif factor_id == "ema":
        period = _period(merged)
        values = _batch_ema_last_2d(fields["close"], period, scratch)
    elif factor_id == "sma_distance":
        period = _period(merged)
        c = fields["close"]
        avg = c[-period:].mean(axis=0)
        with np.errstate(divide="ignore", invalid="ignore"):
            values = np.where(np.abs(avg) > _ZERO_EPS, c[-1] / avg - 1.0, np.nan)
    elif factor_id == "ema_distance":
        period = _period(merged)
        c = fields["close"]
        avg = _batch_ema_last_2d(c, period, scratch)
        with np.errstate(divide="ignore", invalid="ignore"):
            values = np.where(np.abs(avg) > _ZERO_EPS, c[-1] / avg - 1.0, np.nan)
    elif factor_id == "ema_slope":
        period = _period(merged)
        slope_period = _period(merged, "slope_period", minimum=1)
        ema = _batch_ema_2d(fields["close"], period, scratch)
        base = ema[-slope_period - 1]
        with np.errstate(divide="ignore", invalid="ignore"):
            values = np.where(np.abs(base) > _ZERO_EPS, ema[-1] / base - 1.0, np.nan)
    elif factor_id in {"momentum", "roc"}:
        period = _period(merged)
        c = fields["close"]
        values = c[-1] / c[-period - 1] - 1.0
    elif factor_id == "rsi":
        period = _period(merged)
        deltas = np.diff(fields["close"], axis=0)
        gains = np.maximum(deltas, 0.0)
        np.negative(deltas, out=deltas)
        losses = np.maximum(deltas, 0.0, out=deltas)
        p_minus_1 = float(period - 1)
        p_float = float(period)
        avg_g = gains[:period].mean(axis=0)
        avg_l = losses[:period].mean(axis=0)
        for t in range(period, deltas.shape[0]):
            avg_g *= p_minus_1
            avg_g += gains[t]
            avg_g /= p_float
            avg_l *= p_minus_1
            avg_l += losses[t]
            avg_l /= p_float
        with np.errstate(divide="ignore", invalid="ignore"):
            values = np.where(avg_l <= 0.0, 100.0, 100.0 - 100.0 / (1.0 + avg_g / avg_l))
    elif factor_id == "macd":
        fast = _period(merged, "fast_period", minimum=2)
        slow = _period(merged, "slow_period", minimum=2)
        signal = _period(merged, "signal_period", minimum=2)
        output = _choice(merged, "output", {"line", "signal", "histogram"}, "histogram")
        c = fields["close"]
        fast_v = _batch_ema_2d(c, fast, scratch)
        slow_v = _batch_ema_2d(c, slow, scratch)
        line = fast_v[fast_v.shape[0] - slow_v.shape[0] :] - slow_v
        if output == "line":
            values = line[-1]
        else:
            sig_v = _batch_ema_last_2d(line, signal, scratch)
            values = sig_v if output == "signal" else line[-1] - sig_v
    elif factor_id == "ppo":
        fast = _period(merged, "fast_period", minimum=2)
        slow = _period(merged, "slow_period", minimum=2)
        c = fields["close"]
        fast_v = _batch_ema_last_2d(c, fast, scratch)
        slow_v = _batch_ema_last_2d(c, slow, scratch)
        with np.errstate(divide="ignore", invalid="ignore"):
            values = np.where(np.abs(slow_v) > _ZERO_EPS, 100.0 * (fast_v - slow_v) / slow_v, np.nan)
    elif factor_id == "bollinger_bands":
        period = _period(merged)
        mult = _positive_float(merged, "stddev", 2.0)
        output = _choice(merged, "output", {"upper", "middle", "lower", "bandwidth", "position"}, "position")
        win = fields["close"][-period:]
        mid = win.mean(axis=0)
        std = win.std(axis=0, ddof=0)
        upper = mid + mult * std
        lower = mid - mult * std
        if output == "upper":
            values = upper
        elif output == "middle":
            values = mid
        elif output == "lower":
            values = lower
        elif output == "bandwidth":
            with np.errstate(divide="ignore", invalid="ignore"):
                values = np.where(np.abs(mid) > _ZERO_EPS, (upper - lower) / mid, np.nan)
        else:
            width = upper - lower
            with np.errstate(divide="ignore", invalid="ignore"):
                values = np.where(width > 0.0, (fields["close"][-1] - lower) / width, 0.5)
    elif factor_id == "realized_volatility":
        period = _period(merged)
        tail = fields["close"][-(period + 1) :]
        rets = tail[1:] / tail[:-1] - 1.0
        values = rets.std(axis=0, ddof=1) * math.sqrt(252.0)
    elif factor_id == "downside_volatility":
        period = _period(merged)
        tail = fields["close"][-(period + 1) :]
        rets = tail[1:] / tail[:-1] - 1.0
        down = np.where(rets < 0.0, rets, 0.0)
        values = np.sqrt(np.mean(down * down, axis=0)) * math.sqrt(252.0)
    elif factor_id == "max_drawdown":
        period = _period(merged)
        win = fields["close"][-period:]
        peaks = np.maximum.accumulate(win, axis=0)
        values = np.min(win / peaks - 1.0, axis=0)
    elif factor_id == "ulcer_index":
        period = _period(merged)
        win = fields["close"][-period:]
        dd = 100.0 * (win / np.maximum.accumulate(win, axis=0) - 1.0)
        values = np.sqrt(np.mean(dd * dd, axis=0))
    elif factor_id == "cmo":
        period = _period(merged)
        changes = np.diff(fields["close"][-(period + 1) :], axis=0)
        gains = np.where(changes > 0.0, changes, 0.0).sum(axis=0)
        losses = np.where(changes < 0.0, -changes, 0.0).sum(axis=0)
        total = gains + losses
        with np.errstate(divide="ignore", invalid="ignore"):
            values = np.where(np.abs(total) > _ZERO_EPS, 100.0 * (gains - losses) / total, 0.0)
    elif factor_id == "efficiency_ratio":
        period = _period(merged)
        tail = fields["close"][-(period + 1) :]
        change = np.abs(tail[-1] - tail[0])
        vol = np.abs(np.diff(tail, axis=0)).sum(axis=0)
        with np.errstate(divide="ignore", invalid="ignore"):
            values = np.where(np.abs(vol) > _ZERO_EPS, change / vol, 0.0)
    elif factor_id == "volume_ratio":
        period = _period(merged)
        win = fields["volume"][-period:]
        avg = win.mean(axis=0)
        with np.errstate(divide="ignore", invalid="ignore"):
            values = np.where(np.abs(avg) > _ZERO_EPS, win[-1] / avg, np.nan)
    elif factor_id in {"volume_zscore", "mean_reversion_zscore"}:
        period = _period(merged)
        win = fields["volume" if factor_id == "volume_zscore" else "close"][-period:]
        std = win.std(axis=0, ddof=1)
        with np.errstate(divide="ignore", invalid="ignore"):
            values = np.where(std > 0.0, (win[-1] - win.mean(axis=0)) / std, 0.0)
    elif factor_id == "dema":
        period = _period(merged)
        c = fields["close"]
        first = _batch_ema_2d(c, period, scratch)
        second = _batch_ema_last_2d(first, period, scratch)
        values = 2.0 * first[-1] - second
    elif factor_id == "tema":
        period = _period(merged)
        c = fields["close"]
        first = _batch_ema_2d(c, period, scratch)
        second = _batch_ema_2d(first, period, scratch)
        third = _batch_ema_last_2d(second, period, scratch)
        values = 3.0 * first[-1] - 3.0 * second[-1] + third
    elif factor_id == "trix":
        period = _period(merged)
        c = fields["close"]
        first = _batch_ema_2d(c, period, scratch)
        second = _batch_ema_2d(first, period, scratch)
        third = _batch_ema_2d(second, period, scratch)
        with np.errstate(divide="ignore", invalid="ignore"):
            values = np.where(np.abs(third[-2]) > _ZERO_EPS, third[-1] / third[-2] - 1.0, np.nan)
    elif factor_id == "zlema":
        period = _period(merged)
        lag = max(1, (period - 1) // 2)
        c = fields["close"]
        adjusted = c[lag:] + (c[lag:] - c[:-lag])
        values = _batch_ema_last_2d(adjusted, period, scratch)
    elif factor_id == "hma":
        period = _period(merged)
        c = fields["close"]
        values = np.fromiter(
            (_hma_array(c[:, j], period) for j in range(n_syms)),
            dtype=np.float64,
            count=n_syms,
        )
    elif factor_id == "kama":
        period = _period(merged)
        fast = _period(merged, "fast_period", minimum=1)
        slow = _period(merged, "slow_period", minimum=2)
        c = fields["close"]
        abs_diffs = np.abs(np.diff(c, axis=0))
        cs = np.empty_like(c)
        cs[0] = 0.0
        np.cumsum(abs_diffs, axis=0, out=cs[1:])
        kama = c[:period].mean(axis=0)
        fast_c = 2.0 / (fast + 1.0)
        slow_c = 2.0 / (slow + 1.0)
        diff_c = fast_c - slow_c
        vol = np.empty(n_syms, dtype=np.float64)
        eff = np.empty(n_syms, dtype=np.float64)
        dx = np.empty(n_syms, dtype=np.float64)
        for t in range(period, common_len):
            np.subtract(cs[t], cs[t - period], out=vol)
            np.abs(np.subtract(c[t], c[t - period], out=eff), out=eff)
            np.divide(eff, vol, out=eff, where=np.abs(vol) > _ZERO_EPS)
            vol_zero = np.abs(vol) <= _ZERO_EPS
            if bool(vol_zero.any()):
                eff[vol_zero] = 0.0
            eff *= diff_c
            eff += slow_c
            eff *= eff
            np.subtract(c[t], kama, out=dx)
            dx *= eff
            kama += dx
        values = kama
    elif factor_id == "tsi":
        slow = _period(merged, "slow_period", minimum=2)
        fast = _period(merged, "fast_period", minimum=2)
        mom = np.diff(fields["close"], axis=0)
        num_v = _batch_ema_last_2d(_batch_ema_2d(mom, slow, scratch), fast, scratch)
        den_v = _batch_ema_last_2d(_batch_ema_2d(np.abs(mom), slow, scratch), fast, scratch)
        with np.errstate(divide="ignore", invalid="ignore"):
            values = np.where(np.abs(den_v) > _ZERO_EPS, 100.0 * num_v / den_v, 0.0)
    elif factor_id == "kdj":
        period = _period(merged)
        k_period = _period(merged, "k_period", minimum=1)
        d_period = _period(merged, "d_period", minimum=1)
        output = _choice(merged, "output", {"k", "d", "j"}, "j")
        h = fields["high"]
        l = fields["low"]
        c = fields["close"]
        k_val = np.full(n_syms, 50.0, dtype=np.float64)
        d_val = np.full(n_syms, 50.0, dtype=np.float64)
        k_alpha = 1.0 / float(k_period)
        d_alpha = 1.0 / float(d_period)
        cur_max = np.empty(n_syms, dtype=np.float64)
        cur_min = np.empty(n_syms, dtype=np.float64)
        rsv = np.empty(n_syms, dtype=np.float64)
        for t in range(period - 1, common_len):
            start = t - period + 1
            np.max(h[start : t + 1], axis=0, out=cur_max)
            np.min(l[start : t + 1], axis=0, out=cur_min)
            span = cur_max - cur_min
            np.subtract(c[t], cur_min, out=rsv)
            rsv *= 100.0
            np.divide(rsv, span, out=rsv, where=span > 0.0)
            if not bool((span > 0.0).all()):
                rsv[span <= 0.0] = 50.0
            np.subtract(rsv, k_val, out=scratch)
            scratch *= k_alpha
            k_val += scratch
            np.subtract(k_val, d_val, out=scratch)
            scratch *= d_alpha
            d_val += scratch
        if output == "k":
            values = k_val
        elif output == "d":
            values = d_val
        else:
            values = 3.0 * k_val - 2.0 * d_val
    elif factor_id == "adx":
        period = _period(merged)
        output = _choice(merged, "output", {"adx", "plus_di", "minus_di"}, "adx")
        h = fields["high"]
        l = fields["low"]
        c = fields["close"]
        tr = _batch_true_range_2d(h, l, c)[1:]
        up = h[1:] - h[:-1]
        down = l[:-1] - l[1:]
        plus_mask = (up > down) & (up > 0.0)
        minus_mask = (down > up) & (down > 0.0)
        plus_dm = np.where(plus_mask, up, 0.0)
        del plus_mask
        minus_dm = np.where(minus_mask, down, 0.0)
        del minus_mask, up, down
        s_tr = tr[:period].sum(axis=0)
        s_p = plus_dm[:period].sum(axis=0)
        s_m = minus_dm[:period].sum(axis=0)
        m_len = tr.shape[0]
        dx_arr = np.empty((m_len - period + 1, n_syms), dtype=np.float64)
        p_di = np.empty(n_syms, dtype=np.float64)
        m_di = np.empty(n_syms, dtype=np.float64)
        tot = np.empty(n_syms, dtype=np.float64)
        num = np.empty(n_syms, dtype=np.float64)
        scaled_p = np.empty(n_syms, dtype=np.float64)
        scaled_m = np.empty(n_syms, dtype=np.float64)
        step_tr = np.empty(n_syms, dtype=np.float64)
        step_p = np.empty(n_syms, dtype=np.float64)
        step_m = np.empty(n_syms, dtype=np.float64)
        for idx in range(m_len - period + 1):
            if idx > 0:
                t = idx + period - 1
                np.divide(s_tr, period, out=step_tr)
                s_tr -= step_tr
                s_tr += tr[t]
                np.divide(s_p, period, out=step_p)
                s_p -= step_p
                s_p += plus_dm[t]
                np.divide(s_m, period, out=step_m)
                s_m -= step_m
                s_m += minus_dm[t]
            np.multiply(s_p, 100.0, out=scaled_p)
            np.multiply(s_m, 100.0, out=scaled_m)
            np.divide(scaled_p, s_tr, out=p_di, where=np.abs(s_tr) > _ZERO_EPS)
            np.divide(scaled_m, s_tr, out=m_di, where=np.abs(s_tr) > _ZERO_EPS)
            s_tr_zero = np.abs(s_tr) <= _ZERO_EPS
            if bool(s_tr_zero.any()):
                p_di[s_tr_zero] = 0.0
                m_di[s_tr_zero] = 0.0
            np.add(p_di, m_di, out=tot)
            np.subtract(p_di, m_di, out=num)
            np.abs(num, out=num)
            num *= 100.0
            np.divide(num, tot, out=dx_arr[idx], where=np.abs(tot) > _ZERO_EPS)
            tot_zero = np.abs(tot) <= _ZERO_EPS
            if bool(tot_zero.any()):
                dx_arr[idx, tot_zero] = 0.0
        if output == "adx":
            adx_val = dx_arr[0].copy()
            p_minus_1 = float(period - 1)
            p_float = float(period)
            for t in range(1, dx_arr.shape[0]):
                adx_val *= p_minus_1
                adx_val += dx_arr[t]
                adx_val /= p_float
            values = adx_val
        elif output == "plus_di":
            values = p_di
        else:
            values = m_di
    elif factor_id in {"atr", "atr_pct", "keltner_channels"}:
        h = fields["high"]
        l = fields["low"]
        c = fields["close"]
        tr = _batch_true_range_2d(h, l, c)
        if factor_id == "atr":
            values = _batch_wilder_last_2d(tr, _period(merged), scratch)
        elif factor_id == "atr_pct":
            atr_v = _batch_wilder_last_2d(tr, _period(merged), scratch)
            with np.errstate(divide="ignore", invalid="ignore"):
                values = np.where(np.abs(c[-1]) > _ZERO_EPS, atr_v / c[-1], np.nan)
        else:
            period = _period(merged)
            atr_period = _period(merged, "atr_period", minimum=2)
            mult = _positive_float(merged, "multiplier", 2.0)
            output = _choice(merged, "output", {"upper", "middle", "lower", "position"}, "position")
            mid = _batch_ema_last_2d(c, period, scratch)
            atr_v = _batch_wilder_last_2d(tr, atr_period, scratch)
            upper = mid + mult * atr_v
            lower = mid - mult * atr_v
            if output == "upper":
                values = upper
            elif output == "middle":
                values = mid
            elif output == "lower":
                values = lower
            else:
                width = upper - lower
                values = np.where(width > 0.0, (c[-1] - lower) / width, 0.5)
    elif factor_id == "obv":
        period = _period(merged)
        output = _choice(merged, "output", {"value", "slope"}, "slope")
        c = fields["close"]
        v = fields["volume"]
        direction = np.sign(np.diff(c, axis=0))
        obv_mat = np.empty_like(c)
        obv_mat[0] = 0.0
        np.cumsum(direction * v[1:], axis=0, out=obv_mat[1:])
        if output == "value":
            values = obv_mat[-1]
        else:
            denom = np.abs(v[-period:]).sum(axis=0)
            diff_v = obv_mat[-1] - obv_mat[-period - 1]
            with np.errstate(divide="ignore", invalid="ignore"):
                values = np.where(np.abs(denom) > _ZERO_EPS, diff_v / denom, 0.0)
    elif factor_id == "ad_line":
        period = _period(merged)
        output = _choice(merged, "output", {"value", "slope"}, "slope")
        h, l, c, v = fields["high"], fields["low"], fields["close"], fields["volume"]
        with np.errstate(divide="ignore", invalid="ignore"):
            spread = h - l
            mult = np.where(np.abs(spread) > _ZERO_EPS, ((c - l) - (h - c)) / spread, 0.0)
        ad_mat = np.cumsum(mult * v, axis=0)
        if output == "value":
            values = ad_mat[-1]
        else:
            denom = np.abs(v[-period:]).sum(axis=0)
            diff_v = ad_mat[-1] - ad_mat[-period - 1]
            with np.errstate(divide="ignore", invalid="ignore"):
                values = np.where(np.abs(denom) > _ZERO_EPS, diff_v / denom, 0.0)
    elif factor_id == "chaikin_oscillator":
        fast = _period(merged, "fast_period", minimum=2)
        slow = _period(merged, "slow_period", minimum=2)
        h, l, c, v = fields["high"], fields["low"], fields["close"], fields["volume"]
        with np.errstate(divide="ignore", invalid="ignore"):
            spread = h - l
            mult = np.where(np.abs(spread) > _ZERO_EPS, ((c - l) - (h - c)) / spread, 0.0)
        ad_mat = np.cumsum(mult * v, axis=0)
        fast_v = _batch_ema_last_2d(ad_mat, fast, scratch)
        slow_v = _batch_ema_last_2d(ad_mat, slow, scratch)
        scale = v[-slow:].mean(axis=0)
        with np.errstate(divide="ignore", invalid="ignore"):
            values = np.where(np.abs(scale) > _ZERO_EPS, (fast_v - slow_v) / scale, 0.0)
    elif factor_id == "elder_ray":
        period = _period(merged)
        output = _choice(merged, "output", {"bull", "bear"}, "bull")
        avg = _batch_ema_last_2d(fields["close"], period, scratch)
        field_arr = fields["high"][-1] if output == "bull" else fields["low"][-1]
        values = field_arr - avg
    elif factor_id == "force_index":
        period = _period(merged)
        raw = np.diff(fields["close"], axis=0) * fields["volume"][1:]
        values = _batch_ema_last_2d(raw, period, scratch)
    elif factor_id == "amihud_illiquidity":
        period = _period(merged)
        tail_c = fields["close"][-(period + 1) :]
        abs_r = np.abs(tail_c[1:] / tail_c[:-1] - 1.0)
        tv = tail_c[1:] * fields["volume"][-period:]
        with np.errstate(divide="ignore", invalid="ignore"):
            ratio = abs_r / np.where(tv > 0.0, tv, np.nan)
            values = ratio.mean(axis=0)
    elif factor_id == "parkinson_volatility":
        period = _period(merged)
        l_w = fields["low"][-period:]
        with np.errstate(divide="ignore", invalid="ignore"):
            log_hl = np.where(np.abs(l_w) > _ZERO_EPS, np.log(fields["high"][-period:] / l_w), np.nan)
            var = np.mean(log_hl * log_hl, axis=0) / (4.0 * math.log(2.0))
        values = np.sqrt(np.maximum(0.0, var) * 252.0)
    elif factor_id == "garman_klass_volatility":
        period = _period(merged)
        l_w = fields["low"][-period:]
        o_w = fields["open"][-period:]
        with np.errstate(divide="ignore", invalid="ignore"):
            log_hl = np.where(np.abs(l_w) > _ZERO_EPS, np.log(fields["high"][-period:] / l_w), np.nan)
            log_co = np.where(np.abs(o_w) > _ZERO_EPS, np.log(fields["close"][-period:] / o_w), np.nan)
            terms = 0.5 * (log_hl * log_hl) - (2.0 * math.log(2.0) - 1.0) * (log_co * log_co)
            var = np.mean(terms, axis=0)
        values = np.sqrt(np.maximum(0.0, var) * 252.0)

    if values is None:
        return None
    return values

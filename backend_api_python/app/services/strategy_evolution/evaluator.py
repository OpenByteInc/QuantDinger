"""Prepared Strategy V2 evaluator for one evolution study."""

from __future__ import annotations

from datetime import datetime, timedelta
import math
from typing import Any

import numpy as np
import pandas as pd

from app.services.strategy_v2 import StrategyV2BacktestService
from app.services.strategy_v2.contract import inspect_strategy_v2
from app.services.strategy_v2.frequencies import periods_per_year
from app.services.strategy_v2.service import (
    _attach_catalog_products,
    _enforce_backtest_range,
    _warmup_calendar_days,
)


class PreparedEvolutionEvaluator:
    """Load a study's market data once and reuse in-memory slices."""

    def __init__(
        self,
        *,
        backtest_service: StrategyV2BacktestService,
        user_id: int,
        code: str,
        start_date: datetime,
        end_date: datetime,
        initial_capital: float,
        leverage_enabled: bool,
        leverage: float,
        source_id: int,
        strategy_name: str,
        candidate_limit: int | None = None,
    ) -> None:
        self.user_id = user_id
        self.code = code
        self.initial_capital = initial_capital
        self.leverage_enabled = leverage_enabled
        self.leverage = leverage
        self.source_id = source_id
        self.strategy_name = strategy_name
        self._frames: dict[tuple[str, str, str, str, str, str, str], pd.DataFrame] = {}
        self._frame_ns_index: dict[tuple[str, str, str, str, str, str, str], tuple[pd.DataFrame, np.ndarray | None]] = {}
        self._results: dict[tuple[Any, ...], dict[str, Any]] = {}
        self.stats = {"backtestRuns": 0, "cacheHits": 0}

        program = inspect_strategy_v2(code)
        manifest = program.manifest
        self.strategy_type = manifest.strategy_type
        self.universe_kind = manifest.universe.kind
        self.driving_frequency = manifest.driving_frequency
        self.warmup_bars = manifest.warmup_bars
        candidates, universe_id = backtest_service.resolve_candidates(
            user_id=user_id,
            manifest=manifest,
            start_date=start_date,
            end_date=end_date,
        )
        self.universe_id = universe_id
        self.universe_size = len(candidates)
        self.symbol_coverage_estimated = bool(
            candidate_limit and self.universe_size > int(candidate_limit)
        )
        if self.symbol_coverage_estimated:
            indices = _spread_indices(self.universe_size, int(candidate_limit))
            candidates = [candidates[index] for index in indices]
        self.symbols_checked = len(candidates)
        _attach_catalog_products(candidates)
        fetch_starts = {
            frequency: start_date
            - timedelta(
                days=_warmup_calendar_days(
                    frequency,
                    manifest.warmup_bars,
                    candidates,
                )
            )
            for frequency in manifest.frequencies
        }
        for frequency in manifest.frequencies:
            _enforce_backtest_range(
                candidates=candidates,
                timeframe=frequency,
                start_date=start_date,
                end_date=end_date,
                warmup_bars=manifest.warmup_bars,
                fetch_start=fetch_starts[frequency],
            )
        frequency_frames, skipped = backtest_service.fetch_frequency_frames(
            candidates,
            manifest.frequencies,
            fetch_starts,
            end_date,
        )
        driving_frames = frequency_frames.get(self.driving_frequency, {})
        self.symbols_used = len(driving_frames)
        self.skipped_symbols = len({
            str(item.get("symbol") or "")
            for item in skipped
            if str(item.get("symbol") or "")
        })
        for frequency, frames in frequency_frames.items():
            for member in candidates:
                frame = frames.get(str(member.get("key") or ""))
                if frame is None or frame.empty:
                    continue
                self._frames[self._identity(member, frequency)] = frame

        self.backtest_service = StrategyV2BacktestService(
            repository=backtest_service.repository,
            universe_service=backtest_service.universe_service,
            frame_fetcher=self._fetch_frame,
            fundamental_enricher=backtest_service.fundamental_enricher,
            data_kind=backtest_service.data_kind,
            data_source=f"{backtest_service.data_source}:evolution_memory",
            snapshot_store=backtest_service.snapshot_store,
            instrument_rules_provider=_CachedInstrumentRulesProvider(backtest_service.instrument_rules_provider),
        )

    def walk_forward_context(self, start_date: datetime, end_date: datetime) -> dict[str, Any]:
        start = _naive_timestamp(start_date)
        end = _naive_timestamp(end_date)
        start_ns = _timestamp_to_ns(start)
        end_ns = _timestamp_to_ns(end)
        ns_chunks: list[np.ndarray] = []
        fallback_indices: list[pd.DatetimeIndex] = []
        for identity, frame in self._frames.items():
            if identity[2] != self.driving_frequency or frame.empty:
                continue
            idx_ns = self._get_frame_ns_index(identity, frame)
            if idx_ns is not None:
                lo = int(idx_ns.searchsorted(start_ns, side="left"))
                hi = int(idx_ns.searchsorted(end_ns, side="right"))
                if lo < hi:
                    ns_chunks.append(idx_ns[lo:hi])
            else:
                index = pd.DatetimeIndex(frame.index)
                index = index[(index >= start) & (index <= end)]
                if not index.empty:
                    fallback_indices.append(index)
        if ns_chunks or fallback_indices:
            all_chunks = list(ns_chunks)
            for index in fallback_indices:
                all_chunks.append(index.as_unit("ns").asi8)
            unique_ns = np.unique(np.concatenate(all_chunks))
            merged = pd.DatetimeIndex(unique_ns.view("datetime64[ns]"))
        else:
            merged = pd.DatetimeIndex([])
        return {
            "observations": tuple(item.to_pydatetime() for item in merged),
            "warmupBars": self.warmup_bars,
            "frequency": self.driving_frequency,
            "strategyType": self.strategy_type,
            "universeKind": self.universe_kind,
            "universeId": self.universe_id,
            "universeSize": self.universe_size,
            "symbolsChecked": self.symbols_checked,
            "symbolsUsed": self.symbols_used,
            "skippedSymbols": self.skipped_symbols,
            "symbolCoveragePercent": round(
                self.symbols_used / self.symbols_checked * 100.0,
                2,
            ) if self.symbols_checked else 0.0,
            "symbolCoverageEstimated": self.symbol_coverage_estimated,
        }

    def __call__(
        self,
        params: dict[str, Any],
        start_date: datetime,
        end_date: datetime,
        commission: float,
        slippage: float,
    ) -> dict[str, Any]:
        cache_key = (
            tuple(sorted((str(key), repr(value)) for key, value in params.items())),
            start_date.isoformat(),
            end_date.isoformat(),
            float(commission),
            float(slippage),
        )
        cached = self._results.get(cache_key)
        if cached is not None:
            self.stats["cacheHits"] += 1
            return cached
        self.stats["backtestRuns"] += 1
        _run_id, result = self.backtest_service.run(
            user_id=self.user_id,
            code=self.code,
            start_date=start_date,
            end_date=end_date,
            initial_capital=self.initial_capital,
            leverage_enabled=self.leverage_enabled,
            leverage=self.leverage,
            commission=commission,
            slippage=slippage,
            params=params,
            persist=False,
            source_id=self.source_id,
            strategy_name=self.strategy_name,
            analysis_only=True,
        )
        self._results[cache_key] = result
        return result

    def evaluate_plan(
        self,
        params: dict[str, Any],
        folds: tuple[Any, ...],
        commission: float,
        slippage: float,
    ) -> list[tuple[dict[str, Any], dict[str, Any]]]:
        if not folds:
            return []
        result = self(
            params,
            folds[0].train_start,
            folds[-1].validation_end,
            commission,
            slippage,
        )
        indexed = _IndexedResult(result)
        return [
            (
                indexed.slice(fold.train_start, fold.train_end),
                indexed.slice(fold.validation_start, fold.validation_end),
            )
            for fold in folds
        ]

    def _get_frame_ns_index(
        self,
        identity: tuple[str, str, str, str, str, str, str],
        frame: pd.DataFrame,
    ) -> np.ndarray | None:
        cache = getattr(self, "_frame_ns_index", None)
        if cache is None:
            cache = {}
            self._frame_ns_index = cache
        entry = cache.get(identity)
        if entry is not None and entry[0] is frame:
            return entry[1]
        idx_ns = _monotonic_naive_ns_index(frame.index)
        cache[identity] = (frame, idx_ns)
        return idx_ns

    def _fetch_frame(
        self,
        market: str,
        symbol: str,
        timeframe: str,
        start_date: datetime,
        end_date: datetime,
        *,
        market_type: str = "",
        exchange_id: str = "",
        instrument_id: str = "",
        api_family: str = "",
    ) -> pd.DataFrame:
        identity = (
            str(market or ""),
            str(symbol or ""),
            str(timeframe or "").lower(),
            str(market_type or ""),
            str(exchange_id or ""),
            str(instrument_id or ""),
            str(api_family or ""),
        )
        frame = self._frames.get(identity)
        if frame is None or frame.empty:
            return pd.DataFrame()
        idx_ns = self._get_frame_ns_index(identity, frame)
        if idx_ns is not None:
            start_ns = _timestamp_to_ns(_naive_timestamp(start_date))
            end_ns = _timestamp_to_ns(_naive_timestamp(end_date))
            lo = int(idx_ns.searchsorted(start_ns, side="left"))
            hi = int(idx_ns.searchsorted(end_ns, side="right"))
            return frame.iloc[lo:hi].copy(deep=False)
        start = _naive_timestamp(start_date)
        end = _naive_timestamp(end_date)
        return frame.loc[(frame.index >= start) & (frame.index <= end)].copy(deep=False)

    @staticmethod
    def _identity(member: dict[str, Any], frequency: str) -> tuple[str, str, str, str, str, str, str]:
        return (
            str(member.get("market") or ""),
            str(member.get("symbol") or ""),
            str(frequency or "").lower(),
            str(member.get("market_type") or ""),
            str(member.get("exchange_id") or ""),
            str(member.get("instrument_id") or ""),
            str(member.get("api_family") or ""),
        )


class _CachedInstrumentRulesProvider:
    def __init__(self, provider: Any) -> None:
        self.provider = provider
        self.cache: dict[tuple[Any, ...], Any] = {}

    def historical_snapshot(self, candidates, **kwargs):
        identity = tuple(
            sorted(
                (
                    str(item.get("market") or ""),
                    str(item.get("symbol") or ""),
                    str(item.get("exchange_id") or ""),
                    str(item.get("instrument_id") or ""),
                )
                for item in candidates
            )
        )
        key = (
            identity,
            str(kwargs.get("snapshot_id") or ""),
            str(kwargs.get("as_of") or ""),
            bool(kwargs.get("persist")),
        )
        if key not in self.cache:
            self.cache[key] = self.provider.historical_snapshot(candidates, **kwargs)
        return self.cache[key]


def _naive_timestamp(value: Any) -> pd.Timestamp:
    timestamp = pd.Timestamp(value)
    if timestamp.tzinfo is not None:
        timestamp = timestamp.tz_convert("UTC").tz_localize(None)
    return timestamp


def _timestamp_to_ns(timestamp: pd.Timestamp) -> int:
    if timestamp.unit == "ns":
        return int(timestamp.value)
    return int(timestamp.as_unit("ns").value)


def _spread_indices(total: int, count: int) -> tuple[int, ...]:
    if count >= total:
        return tuple(range(total))
    if count <= 1:
        return (0,)
    return tuple(round(index * (total - 1) / (count - 1)) for index in range(count))


def _monotonic_naive_ns_index(index: pd.Index) -> np.ndarray | None:
    if (
        isinstance(index, pd.DatetimeIndex)
        and index.tz is None
        and not index.hasnans
        and index.is_monotonic_increasing
    ):
        if index.unit == "ns":
            return index.asi8
        try:
            return index.as_unit("ns").asi8
        except (ValueError, OverflowError):
            return None
    return None


def _parse_naive_ns_array(raw_values: list[Any]) -> tuple[np.ndarray, np.ndarray]:
    n = len(raw_values)
    if n == 0:
        return np.empty(0, dtype=np.intp), np.empty(0, dtype=np.int64)
    try:
        parsed = pd.to_datetime(raw_values, utc=True, format="ISO8601")
        if not parsed.isna().any():
            ns = parsed.asi8 if parsed.unit == "ns" else parsed.as_unit("ns").asi8
            return np.arange(n, dtype=np.intp), ns
    except (ValueError, TypeError, OverflowError):
        pass
    positions: list[int] = []
    ns_values: list[int] = []
    for index, value in enumerate(raw_values):
        if not value:
            continue
        try:
            ns_values.append(_timestamp_to_ns(_naive_timestamp(value)))
            positions.append(index)
        except (TypeError, ValueError, OverflowError):
            continue
    return np.asarray(positions, dtype=np.intp), np.asarray(ns_values, dtype=np.int64)


class _IndexedResult:
    """Pre-parsed, stably sorted index for O(log N + |slice|) walk-forward slicing."""

    __slots__ = (
        "ann_sqrt",
        "eq_ns",
        "eq_items",
        "eq_vals",
        "eq_all_str_time",
        "eq_times",
        "tr_ns",
        "tr_items",
        "tr_positions",
        "ex_positions",
        "tr_win_prefix",
        "ex_ns",
        "ex_items",
    )

    def __init__(self, result: dict[str, Any]) -> None:
        manifest = result.get("manifest") or {}
        frequency = str(manifest.get("drivingFrequency") or "1d")
        markets = manifest.get("markets") or []
        self.ann_sqrt = math.sqrt(periods_per_year(frequency, markets))

        raw_curve: list[dict[str, Any]] = []
        raw_curve_ts: list[Any] = []
        all_str_time = True
        for item in (result.get("equityCurve") or []):
            raw_time = item.get("time")
            raw_date = item.get("date")
            ts_val = raw_time or raw_date
            if not ts_val:
                continue
            raw_curve.append(item)
            raw_curve_ts.append(ts_val)
            if not (isinstance(raw_time, str) and raw_time):
                all_str_time = False

        eq_pos, eq_ns = _parse_naive_ns_array(raw_curve_ts)
        if eq_ns.size:
            eq_order = np.argsort(eq_ns, kind="mergesort")
            self.eq_ns: np.ndarray = eq_ns[eq_order]
            eq_order_list = eq_pos[eq_order].tolist()
            self.eq_items: list[dict[str, Any]] = [raw_curve[i] for i in eq_order_list]
            self.eq_vals: np.ndarray = np.fromiter(
                (float(item.get("value") or 0.0) for item in self.eq_items),
                dtype=np.float64,
                count=len(self.eq_items),
            )
            self.eq_all_str_time = all_str_time
            if all_str_time:
                self.eq_times: list[str] = []
            else:
                self.eq_times = [
                    str(item.get("time"))
                    if isinstance(item.get("time"), str) and item.get("time")
                    else (
                        str(item.get("time"))
                        if item.get("time")
                        else pd.Timestamp(int(ns), unit="ns").isoformat()
                    )
                    for item, ns in zip(self.eq_items, self.eq_ns.tolist())
                ]
        else:
            self.eq_ns = np.empty(0, dtype=np.int64)
            self.eq_items = []
            self.eq_vals = np.empty(0, dtype=np.float64)
            self.eq_all_str_time = True
            self.eq_times = []

        self.tr_positions = self.ex_positions = None
        raw_trades = result.get("closedTrades") or result.get("trades") or []
        tr_pos, tr_ns = _parse_naive_ns_array([item.get("exit_time") or item.get("time") for item in raw_trades])
        if tr_ns.size:
            tr_order = np.argsort(tr_ns, kind="mergesort")
            self.tr_ns: np.ndarray = tr_ns[tr_order]
            tr_pos_list = tr_pos[tr_order].tolist()
            if not np.all(tr_order[:-1] < tr_order[1:]):
                self.tr_positions = tr_pos_list
            self.tr_items: list[dict[str, Any]] = [raw_trades[i] for i in tr_pos_list]
            wins = np.fromiter(
                (1 if float(item.get("profit") or 0.0) > 0.0 else 0 for item in self.tr_items),
                dtype=np.int64,
                count=len(self.tr_items),
            )
            self.tr_win_prefix: np.ndarray = np.empty(len(wins) + 1, dtype=np.int64)
            self.tr_win_prefix[0] = 0
            np.cumsum(wins, out=self.tr_win_prefix[1:])
        else:
            self.tr_ns = np.empty(0, dtype=np.int64)
            self.tr_items = []
            self.tr_win_prefix = np.zeros(1, dtype=np.int64)

        raw_execs = result.get("executions") or result.get("rawTrades") or []
        ex_pos, ex_ns = _parse_naive_ns_array([item.get("time") or item.get("eventTime") for item in raw_execs])
        if ex_ns.size:
            ex_order = np.argsort(ex_ns, kind="mergesort")
            self.ex_ns: np.ndarray = ex_ns[ex_order]
            ex_pos_list = ex_pos[ex_order].tolist()
            if not np.all(ex_order[:-1] < ex_order[1:]):
                self.ex_positions = ex_pos_list
            self.ex_items: list[dict[str, Any]] = [raw_execs[i] for i in ex_pos_list]
        else:
            self.ex_ns = np.empty(0, dtype=np.int64)
            self.ex_items = []

    def slice(self, start_date: datetime, end_date: datetime) -> dict[str, Any]:
        start_ns = _timestamp_to_ns(_naive_timestamp(start_date))
        end_ns = _timestamp_to_ns(_naive_timestamp(end_date))

        lo = int(self.eq_ns.searchsorted(start_ns, side="left"))
        hi = int(self.eq_ns.searchsorted(end_ns, side="right"))
        if lo >= hi:
            return {
                "totalReturn": 0.0,
                "sharpeRatio": 0.0,
                "maxDrawdown": 0.0,
                "winRate": 0.0,
                "totalTrades": 0,
                "totalExecutions": 0,
                "sampleCount": 0,
                "equityCurve": [],
            }

        vals = self.eq_vals[lo:hi]
        baseline = float(self.eq_vals[lo - 1]) if lo > 0 else float(vals[0])
        sharpe = _compute_slice_sharpe(vals, baseline, self.ann_sqrt)

        init_peak = baseline if baseline > 0.0 else float(vals[0])
        peaks = np.maximum(init_peak, np.maximum.accumulate(vals))
        with np.errstate(divide="ignore", invalid="ignore"):
            dd = np.where(peaks > 0.0, (vals / peaks - 1.0) * 100.0, 0.0)
        worst_drawdown = min(0.0, float(dd.min()))
        dd_list = dd.tolist()

        items = self.eq_items
        if self.eq_all_str_time:
            sliced_curve: list[dict[str, Any]] = []
            append = sliced_curve.append
            for item, drawdown in zip(items[lo:hi], dd_list):
                row = item.copy()
                row["drawdown"] = drawdown
                append(row)
        else:
            times = self.eq_times
            sliced_curve = []
            append = sliced_curve.append
            for idx, drawdown in zip(range(lo, hi), dd_list):
                row = items[idx].copy()
                row["time"] = times[idx]
                row["drawdown"] = drawdown
                append(row)

        t_lo = int(self.tr_ns.searchsorted(start_ns, side="left"))
        t_hi = int(self.tr_ns.searchsorted(end_ns, side="right"))
        closed_trades = self.tr_items[t_lo:t_hi]
        if self.tr_positions is not None:
            closed_trades = [row for _, row in sorted(zip(self.tr_positions[t_lo:t_hi], closed_trades))]
        wins = int(self.tr_win_prefix[t_hi] - self.tr_win_prefix[t_lo])

        x_lo = int(self.ex_ns.searchsorted(start_ns, side="left"))
        x_hi = int(self.ex_ns.searchsorted(end_ns, side="right"))
        executions = self.ex_items[x_lo:x_hi]
        if self.ex_positions is not None:
            executions = [row for _, row in sorted(zip(self.ex_positions[x_lo:x_hi], executions))]

        return {
            "totalReturn": (float(vals[-1]) / baseline - 1.0) * 100.0 if baseline > 0.0 else 0.0,
            "sharpeRatio": sharpe,
            "maxDrawdown": worst_drawdown,
            "winRate": wins / len(closed_trades) * 100.0 if closed_trades else 0.0,
            "totalTrades": len(closed_trades),
            "totalExecutions": len(executions),
            "sampleCount": len(sliced_curve),
            "equityCurve": sliced_curve,
            "closedTrades": closed_trades,
            "executions": executions,
        }


def _compute_slice_sharpe(vals: np.ndarray, baseline: float, ann_sqrt: float) -> float:
    if baseline > 0.0:
        seq = np.empty(vals.size + 1, dtype=np.float64)
        seq[0] = baseline
        seq[1:] = vals
    else:
        seq = vals
    if seq.size < 2:
        return 0.0
    prev = seq[:-1]
    curr = seq[1:]
    if not np.any(np.isclose(prev, 0.0, atol=1e-15, rtol=0.0)):
        returns = (curr - prev) / prev
    else:
        with np.errstate(divide="ignore", invalid="ignore"):
            returns = (curr - prev) / prev
            returns = returns[~np.isnan(returns)]
    if returns.size == 0:
        return 0.0
    with np.errstate(invalid="ignore"):
        volatility = float(np.std(returns, ddof=0))
    if volatility > 1e-12:
        return float(np.mean(returns) / volatility * ann_sqrt)
    return 0.0


def _slice_result(result: dict[str, Any], start_date: datetime, end_date: datetime) -> dict[str, Any]:
    return _IndexedResult(result).slice(start_date, end_date)

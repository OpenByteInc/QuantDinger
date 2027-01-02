"""Point-in-time cross-sectional factor research for Strategy API V2 universes."""

from __future__ import annotations

import math
from statistics import median
from typing import Any, Mapping, Sequence

import numpy as np
import pandas as pd


def _average_ranks(values: np.ndarray) -> np.ndarray:
    """Compute 1-based average-tie ranks matching pandas Series.rank(method='average')."""
    n = values.size
    if n == 0:
        return np.empty(0, dtype=np.float64)
    order = np.argsort(values, kind="quicksort")
    sorted_vals = values[order]
    diffs = np.empty(n, dtype=bool)
    diffs[0] = True
    if n > 1:
        diffs[1:] = sorted_vals[1:] != sorted_vals[:-1]
    ranks = np.empty(n, dtype=np.float64)
    if bool(diffs.all()):
        ranks[order] = np.arange(1.0, float(n + 1.0), dtype=np.float64)
        return ranks
    starts = np.flatnonzero(diffs)
    ends = np.empty_like(starts)
    ends[:-1] = starts[1:]
    ends[-1] = n
    avg = 0.5 * (starts + ends + 1.0)
    ranks[order] = np.repeat(avg, ends - starts)
    return ranks


def _pearson_corr(x: np.ndarray, y: np.ndarray) -> float:
    """Compute Pearson correlation for 1D float64 arrays without pandas overhead."""
    n = x.size
    if n < 2:
        return math.nan
    dx = x - float(x.mean())
    dy = y - float(y.mean())
    denom_sq = float(np.dot(dx, dx)) * float(np.dot(dy, dy))
    if denom_sq <= 0.0 or not math.isfinite(denom_sq):
        return math.nan
    return float(np.dot(dx, dy)) / math.sqrt(denom_sq)


def _spearman_corr(x: np.ndarray, y: np.ndarray) -> float:
    """Compute Spearman rank correlation matching pandas rank('average').corr()."""
    n = x.size
    if n < 2:
        return math.nan
    rx = _average_ranks(x)
    ry = _average_ranks(y)
    mid = 0.5 * (n + 1.0)
    dx = rx - mid
    dy = ry - mid
    denom_sq = float(np.dot(dx, dx)) * float(np.dot(dy, dy))
    if denom_sq <= 0.0 or not math.isfinite(denom_sq):
        return math.nan
    return float(np.dot(dx, dy)) / math.sqrt(denom_sq)


def _qcut_rank_first_bins(size: int, groups: int) -> np.ndarray:
    """Return 1-based group labels in rank-first sorted order, matching pd.qcut."""
    quantiles = np.linspace(0.0, 1.0, groups + 1)
    mask = (groups * quantiles) != np.arange(groups + 1)
    quantiles[mask] = np.nextafter(quantiles[mask], 1.0)
    idx = quantiles * float(size - 1)
    lo = np.floor(idx).astype(np.intp)
    hi = np.ceil(idx).astype(np.intp)
    frac = idx - lo
    edges = (lo + 1.0) + (hi - lo) * frac
    return np.searchsorted(edges[1:-1], np.arange(1.0, float(size + 1.0)), side="left") + 1


def _neutralize_array(values: np.ndarray, codes: np.ndarray, n_groups: int) -> np.ndarray:
    """Subtract per-sector means (global mean for singleton sectors) in NumPy."""
    counts = np.bincount(codes, minlength=n_groups)
    sums = np.bincount(codes, weights=values, minlength=n_groups)
    global_mean = float(sums.sum()) / float(values.size)
    elem_counts = counts[codes]
    safe_counts = np.where(elem_counts >= 2, elem_counts, 1)
    group_means = sums[codes] / safe_counts
    return values - np.where(elem_counts >= 2, group_means, global_mean)

from app.services.factors import (
    FactorError,
    compute_catalog_factor,
    compute_factor,
    compute_panel_factor,
    compute_talib_indicator,
    factor_warmup_bars,
    get_factor,
    get_factor_metadata,
)
from app.services.custom_factors import CustomFactorError, compute_custom_factor
from app.services.factors.talib_adapter import talib_warmup_bars


class FactorResearchEngine:
    _FUNDAMENTAL_FIELDS = {
        "value": "pe_ratio",
        "quality": "return_on_equity",
        "size": "market_cap",
    }
    _CORRELATION_FACTORS = (
        "momentum_20",
        "volatility_20",
        "reversal_5",
        "rsi",
        "amihud_illiquidity",
        "skewness",
        "value",
        "quality",
        "size",
    )

    @classmethod
    def required_fields(cls, factor_id: str) -> set[str]:
        cleaned = str(factor_id or "").strip().lower()
        field = cls._FUNDAMENTAL_FIELDS.get(cleaned)
        if field:
            return {field}
        try:
            definition = get_factor(cleaned)
        except FactorError:
            return set()
        return set(definition.required_fields) if definition.factor_type == "fundamental" else set()

    @classmethod
    def warmup_bars(cls, factor_id: str, params: Mapping[str, Any] | None = None) -> int:
        cleaned = str(factor_id or "").strip().lower()
        if cleaned.startswith("momentum_") or cleaned.startswith("volatility_"):
            return cls._suffix_number(cleaned, 20) + 1
        if cleaned in {"reversal", "reversal_5"}:
            return 6
        if cleaned.startswith("talib:"):
            return talib_warmup_bars(cleaned, params)
        if not cleaned.startswith("qlib:"):
            try:
                return factor_warmup_bars(cleaned, params)
            except FactorError:
                pass
        try:
            metadata = get_factor_metadata(factor_id)
        except ValueError:
            return 0
        return int(metadata.get("default_warmup_bars") or 0)

    def run(
        self,
        *,
        frames: Mapping[str, pd.DataFrame],
        factor_id: str,
        factor_params: Mapping[str, Any] | None = None,
        start_date: Any,
        end_date: Any,
        groups: int = 5,
        holding_period: int = 5,
        commission: float = 0.0005,
        slippage: float = 0.0005,
        neutralize_industry: bool = False,
        members: Sequence[Mapping[str, Any]] | None = None,
        annualization_periods: float = 252.0,
        include_factor_correlation: bool = True,
        custom_factor: Mapping[str, Any] | None = None,
        factor_panel: pd.DataFrame | None = None,
        direction: int = 1,
    ) -> dict[str, Any]:
        requested_groups = max(2, min(10, int(groups or 5)))
        holding_period = max(1, int(holding_period or 5))
        factor_name = str(factor_id or "momentum_20").strip().lower()
        start = self._timestamp(start_date)
        end = self._timestamp(end_date)
        prepared = self._prepare_frames(frames, end)
        close = self._panel(prepared, "close")
        open_price = self._panel(prepared, "open")
        if close.empty or open_price.empty:
            raise ValueError("strategyV2.factorResearchNoData")

        membership = self._membership_panel(members or (), close.index, close.columns)
        research_mask = (close.index >= start) & (close.index <= end)
        research_positions = np.flatnonzero(research_mask)[::holding_period]
        if research_positions.size == 0:
            raise ValueError("strategyV2.factorResearchInsufficientObservations")
        research_dates = [close.index[int(pos)] for pos in research_positions]
        symbols = [str(col) for col in close.columns]
        symbols_sorted = all(symbols[i] <= symbols[i + 1] for i in range(len(symbols) - 1))
        n_symbols = len(symbols)
        n_dates = int(research_positions.size)
        total_bars = len(close.index)

        normalized_factor_params = dict(factor_params or {})
        raw_factor = factor_panel if factor_panel is not None else self._factor_panel(
            prepared,
            factor_name,
            close,
            normalized_factor_params,
            research_dates,
            custom_factor=custom_factor,
        )
        direction = -1 if direction == -1 else 1
        factor_sub = raw_factor.reindex(index=research_dates, columns=close.columns)
        try:
            fac_arr = factor_sub.to_numpy(dtype=np.float64, na_value=np.nan, copy=True)
        except (TypeError, ValueError):
            fac_arr = factor_sub.apply(pd.to_numeric, errors="coerce").to_numpy(
                dtype=np.float64, na_value=np.nan, copy=True
            )
        if direction == -1:
            np.negative(fac_arr, out=fac_arr)
        fac_arr[~np.isfinite(fac_arr)] = np.nan

        open_arr = open_price.to_numpy(dtype=np.float64, copy=False)
        ret_arr = np.full((n_dates, n_symbols), np.nan, dtype=np.float64)
        valid_fwd = research_positions + holding_period + 1 < total_bars
        if bool(valid_fwd.any()):
            fwd_positions = research_positions[valid_fwd]
            with np.errstate(divide="ignore", invalid="ignore"):
                fwd_vals = open_arr[fwd_positions + holding_period + 1] / open_arr[fwd_positions + 1] - 1.0
            fwd_vals[~np.isfinite(fwd_vals)] = np.nan
            ret_arr[valid_fwd] = fwd_vals

        mem_arr = membership.iloc[research_positions].to_numpy(dtype=bool, copy=False)
        ret_finite = np.isfinite(ret_arr)
        fac_finite = np.isfinite(fac_arr)
        valid_both = mem_arr & fac_finite & ret_finite
        eligible_counts = valid_both.sum(axis=1)
        eligible_cross_sections = eligible_counts[eligible_counts >= 3].tolist()
        if not eligible_cross_sections:
            raise ValueError("strategyV2.factorResearchInsufficientObservations")
        typical_cross_section = int(median(eligible_cross_sections))
        effective_groups = min(requested_groups, max(2, typical_cross_section // 2))
        min_valid_for_groups = max(3, effective_groups)

        ind_codes: np.ndarray | None = None
        n_ind_groups = 0
        if neutralize_industry:
            ind_codes, n_ind_groups = self._industry_codes_on_dates(
                prepared, close.index, close.columns, research_positions
            )

        cost_rate = max(0.0, float(commission)) + max(0.0, float(slippage))
        signal_time_strs = [str(ts) for ts in research_dates]
        realized_time_strs = [
            str(close.index[int(pos) + holding_period + 1])
            if int(pos) + holding_period + 1 < total_bars
            else ""
            for pos in research_positions
        ]

        ic_rows: list[dict[str, Any]] = []
        ic_timestamps: list[pd.Timestamp] = []
        group_rows: list[dict[str, Any]] = []
        group_returns: dict[int, list[dict[str, Any]]] = {
            index: [] for index in range(1, effective_groups + 1)
        }
        rank_autocorrelations: list[float] = []
        monotonicities: list[float] = []
        cross_section_sizes: list[int] = []
        total_observations = 0
        valid_observations = 0
        requested_observations = 0
        baseline_rows: list[dict[str, Any]] = []

        prev_rank_mask = np.zeros(n_symbols, dtype=bool)
        prev_pct_ranks = np.empty(n_symbols, dtype=np.float64)
        has_prev_ranks = False

        baseline_mask = np.zeros(n_symbols, dtype=bool)
        baseline_count = 0
        has_baseline = False

        group_masks = np.zeros((effective_groups + 1, n_symbols), dtype=bool)
        group_sizes = [0] * (effective_groups + 1)
        group_initialized = [False] * (effective_groups + 1)
        qcut_bins_cache: dict[int, np.ndarray] = {}

        for d in range(n_dates):
            active_row = mem_arr[d]
            active_count = int(np.count_nonzero(active_row))
            requested_observations += active_count
            if active_count < 3:
                continue

            ret_valid_row = active_row & ret_finite[d]
            has_ret_count = int(np.count_nonzero(ret_valid_row))
            if has_ret_count < 3:
                continue
            total_observations += has_ret_count

            valid_cols = np.flatnonzero(ret_valid_row & fac_finite[d])
            n_valid = int(valid_cols.size)
            valid_observations += n_valid
            if n_valid == 0:
                continue

            f_vals = fac_arr[d, valid_cols]
            r_vals = ret_arr[d, valid_cols]
            if ind_codes is not None:
                f_vals = _neutralize_array(f_vals, ind_codes[d, valid_cols], n_ind_groups)
            if n_valid < min_valid_for_groups:
                continue

            r_fac = _average_ranks(f_vals)
            r_ret = _average_ranks(r_vals)
            mid = 0.5 * (n_valid + 1.0)
            dx = r_fac - mid
            dy = r_ret - mid
            denom_sq = float(np.dot(dx, dx)) * float(np.dot(dy, dy))
            if denom_sq <= 0.0 or not math.isfinite(denom_sq):
                continue
            ic = float(np.dot(dx, dy)) / math.sqrt(denom_sq)
            if not math.isfinite(ic):
                continue

            cross_section_sizes.append(n_valid)
            sig_time = signal_time_strs[d]
            ic_timestamps.append(research_dates[d])
            ic_rows.append({"time": sig_time, "value": ic})

            pct_ranks = r_fac / float(n_valid)
            if has_prev_ranks:
                both = prev_rank_mask[valid_cols]
                m_common = int(np.count_nonzero(both))
                if m_common >= 3:
                    common_cols = valid_cols[both]
                    ac = _spearman_corr(prev_pct_ranks[common_cols], pct_ranks[both])
                    if math.isfinite(ac):
                        rank_autocorrelations.append(ac)
            prev_rank_mask.fill(False)
            prev_rank_mask[valid_cols] = True
            prev_pct_ranks[valid_cols] = pct_ranks
            has_prev_ranks = True

            if not has_baseline:
                baseline_turnover = 1.0
                baseline_cost = cost_rate
                has_baseline = True
            else:
                overlap = int(np.count_nonzero(baseline_mask[valid_cols]))
                baseline_turnover = 1.0 - (overlap / float(max(baseline_count, n_valid)))
                baseline_cost = 2.0 * baseline_turnover * cost_rate
            baseline_mask.fill(False)
            baseline_mask[valid_cols] = True
            baseline_count = n_valid
            baseline_rows.append({
                "time": realized_time_strs[d],
                "signalTime": sig_time,
                "netReturn": float(r_vals.mean()) - baseline_cost,
            })

            order = np.argsort(f_vals, kind="mergesort")
            bins_sorted = qcut_bins_cache.get(n_valid)
            if bins_sorted is None:
                bins_sorted = _qcut_rank_first_bins(n_valid, effective_groups)
                qcut_bins_cache[n_valid] = bins_sorted
            g_labels = np.empty(n_valid, dtype=np.intp)
            g_labels[order] = bins_sorted

            period_group_returns: list[tuple[int, float]] = []
            non_empty_groups: list[tuple[int, np.ndarray, int]] = []
            for group in range(1, effective_groups + 1):
                g_pos = np.flatnonzero(g_labels == group)
                g_size = int(g_pos.size)
                if g_size == 0:
                    continue
                g_cols = valid_cols[g_pos]
                gross_return = float(r_vals[g_pos].mean())
                if not group_initialized[group]:
                    turnover = 1.0
                    is_initial = True
                    cost_multiplier = 1.0
                    group_initialized[group] = True
                else:
                    overlap = int(np.count_nonzero(group_masks[group, g_cols]))
                    turnover = 1.0 - (overlap / float(max(group_sizes[group], g_size)))
                    is_initial = False
                    cost_multiplier = 2.0
                cost = turnover * cost_multiplier * cost_rate
                net_return = gross_return - cost
                non_empty_groups.append((group, g_cols, g_size))
                members_list = (
                    [symbols[int(col)] for col in g_cols]
                    if symbols_sorted
                    else sorted(symbols[int(col)] for col in g_cols)
                )
                observation = {
                    "time": sig_time,
                    "returnTime": realized_time_strs[d],
                    "group": group,
                    "grossReturn": gross_return,
                    "netReturn": net_return,
                    "turnover": turnover,
                    "cost": cost,
                    "isInitial": is_initial,
                    "members": members_list,
                    "memberCount": g_size,
                    "crossSectionSize": n_valid,
                }
                group_returns[group].append(observation)
                group_rows.append(observation)
                period_group_returns.append((group, gross_return))

            for group, g_cols, g_size in non_empty_groups:
                group_masks[group, :] = False
                group_masks[group, g_cols] = True
                group_sizes[group] = g_size

            if len(period_group_returns) >= 3:
                group_numbers = np.fromiter(
                    (item[0] for item in period_group_returns),
                    dtype=np.float64,
                    count=len(period_group_returns),
                )
                returns_by_group = np.fromiter(
                    (item[1] for item in period_group_returns),
                    dtype=np.float64,
                    count=len(period_group_returns),
                )
                monotonicity = _spearman_corr(group_numbers, returns_by_group)
                if math.isfinite(monotonicity):
                    monotonicities.append(monotonicity)

        if not ic_rows:
            raise ValueError("strategyV2.factorResearchInsufficientObservations")

        ic_series = pd.Series([float(item["value"]) for item in ic_rows], dtype="float64")
        ic_mean = float(ic_series.mean())
        ic_std = float(ic_series.std(ddof=1)) if len(ic_series) > 1 else 0.0
        annualization = max(1.0, float(annualization_periods or 252.0))
        if len(ic_timestamps) >= 2:
            elapsed_years = (ic_timestamps[-1] - ic_timestamps[0]).total_seconds() / (365.25 * 86_400.0)
            if elapsed_years > 0:
                ic_periods_per_year = max(
                    1.0,
                    min(annualization / holding_period, (len(ic_timestamps) - 1) / elapsed_years),
                )
            else:
                ic_periods_per_year = max(1.0, float(annualization / holding_period))
        else:
            ic_periods_per_year = max(1.0, float(annualization / holding_period))
        icir = ic_mean / ic_std * math.sqrt(ic_periods_per_year) if ic_std > 0 else 0.0
        rolling = ic_series.rolling(20, min_periods=5).mean()
        for index, item in enumerate(ic_rows):
            item["rolling"] = None if pd.isna(rolling.iloc[index]) else float(rolling.iloc[index])

        curves = []
        for group, values in group_returns.items():
            gross_nav = 1.0
            net_nav = 1.0
            points = []
            for item in values:
                gross_nav *= 1.0 + float(item["grossReturn"])
                net_nav *= 1.0 + float(item["netReturn"])
                points.append({"time": item["time"], "gross": gross_nav, "net": net_nav})
            curves.append({
                "group": group,
                "points": points,
                "finalGross": gross_nav,
                "finalNet": net_nav,
            })

        long_short = self._long_short_curve(
            group_returns.get(effective_groups, []),
            group_returns.get(1, []),
        )
        coverage = valid_observations / total_observations if total_observations else 0.0
        rebalance_rows = [item for item in group_rows if not item["isInitial"]]
        average_turnover = (
            sum(float(item["turnover"]) for item in rebalance_rows) / len(rebalance_rows)
            if rebalance_rows else 0.0
        )
        first_half = ic_series.iloc[: max(1, len(ic_series) // 2)]
        second_half = ic_series.iloc[max(1, len(ic_series) // 2):]
        sample_diagnostics = self._sample_diagnostics(
            requested_groups=requested_groups,
            effective_groups=effective_groups,
            cross_section_sizes=cross_section_sizes,
            ic_observations=len(ic_rows),
        )

        from .factor_portfolio import portfolio_summary
        selected_rows = group_returns.get(effective_groups, [])
        portfolio = portfolio_summary(selected_rows, baseline_rows)

        return {
            "methodologyVersion": 3,
            "factorId": factor_name,
            "factorParams": normalized_factor_params,
            "direction": direction,
            "portfolio": portfolio,
            "dataCoverage": {
                "requestedObservations": requested_observations,
                "pricedObservations": total_observations,
                "factorObservations": valid_observations,
                "medianCrossSectionSize": typical_cross_section,
                "firstSignal": ic_rows[0]["time"],
                "lastSignal": ic_rows[-1]["time"],
                "lastReturn": baseline_rows[-1]["time"] if baseline_rows else None,
            },
            "rankIc": ic_mean,
            "icir": icir,
            "icPositiveRate": float((ic_series > 0).mean()),
            "icSeries": ic_rows,
            "groupCurves": curves,
            "longShortCurve": long_short,
            "groupObservations": group_rows,
            "monotonicity": (
                sum(monotonicities) / len(monotonicities)
                if monotonicities else None
            ),
            "coverage": coverage,
            "missingRate": 1.0 - coverage,
            "averageTurnover": average_turnover,
            "grossLongShortReturn": float(long_short[-1]["gross"] - 1.0) if long_short else 0.0,
            "netLongShortReturn": float(long_short[-1]["net"] - 1.0) if long_short else 0.0,
            "neutralized": bool(neutralize_industry),
            "requestedGroups": requested_groups,
            "effectiveGroups": effective_groups,
            "sampleDiagnostics": sample_diagnostics,
            "pointInTimeUniverseApplied": self._has_dated_membership(members or ()),
            "factorCorrelation": (
                self._factor_correlation(
                    prepared,
                    close,
                    membership,
                    research_dates,
                    factor_name,
                    normalized_factor_params,
                    custom_factor,
                    selected_panel=raw_factor if factor_panel is None else None,
                    research_positions=research_positions,
                )
                if include_factor_correlation
                else {"factors": [], "matrix": [], "observations": []}
            ),
            "stability": {
                "firstHalfIc": float(first_half.mean()) if not first_half.empty else 0.0,
                "secondHalfIc": float(second_half.mean()) if not second_half.empty else 0.0,
                "rankAutocorrelation": (
                    sum(rank_autocorrelations) / len(rank_autocorrelations)
                    if rank_autocorrelations else 0.0
                ),
            },
            "executionAssumptions": {
                "signal": "close_point_in_time",
                "entry": "next_bar_open",
                "exit": f"open_after_{holding_period}_bars",
                "holdingPeriod": holding_period,
                "startDate": str(start.date()),
                "endDate": str(end.date()),
                "commission": commission,
                "slippage": slippage,
                "periodsPerYear": annualization,
                "icPeriodsPerYear": ic_periods_per_year,
                "longShortGrossExposure": 2.0,
                "longShortCapitalConvention": "one_unit_per_leg",
                "initialFormationExcludedFromAverageTurnover": True,
            },
        }

    @classmethod
    def _prepare_frames(
        cls,
        frames: Mapping[str, pd.DataFrame],
        end: pd.Timestamp,
    ) -> dict[str, pd.DataFrame]:
        prepared: dict[str, pd.DataFrame] = {}
        cached_raw_idx: pd.Index | None = None
        cached_cutoff = 0
        cached_full = False
        for symbol, source in frames.items():
            raw_index = source.index
            if raw_index is cached_raw_idx:
                if cached_full:
                    prepared[symbol] = source
                else:
                    prepared[symbol] = source.iloc[:cached_cutoff]
                continue
            if isinstance(raw_index, pd.DatetimeIndex):
                idx = raw_index if raw_index.tz is None else raw_index.tz_convert("UTC").tz_localize(None)
            else:
                idx = pd.to_datetime(raw_index, utc=True).tz_localize(None)
            if idx.is_monotonic_increasing:
                cutoff = int(idx.searchsorted(end, side="right"))
                cached_raw_idx = raw_index if idx is raw_index else None
                cached_cutoff = cutoff
                cached_full = cutoff == len(source)
                if idx is raw_index:
                    prepared[symbol] = source if cached_full else source.iloc[:cutoff]
                else:
                    prepared[symbol] = source.iloc[:cutoff].set_axis(idx[:cutoff])
            else:
                frame = source if idx is raw_index else source.set_axis(idx)
                frame = frame.sort_index()
                cutoff = int(frame.index.searchsorted(end, side="right"))
                prepared[symbol] = frame if cutoff == len(frame) else frame.iloc[:cutoff]
        return prepared

    @staticmethod
    def _timestamp(value: Any) -> pd.Timestamp:
        timestamp = pd.Timestamp(value)
        if timestamp.tzinfo is not None:
            return timestamp.tz_convert("UTC").tz_localize(None)
        return timestamp

    @staticmethod
    def _panel(frames: Mapping[str, pd.DataFrame], field: str) -> pd.DataFrame:
        matching: list[tuple[str, pd.DataFrame]] = [
            (str(symbol), frame)
            for symbol, frame in frames.items()
            if field in frame.columns
        ]
        if not matching:
            return pd.DataFrame()
        first_index = matching[0][1].index
        if first_index.is_monotonic_increasing and all(
            frame.index is first_index or frame.index.equals(first_index)
            for _, frame in matching[1:]
        ):
            matching.sort(key=lambda item: item[0])
            n_rows = len(first_index)
            n_cols = len(matching)
            data = np.empty((n_rows, n_cols), dtype=np.float64)
            symbols: list[str] = []
            for col_idx, (symbol, frame) in enumerate(matching):
                col = frame[field]
                if isinstance(col.dtype, np.dtype) and np.issubdtype(col.dtype, np.floating):
                    data[:, col_idx] = col.to_numpy(copy=False)
                else:
                    data[:, col_idx] = pd.to_numeric(col, errors="coerce").to_numpy(
                        dtype=np.float64, na_value=np.nan
                    )
                symbols.append(symbol)
            return pd.DataFrame(data, index=first_index, columns=pd.Index(symbols))
        columns = {
            symbol: pd.to_numeric(frame[field], errors="coerce")
            for symbol, frame in matching
        }
        return pd.DataFrame(columns).sort_index().sort_index(axis=1)

    def _factor_panel(
        self,
        frames: Mapping[str, pd.DataFrame],
        factor_id: str,
        close: pd.DataFrame,
        params: Mapping[str, Any] | None = None,
        timestamps: Sequence[pd.Timestamp] | None = None,
        custom_factor: Mapping[str, Any] | None = None,
    ) -> pd.DataFrame:
        if custom_factor is not None:
            result = pd.DataFrame(index=close.index, columns=close.columns, dtype=float)
            requested = close.index if timestamps is None else pd.Index(timestamps)
            requested = requested.intersection(close.index, sort=False)
            for timestamp in requested:
                for symbol, frame in frames.items():
                    if symbol not in result.columns or frame.empty or frame.index[0] > timestamp:
                        continue
                    try:
                        result.at[timestamp, symbol] = compute_custom_factor(
                            custom_factor,
                            frame.loc[frame.index <= timestamp],
                            params,
                        )
                    except CustomFactorError as exc:
                        if exc.code not in {
                            "factor.noData",
                            "factor.missingFields",
                            "factor.customComputeFailed",
                        }:
                            raise
            return result
        if factor_id.startswith("qlib:"):
            return self._catalog_factor_panel(
                frames,
                factor_id,
                close,
                params,
                timestamps,
            )
        if factor_id.startswith("talib:"):
            normalized = dict(params or {})
            output = str(normalized.pop("output", "") or "")
            columns = {}
            for symbol, frame in frames.items():
                result = compute_talib_indicator(factor_id, frame, normalized)
                if isinstance(result, pd.DataFrame):
                    selected = output or str(result.columns[0])
                    if selected not in result.columns:
                        raise ValueError("factor.outputNotFound")
                    columns[symbol] = result[selected]
                else:
                    columns[symbol] = result
            return pd.DataFrame(columns).reindex(index=close.index, columns=close.columns)
        if factor_id.startswith(("momentum_", "volatility_")) or factor_id in {"reversal", "reversal_5"}:
            lookback = 5 if factor_id in {"reversal", "reversal_5"} else self._suffix_number(factor_id, 20)
            if (
                not close.empty
                and len(frames) == len(close.columns)
                and all(
                    "close" in frame.columns
                    and (frame.index is close.index or frame.index.equals(close.index))
                    for frame in frames.values()
                )
            ):
                if factor_id.startswith("volatility_"):
                    return close.pct_change(fill_method=None).rolling(lookback).std()
                values = close.pct_change(lookback, fill_method=None)
                return -values if factor_id in {"reversal", "reversal_5"} else values
            columns = {}
            for symbol, frame in frames.items():
                prices = pd.to_numeric(frame["close"], errors="coerce")
                if factor_id.startswith("volatility_"):
                    values = prices.pct_change(fill_method=None).rolling(lookback).std()
                else:
                    values = prices.pct_change(lookback, fill_method=None)
                    if factor_id in {"reversal", "reversal_5"}:
                        values = -values
                columns[symbol] = values
            return pd.DataFrame(columns).reindex(index=close.index, columns=close.columns)
        try:
            get_factor(factor_id)
        except FactorError as exc:
            if exc.code != "factor.notFound":
                raise
        else:
            return self._registered_factor_panel(
                frames,
                factor_id,
                close,
                params,
                timestamps,
            )
        field = self._FUNDAMENTAL_FIELDS.get(factor_id, factor_id)
        panel = self._panel(frames, field)
        if field == "pe_ratio":
            panel = 1.0 / panel.where(panel > 0)
        if field == "market_cap":
            arr = panel.to_numpy(dtype=np.float64, copy=True)
            pos = arr > 0.0
            arr[pos] = np.log(arr[pos])
            arr[~pos] = np.nan
            panel = pd.DataFrame(arr, index=panel.index, columns=panel.columns)
        return panel.reindex(index=close.index, columns=close.columns)

    @staticmethod
    def _catalog_factor_panel(
        frames: Mapping[str, pd.DataFrame],
        factor_id: str,
        close: pd.DataFrame,
        params: Mapping[str, Any] | None,
        timestamps: Sequence[pd.Timestamp] | None,
    ) -> pd.DataFrame:
        result = pd.DataFrame(index=close.index, columns=close.columns, dtype=float)
        requested = close.index if timestamps is None else pd.Index(timestamps)
        requested = requested.intersection(close.index, sort=False)
        for timestamp in requested:
            for symbol, frame in frames.items():
                if symbol not in result.columns or frame.empty or frame.index[0] > timestamp:
                    continue
                try:
                    value = compute_catalog_factor(
                        factor_id,
                        frame.loc[frame.index <= timestamp],
                        params,
                    )
                except FactorError as exc:
                    if exc.code not in {"factor.noData", "factor.insufficientHistory"}:
                        raise
                    continue
                result.at[timestamp, symbol] = value
        return result

    @staticmethod
    def _registered_causal_series(
        factor_id: str,
        frame: pd.DataFrame,
        params: Mapping[str, Any],
        requested_positions: np.ndarray,
    ) -> np.ndarray | None:
        """Compute exact causal values at requested_positions in one O(T) pass when supported."""
        def _period(key: str = "period", minimum: int = 2) -> int:
            try:
                value = int(params.get(key) or minimum)
            except (TypeError, ValueError) as exc:
                raise FactorError("factor.invalidParameter") from exc
            if value < minimum or value > 5000:
                raise FactorError("factor.invalidParameter")
            return value

        def _clean_numeric(series: pd.Series) -> pd.Series:
            if isinstance(series.dtype, np.dtype) and series.dtype == np.float64:
                arr = series.to_numpy(copy=False)
                finite_mask = np.isfinite(arr)
                if bool(finite_mask.all()):
                    return series
                return series.iloc[np.flatnonzero(finite_mask)]
            return pd.to_numeric(series, errors="coerce").replace([np.inf, -np.inf], np.nan).dropna()

        n_req = int(requested_positions.size)
        if factor_id == "rsi":
            period = _period()
            clean = _clean_numeric(frame["close"])
            if len(clean) <= period:
                return np.full(n_req, np.nan, dtype=np.float64)
            arr = clean.to_numpy(dtype=np.float64, copy=False)
            deltas = np.diff(arr)
            gains = np.where(deltas > 0.0, deltas, 0.0)
            losses = np.where(deltas < 0.0, -deltas, 0.0)
            n = deltas.size
            g_in = np.empty(n - period + 1, dtype=np.float64)
            l_in = np.empty(n - period + 1, dtype=np.float64)
            g_in[0] = float(gains[:period].mean())
            l_in[0] = float(losses[:period].mean())
            if n > period:
                g_in[1:] = gains[period:]
                l_in[1:] = losses[period:]
            alpha = 1.0 / float(period)
            avg_g = pd.Series(g_in).ewm(alpha=alpha, adjust=False).mean().to_numpy(copy=False)
            avg_l = pd.Series(l_in).ewm(alpha=alpha, adjust=False).mean().to_numpy(copy=False)
            with np.errstate(divide="ignore", invalid="ignore"):
                rsi = np.where(avg_l <= 0.0, 100.0, 100.0 - 100.0 / (1.0 + avg_g / avg_l))
            series = pd.Series(rsi, index=clean.index[period:]).reindex(frame.index, method="ffill")
            return series.to_numpy(dtype=np.float64, copy=False)[requested_positions]

        if factor_id in {"skewness", "kurtosis", "realized_volatility"}:
            period = _period()
            clean = _clean_numeric(frame["close"])
            rets = clean.pct_change().dropna()
            if len(rets) < period:
                return np.full(n_req, np.nan, dtype=np.float64)
            if factor_id == "skewness":
                rolled = rets.rolling(period).skew()
            elif factor_id == "kurtosis":
                rolled = rets.rolling(period).kurt()
            else:
                rolled = rets.rolling(period).std(ddof=1) * math.sqrt(252.0)
            series = rolled.reindex(frame.index, method="ffill")
            return series.to_numpy(dtype=np.float64, copy=False)[requested_positions]

        if factor_id == "amihud_illiquidity":
            period = _period()
            raw_close_s = pd.to_numeric(frame["close"], errors="coerce")
            raw_vol_s = pd.to_numeric(frame["volume"], errors="coerce")
            close_raw = raw_close_s.to_numpy(dtype=np.float64, na_value=np.nan)
            vol_raw = raw_vol_s.to_numpy(dtype=np.float64, na_value=np.nan)
            valid_mask = np.isfinite(close_raw)
            valid_idx = np.flatnonzero(valid_mask)
            if valid_idx.size <= period:
                return np.full(n_req, np.nan, dtype=np.float64)
            close_vals = close_raw[valid_idx]
            vol_vals = vol_raw[valid_idx]
            with np.errstate(divide="ignore", invalid="ignore"):
                abs_returns = np.abs(close_vals[1:] / close_vals[:-1] - 1.0)
                traded_value = close_vals[1:] * vol_vals[1:]
                ratio = abs_returns / np.where(traded_value > 0.0, traded_value, np.nan)
            req_end = np.searchsorted(valid_idx[1:], requested_positions, side="right")
            if bool(np.isfinite(ratio).all()):
                rolled = pd.Series(ratio).rolling(period).mean().to_numpy(copy=False)
                out = np.full(n_req, np.nan, dtype=np.float64)
                ok = req_end >= period
                out[ok] = rolled[req_end[ok] - 1]
                return out
            out = np.full(n_req, np.nan, dtype=np.float64)
            for idx_req in range(n_req):
                end_pos = int(req_end[idx_req])
                if end_pos < period:
                    continue
                window = ratio[end_pos - period : end_pos]
                finite = window[np.isfinite(window)]
                if finite.size:
                    out[idx_req] = float(finite.mean())
            return out

        if factor_id == "sma":
            period = _period()
            clean = _clean_numeric(frame["close"])
            if len(clean) < period:
                return np.full(n_req, np.nan, dtype=np.float64)
            rolled = clean.rolling(period).mean().reindex(frame.index, method="ffill")
            return rolled.to_numpy(dtype=np.float64, copy=False)[requested_positions]

        if factor_id in {"momentum", "roc"}:
            period = _period()
            clean = _clean_numeric(frame["close"])
            if len(clean) <= period:
                return np.full(n_req, np.nan, dtype=np.float64)
            vals = clean.pct_change(period, fill_method=None).reindex(
                frame.index, method="ffill"
            )
            return vals.to_numpy(dtype=np.float64, copy=False)[requested_positions]

        return None

    @staticmethod
    def _registered_factor_panel(
        frames: Mapping[str, pd.DataFrame],
        factor_id: str,
        close: pd.DataFrame,
        params: Mapping[str, Any] | None,
        timestamps: Sequence[pd.Timestamp] | None,
    ) -> pd.DataFrame:
        requested = close.index if timestamps is None else pd.Index(timestamps)
        requested = requested.intersection(close.index, sort=False)
        columns = close.columns
        col_to_pos = {str(col): idx for idx, col in enumerate(columns)}
        definition = get_factor(factor_id)
        required_fields = set(definition.required_fields)
        merged_params = {**definition.default_params, **dict(params or {})}
        data = np.full((len(close.index), len(columns)), np.nan, dtype=np.float64)
        req_positions = close.index.get_indexer(requested)
        valid_req = req_positions >= 0
        req_positions = req_positions[valid_req]
        if req_positions.size == 0 or not close.index.is_unique or not requested.is_unique:
            result = pd.DataFrame(data, index=close.index, columns=columns, dtype=float)
            for timestamp in requested:
                point_in_time = {
                    symbol: frame.loc[frame.index <= timestamp]
                    for symbol, frame in frames.items()
                    if not frame.empty and frame.index[0] <= timestamp
                }
                scores = compute_panel_factor(factor_id, point_in_time, params)
                for symbol, value in scores.items():
                    if symbol in result.columns:
                        result.at[timestamp, symbol] = value
            return result

        for symbol, frame in frames.items():
            col_idx = col_to_pos.get(str(symbol))
            if col_idx is None or frame.empty:
                continue
            end_positions = frame.index.searchsorted(requested, side="right")
            non_empty_mask = end_positions > 0
            if not bool(non_empty_mask.any()):
                continue
            try:
                if required_fields and not required_fields.issubset(frame.columns):
                    raise FactorError("factor.missingFields")
                active_req_idx = np.flatnonzero(non_empty_mask)
                active_req_pos = req_positions[active_req_idx]
                causal_vals = FactorResearchEngine._registered_causal_series(
                    factor_id, frame, merged_params, end_positions[active_req_idx] - 1
                )
            except FactorError as exc:
                if exc.code in {"factor.noData", "factor.missingFields", "factor.insufficientHistory"}:
                    continue
                raise
            if causal_vals is not None:
                data[active_req_pos, col_idx] = causal_vals
                continue
            for req_i, end_pos in zip(active_req_idx, end_positions[active_req_idx]):
                sub_frame = frame if int(end_pos) == len(frame) else frame.iloc[: int(end_pos)]
                try:
                    value = compute_factor(factor_id, sub_frame, merged_params)
                except FactorError as exc:
                    if exc.code not in {"factor.noData", "factor.missingFields", "factor.insufficientHistory"}:
                        raise
                    continue
                if math.isfinite(value):
                    data[int(req_positions[req_i]), col_idx] = value
        return pd.DataFrame(data, index=close.index, columns=columns, dtype=float)

    @staticmethod
    def _suffix_number(value: str, default: int) -> int:
        try:
            return max(1, int(value.rsplit("_", 1)[-1]))
        except (TypeError, ValueError):
            return default

    @staticmethod
    def _industry_panel(frames: Mapping[str, pd.DataFrame], index: pd.Index) -> pd.DataFrame:
        columns = {}
        for symbol, frame in frames.items():
            if "industry" in frame.columns:
                columns[symbol] = frame["industry"].reindex(index).ffill()
        return pd.DataFrame(columns, index=index)

    @staticmethod
    def _industry_codes_on_dates(
        frames: Mapping[str, pd.DataFrame],
        index: pd.Index,
        columns: pd.Index,
        positions: np.ndarray,
    ) -> tuple[np.ndarray, int]:
        n_dates = int(positions.size)
        n_cols = len(columns)
        sector_to_id: dict[Any, int] = {"Unclassified": 0}
        codes = np.zeros((n_dates, n_cols), dtype=np.int32)
        next_id = 1
        for col_idx, symbol in enumerate(columns):
            frame = frames.get(symbol)
            if frame is None or "industry" not in frame.columns:
                continue
            series = frame["industry"]
            if series.index is not index:
                series = series.reindex(index)
            vals = series.to_numpy()
            if vals.size == 0:
                continue
            first = vals[0]
            first_na = bool(pd.isna(first))
            if first_na:
                all_same = bool(pd.isna(vals).all())
            else:
                all_same = bool(series.notna().all() and bool((series == first).all()))
            if all_same:
                key = "Unclassified" if first_na else first
                code = sector_to_id.get(key)
                if code is None:
                    code = next_id
                    sector_to_id[key] = code
                    next_id += 1
                if code != 0:
                    codes[:, col_idx] = code
                continue
            filled = series.ffill().to_numpy()[positions]
            col_codes = np.zeros(n_dates, dtype=np.int32)
            for row_idx, val in enumerate(filled):
                key = "Unclassified" if pd.isna(val) else val
                code = sector_to_id.get(key)
                if code is None:
                    code = next_id
                    sector_to_id[key] = code
                    next_id += 1
                col_codes[row_idx] = code
            codes[:, col_idx] = col_codes
        return codes, next_id

    @classmethod
    def _membership_panel(
        cls,
        members: Sequence[Mapping[str, Any]],
        index: pd.Index,
        columns: pd.Index,
    ) -> pd.DataFrame:
        if not members:
            return pd.DataFrame(True, index=index, columns=columns, dtype=bool)
        panel = pd.DataFrame(False, index=index, columns=columns, dtype=bool)
        by_key: dict[str, list[Mapping[str, Any]]] = {}
        for member in members:
            key = str(member.get("key") or "")
            if key:
                by_key.setdefault(key, []).append(member)
        for symbol in columns:
            entries = by_key.get(str(symbol), [])
            periods: list[tuple[Any, Any]] = []
            for entry in entries:
                raw_periods = entry.get("membership_periods")
                if isinstance(raw_periods, list):
                    periods.extend(
                        (item.get("valid_from"), item.get("valid_to"))
                        for item in raw_periods
                        if isinstance(item, Mapping)
                    )
                elif entry.get("valid_from") or entry.get("valid_to"):
                    periods.append((entry.get("valid_from"), entry.get("valid_to")))
            if not periods:
                if entries:
                    panel[symbol] = True
                continue
            active = pd.Series(False, index=index)
            for valid_from, valid_to in periods:
                lower = cls._timestamp(valid_from) if valid_from else index.min()
                upper = cls._timestamp(valid_to) if valid_to else None
                interval = index >= lower
                if upper is not None:
                    interval &= index < upper
                active |= interval
            panel[symbol] = active.astype(bool)
        return panel

    @staticmethod
    def _has_dated_membership(members: Sequence[Mapping[str, Any]]) -> bool:
        return any(
            member.get("valid_from")
            or member.get("valid_to")
            or member.get("membership_periods")
            for member in members
        )

    @staticmethod
    def _neutralize(values: pd.Series, sectors: pd.Series) -> pd.Series:
        counts = sectors.value_counts()
        group_means = values.groupby(sectors).transform("mean")
        global_centered = values - values.mean()
        neutralized = values - group_means
        singleton = sectors.map(counts).fillna(0) < 2
        return neutralized.where(~singleton, global_centered)

    @staticmethod
    def _weight_turnover(previous: Mapping[str, float], current: Mapping[str, float]) -> float:
        if not previous:
            return 1.0
        symbols = set(previous) | set(current)
        return 0.5 * sum(
            abs(float(current.get(item, 0.0)) - float(previous.get(item, 0.0)))
            for item in symbols
        )

    @staticmethod
    def _observed_periods_per_year(
        timestamps: Sequence[Any],
        *,
        fallback: float,
    ) -> float:
        parsed = sorted(pd.Timestamp(item) for item in timestamps)
        if len(parsed) < 2:
            return max(1.0, float(fallback))
        elapsed_years = (parsed[-1] - parsed[0]).total_seconds() / (365.25 * 86_400.0)
        if elapsed_years <= 0:
            return max(1.0, float(fallback))
        observed = (len(parsed) - 1) / elapsed_years
        return max(1.0, min(float(fallback), observed))

    @staticmethod
    def _long_short_curve(
        long_values: list[dict[str, Any]],
        short_values: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        short_map = {item["time"]: item for item in short_values}
        gross_nav = 1.0
        net_nav = 1.0
        points = []
        for long_item in long_values:
            short_item = short_map.get(long_item["time"])
            if not short_item:
                continue
            gross_return = float(long_item["grossReturn"]) - float(short_item["grossReturn"])
            total_cost = float(long_item["cost"]) + float(short_item["cost"])
            gross_nav *= 1.0 + gross_return
            net_nav *= 1.0 + gross_return - total_cost
            points.append({"time": long_item["time"], "gross": gross_nav, "net": net_nav})
        return points

    def _factor_correlation(
        self,
        frames: Mapping[str, pd.DataFrame],
        close: pd.DataFrame,
        membership: pd.DataFrame,
        research_dates: Sequence[pd.Timestamp],
        selected_factor: str,
        selected_params: Mapping[str, Any] | None = None,
        custom_factor: Mapping[str, Any] | None = None,
        *,
        selected_panel: pd.DataFrame | None = None,
        research_positions: np.ndarray | None = None,
    ) -> dict[str, Any]:
        names = list(dict.fromkeys((selected_factor, *self._CORRELATION_FACTORS)))
        factor_arrays: dict[str, np.ndarray] = {}
        ordered_names: list[str] = []
        for name in names:
            if name == selected_factor and selected_panel is not None:
                visible = selected_panel.reindex(index=research_dates, columns=close.columns)
            else:
                panel = self._factor_panel(
                    frames,
                    name,
                    close,
                    selected_params if name == selected_factor else None,
                    research_dates,
                    custom_factor=custom_factor if name == selected_factor else None,
                )
                visible = panel.reindex(index=research_dates, columns=close.columns)
            try:
                arr = visible.to_numpy(dtype=np.float64, na_value=np.nan, copy=True)
            except (TypeError, ValueError):
                arr = visible.apply(pd.to_numeric, errors="coerce").to_numpy(
                    dtype=np.float64, na_value=np.nan, copy=True
                )
            if int(np.count_nonzero(~np.isnan(arr))) >= 3:
                factor_arrays[name] = arr
                ordered_names.append(name)
        if not ordered_names:
            return {"factors": [], "matrix": [], "observations": []}

        k = len(ordered_names)
        n_dates = len(research_dates)
        if research_positions is not None:
            mem_arr = membership.iloc[research_positions].to_numpy(dtype=bool, copy=False)
        else:
            mem_arr = membership.reindex(index=research_dates, columns=close.columns).to_numpy(
                dtype=bool, copy=False
            )
        arrays = [factor_arrays[name] for name in ordered_names]
        corr_lists: list[list[list[float]]] = [[[] for _ in range(k)] for _ in range(k)]

        for d in range(n_dates):
            active_cols = np.flatnonzero(mem_arr[d])
            m = int(active_cols.size)
            if m < 3:
                continue
            mid = 0.5 * (m + 1.0)
            clean_cache: list[tuple[np.ndarray, float] | None | bool] = [None] * k
            rows_active = [arrays[idx][d, active_cols] for idx in range(k)]
            for i in range(k):
                row_i = rows_active[i]
                if bool((~np.isnan(row_i)).all()):
                    r = _average_ranks(row_i)
                    dx = r - mid
                    var = float(np.dot(dx, dx))
                    clean_cache[i] = (dx, var) if (var > 0.0 and math.isfinite(var)) else False
            for i in range(k):
                ci = clean_cache[i]
                row_i = rows_active[i]
                for j in range(i, k):
                    cj = clean_cache[j]
                    row_j = rows_active[j]
                    if ci is not None and cj is not None:
                        if ci is False or cj is False:
                            continue
                        dx_i, var_i = ci
                        dx_j, var_j = cj
                        corr = float(np.dot(dx_i, dx_j)) / math.sqrt(var_i * var_j)
                    else:
                        valid = (~np.isnan(row_i)) & (~np.isnan(row_j))
                        if int(np.count_nonzero(valid)) < 3:
                            continue
                        corr = _spearman_corr(row_i[valid], row_j[valid])
                    if math.isfinite(corr):
                        corr_lists[i][j].append(corr)

        values: list[list[float | None]] = [[None] * k for _ in range(k)]
        observations: list[list[int]] = [[0] * k for _ in range(k)]
        for i in range(k):
            for j in range(i, k):
                items = corr_lists[i][j]
                count = len(items)
                val = sum(items) / count if count else None
                values[i][j] = val
                observations[i][j] = count
                if i != j:
                    values[j][i] = val
                    observations[j][i] = count
        return {"factors": ordered_names, "matrix": values, "observations": observations}

    @staticmethod
    def _sample_diagnostics(
        *,
        requested_groups: int,
        effective_groups: int,
        cross_section_sizes: Sequence[int],
        ic_observations: int,
    ) -> dict[str, Any]:
        median_size = int(median(cross_section_sizes)) if cross_section_sizes else 0
        minimum_size = min(cross_section_sizes) if cross_section_sizes else 0
        members_per_group = median_size / effective_groups if effective_groups else 0.0
        warnings: list[str] = []
        if effective_groups < requested_groups:
            warnings.append("groupsReduced")
        if members_per_group < 5:
            warnings.append("smallCrossSection")
        if ic_observations < 30:
            warnings.append("fewObservations")
        if members_per_group >= 5 and ic_observations >= 30:
            quality = "robust"
        elif members_per_group >= 3 and ic_observations >= 12:
            quality = "limited"
        else:
            quality = "insufficient"
        return {
            "quality": quality,
            "warnings": warnings,
            "requestedGroups": requested_groups,
            "effectiveGroups": effective_groups,
            "medianCrossSectionSize": median_size,
            "minimumCrossSectionSize": minimum_size,
            "medianMembersPerGroup": members_per_group,
            "icObservations": ic_observations,
        }

"""Correctness and scaling tests for PreparedEvolutionEvaluator indexed slicing and frame search."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import math
from types import SimpleNamespace
import time

import numpy as np
import pandas as pd
import pytest

from app.services.strategy_evolution.evaluator import (
    PreparedEvolutionEvaluator,
    _naive_timestamp,
    _slice_result,
)
from app.services.strategy_v2.frequencies import periods_per_year


def _reference_slice_result(result: dict, start_date: datetime, end_date: datetime) -> dict:
    start = _naive_timestamp(start_date)
    end = _naive_timestamp(end_date)
    curve = sorted(
        (
            (_naive_timestamp(item.get("time") or item.get("date")), item)
            for item in (result.get("equityCurve") or [])
            if item.get("time") or item.get("date")
        ),
        key=lambda row: row[0],
    )
    before = [row for row in curve if row[0] < start]
    selected = [row for row in curve if start <= row[0] <= end]
    if not selected:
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

    baseline = float((before[-1][1] if before else selected[0][1]).get("value") or 0.0)
    values = [float(item.get("value") or 0.0) for _, item in selected]
    returns = pd.Series(([baseline] if baseline > 0 else []) + values, dtype="float64").pct_change().dropna()
    frequency = str((result.get("manifest") or {}).get("drivingFrequency") or "1d")
    markets = (result.get("manifest") or {}).get("markets") or []
    # A return from zero equity is undefined for the entire window's Sharpe ratio.
    volatility = float(returns.std(ddof=0)) if not returns.empty and np.isfinite(returns).all() else 0.0
    sharpe = (
        float(returns.mean() / volatility * math.sqrt(periods_per_year(frequency, markets)))
        if volatility > 1e-12
        else 0.0
    )
    peak = baseline if baseline > 0 else values[0]
    worst_drawdown = 0.0
    sliced_curve = []
    for timestamp, item in selected:
        value = float(item.get("value") or 0.0)
        peak = max(peak, value)
        drawdown = (value / peak - 1.0) * 100.0 if peak > 0 else 0.0
        worst_drawdown = min(worst_drawdown, drawdown)
        sliced_curve.append({**item, "time": str(item.get("time") or timestamp.isoformat()), "drawdown": drawdown})

    def _in_range(value, s, e) -> bool:
        if not value:
            return False
        try:
            ts = _naive_timestamp(value)
        except (TypeError, ValueError):
            return False
        return s <= ts <= e

    closed_trades = [
        item
        for item in (result.get("closedTrades") or result.get("trades") or [])
        if _in_range(item.get("exit_time") or item.get("time"), start, end)
    ]
    executions = [
        item
        for item in (result.get("executions") or result.get("rawTrades") or [])
        if _in_range(item.get("time") or item.get("eventTime"), start, end)
    ]
    wins = sum(1 for item in closed_trades if float(item.get("profit") or 0.0) > 0)
    return {
        "totalReturn": (values[-1] / baseline - 1.0) * 100.0 if baseline > 0 else 0.0,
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


def _assert_slice_equal(actual: dict, expected: dict) -> None:
    assert set(actual.keys()) == set(expected.keys())
    for key in ("totalReturn", "sharpeRatio", "maxDrawdown", "winRate"):
        assert actual[key] == pytest.approx(expected[key], rel=1e-12, abs=1e-12)
    for key in ("totalTrades", "totalExecutions", "sampleCount"):
        assert actual[key] == expected[key]
    assert actual["equityCurve"] == expected["equityCurve"]
    if "closedTrades" in expected:
        assert actual["closedTrades"] == expected["closedTrades"]
        assert actual["executions"] == expected["executions"]


def _make_stub_evaluator(
    result: dict | None = None,
    frames: dict | None = None,
) -> PreparedEvolutionEvaluator:
    evaluator = object.__new__(PreparedEvolutionEvaluator)
    evaluator._frames = frames if frames is not None else {}
    evaluator._frame_ns_index = {}
    evaluator._results = {}
    evaluator.stats = {"backtestRuns": 0, "cacheHits": 0}
    evaluator._cached_result = result
    return evaluator


def test_evaluate_plan_matches_reference_across_standard_folds():
    start_dt = datetime(2024, 1, 1)
    rng = np.random.default_rng(123)
    eq_vals = 10000.0 * np.cumprod(1.0 + rng.standard_normal(500) * 0.01)
    result = {
        "manifest": {"drivingFrequency": "1h", "markets": ["Crypto"]},
        "equityCurve": [
            {"time": (start_dt + timedelta(hours=i * 4)).isoformat() + "Z", "value": float(eq_vals[i])}
            for i in range(500)
        ],
        "closedTrades": [
            {
                "exit_time": (start_dt + timedelta(hours=i * 20)).isoformat() + "Z",
                "profit": float(rng.standard_normal() * 50.0),
            }
            for i in range(100)
        ],
        "executions": [
            {"time": (start_dt + timedelta(hours=i * 10)).isoformat() + "Z", "qty": 2.0}
            for i in range(200)
        ],
    }
    folds = tuple(
        SimpleNamespace(
            train_start=start_dt + timedelta(days=i * 10),
            train_end=start_dt + timedelta(days=i * 10 + 20),
            validation_start=start_dt + timedelta(days=i * 10 + 21),
            validation_end=start_dt + timedelta(days=i * 10 + 35),
        )
        for i in range(6)
    )

    evaluator = _make_stub_evaluator(result=result)
    cache_key = (
        (),
        folds[0].train_start.isoformat(),
        folds[-1].validation_end.isoformat(),
        0.001,
        0.0005,
    )
    evaluator._results[cache_key] = result

    actual_pairs = evaluator.evaluate_plan({}, folds, 0.001, 0.0005)
    assert len(actual_pairs) == len(folds)
    for fold, (actual_train, actual_val) in zip(folds, actual_pairs):
        _assert_slice_equal(actual_train, _reference_slice_result(result, fold.train_start, fold.train_end))
        _assert_slice_equal(actual_val, _reference_slice_result(result, fold.validation_start, fold.validation_end))
        # Standalone _slice_result must agree as well.
        _assert_slice_equal(_slice_result(result, fold.train_start, fold.train_end), actual_train)


def test_indexed_slicing_handles_unsorted_duplicate_tz_date_only_and_empty_folds():
    tz_plus8 = timezone(timedelta(hours=8))
    tz_ny = timezone(timedelta(hours=-5))
    result = {
        "manifest": {"drivingFrequency": "1d", "markets": ["USStock"]},
        "equityCurve": [
            {"time": "2024-01-03T16:00:00-05:00", "value": 105.0, "tag": "dup_b"},
            {"date": "2024-01-01", "value": 100.0, "tag": "date_only"},
            {"time": datetime(2024, 1, 4, 8, 0, tzinfo=tz_plus8), "value": 110.0, "tag": "dt_obj"},
            {"time": "2024-01-03T21:00:00Z", "value": 102.0, "tag": "dup_a"},
            {"time": "2024-01-05T00:00:00Z", "value": 0.0, "tag": "zero_val"},
            {"time": "2024-01-06T00:00:00Z", "value": 108.0, "tag": "after_zero"},
        ],
        "trades": [
            {"time": "2024-01-03T21:00:00Z", "profit": 12.5},
            {"exit_time": "2024-01-04T09:00:00+08:00", "profit": -3.0},
            {"exit_time": "invalid-timestamp", "profit": 50.0},
            {"exit_time": "", "profit": 99.0},
        ],
        "rawTrades": [
            {"eventTime": "2024-01-04T00:00:00Z", "id": 1},
            {"time": "2024-01-04T12:00:00+08:00", "id": 2},
            {"time": "bad-ts", "id": 3},
        ],
    }

    windows = [
        # Empty: strictly before all points
        (datetime(2023, 12, 1), datetime(2023, 12, 31)),
        # Empty: strictly after all points
        (datetime(2024, 2, 1), datetime(2024, 2, 10)),
        # Empty: gap between Jan 1 and Jan 3
        (datetime(2024, 1, 2), datetime(2024, 1, 2, 23, 59)),
        # Reversed bounds (start > end)
        (datetime(2024, 1, 5), datetime(2024, 1, 3)),
        # Duplicate timestamp window with tz-aware bounds
        (datetime(2024, 1, 4, 8, 0, tzinfo=tz_plus8), datetime(2024, 1, 4, 12, 0, tzinfo=tz_plus8)),
        # Window crossing zero equity value
        (datetime(2024, 1, 4, tzinfo=tz_ny), datetime(2024, 1, 7)),
    ]
    for start_dt, end_dt in windows:
        expected = _reference_slice_result(result, start_dt, end_dt)
        actual = _slice_result(result, start_dt, end_dt)
        _assert_slice_equal(actual, expected)

    # Confirm duplicate timestamps preserve original relative order (dup_b before dup_a).
    dup_slice = _slice_result(
        result,
        datetime(2024, 1, 3, 21, 0, tzinfo=timezone.utc),
        datetime(2024, 1, 3, 21, 0, tzinfo=timezone.utc),
    )
    assert [row["tag"] for row in dup_slice["equityCurve"]] == ["dup_b", "dup_a"]


def test_fetch_frame_and_walk_forward_context_match_across_resolutions_and_unsorted_frames():
    idx_us = pd.date_range("2024-01-01", periods=500, freq="1h").as_unit("us")
    idx_ns = pd.date_range("2024-01-01", periods=500, freq="1h").as_unit("ns")
    unsorted_idx = pd.DatetimeIndex([idx_ns[10], idx_ns[2], idx_ns[50], idx_ns[1]])

    df_us = pd.DataFrame({"close": np.arange(500, dtype=np.float64)}, index=idx_us)
    df_ns = pd.DataFrame({"close": np.arange(500, dtype=np.float64) * 2.0}, index=idx_ns)
    df_unsorted = pd.DataFrame({"close": [10.0, 2.0, 50.0, 1.0]}, index=unsorted_idx)

    evaluator = _make_stub_evaluator(
        frames={
            ("USStock", "AAPL", "1d", "", "", "", ""): df_us,
            ("USStock", "MSFT", "1d", "", "", "", ""): df_ns,
            ("USStock", "NVDA", "1d", "", "", "", ""): df_unsorted,
        }
    )
    evaluator.driving_frequency = "1d"
    evaluator.warmup_bars = 5
    evaluator.strategy_type = "portfolio"
    evaluator.universe_kind = "static"
    evaluator.universe_id = 1
    evaluator.universe_size = 3
    evaluator.symbols_checked = 3
    evaluator.symbols_used = 3
    evaluator.skipped_symbols = 0
    evaluator.symbol_coverage_estimated = False

    s = datetime(2024, 1, 5, 10, 0)
    e = datetime(2024, 1, 10, 10, 0)
    for symbol, frame in (("AAPL", df_us), ("MSFT", df_ns), ("NVDA", df_unsorted)):
        actual = evaluator._fetch_frame("USStock", symbol, "1d", s, e)
        expected = frame.loc[(frame.index >= s) & (frame.index <= e)].copy(deep=False)
        pd.testing.assert_frame_equal(actual, expected)

    # Reversed bounds should return an empty slice cleanly.
    assert evaluator._fetch_frame("USStock", "AAPL", "1d", e, s).empty

    # walk_forward_context should match union of all three frames in [s, e].
    ctx = evaluator.walk_forward_context(s, e)
    expected_union = pd.DatetimeIndex([])
    for frame in (df_us, df_ns, df_unsorted):
        ix = pd.DatetimeIndex(frame.index)
        expected_union = expected_union.union(ix[(ix >= s) & (ix <= e)], sort=False)
    expected_obs = tuple(item.to_pydatetime() for item in expected_union.sort_values().unique())
    assert ctx["observations"] == expected_obs

    # Replacing a cached frame in _frames must refresh the monotonic ns index rather than using stale bounds.
    shifted_idx = pd.date_range("2025-01-01", periods=100, freq="1h")
    evaluator._frames[("USStock", "AAPL", "1d", "", "", "", "")] = pd.DataFrame(
        {"close": np.arange(100, dtype=np.float64)},
        index=shifted_idx,
    )
    assert evaluator._fetch_frame("USStock", "AAPL", "1d", s, e).empty
    refreshed = evaluator._fetch_frame("USStock", "AAPL", "1d", datetime(2025, 1, 2), datetime(2025, 1, 3))
    assert len(refreshed) == 25


def test_evaluate_plan_and_fetch_frame_scale_efficiently():
    start_dt = datetime(2024, 1, 1)
    rng = np.random.default_rng(99)
    e_count, t_count, x_count, f_count = 30000, 3000, 6000, 20
    step_sec = max(1, int(365 * 86400 / e_count))
    eq_vals = 10000.0 * np.cumprod(1.0 + rng.standard_normal(e_count) * 0.001)
    result = {
        "manifest": {"drivingFrequency": "1d", "markets": ["USStock"]},
        "equityCurve": [
            {"time": datetime.fromtimestamp(int(start_dt.timestamp()) + i * step_sec, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%S"), "value": float(eq_vals[i])}
            for i in range(e_count)
        ],
        "closedTrades": [
            {"exit_time": datetime.fromtimestamp(int(start_dt.timestamp()) + int((i + 0.5) * e_count * step_sec / t_count), tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%S"), "profit": 1.0}
            for i in range(t_count)
        ],
        "executions": [
            {"time": datetime.fromtimestamp(int(start_dt.timestamp()) + int((i + 0.5) * e_count * step_sec / x_count), tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%S"), "qty": 1.0}
            for i in range(x_count)
        ],
    }
    step_days = 365 // (f_count + 1)
    folds = tuple(
        SimpleNamespace(
            train_start=start_dt + timedelta(days=i * step_days),
            train_end=start_dt + timedelta(days=i * step_days + step_days * 2),
            validation_start=start_dt + timedelta(days=i * step_days + step_days * 2 + 1),
            validation_end=start_dt + timedelta(days=i * step_days + step_days * 3),
        )
        for i in range(f_count)
    )
    evaluator = _make_stub_evaluator(result=result)
    evaluator._results[((), folds[0].train_start.isoformat(), folds[-1].validation_end.isoformat(), 0.0, 0.0)] = result

    t0 = time.perf_counter()
    pairs = evaluator.evaluate_plan({}, folds, 0.0, 0.0)
    elapsed = time.perf_counter() - t0
    assert len(pairs) == f_count
    assert elapsed < 2.0

    big_frame = pd.DataFrame(
        {"close": np.arange(100000, dtype=np.float64)},
        index=pd.date_range("2020-01-01", periods=100000, freq="1min"),
    )
    evaluator._frames[("USStock", "SPY", "1d", "", "", "", "")] = big_frame
    t1 = time.perf_counter()
    for _ in range(200):
        sliced = evaluator._fetch_frame("USStock", "SPY", "1d", datetime(2020, 2, 1), datetime(2020, 3, 1))
    fetch_elapsed = time.perf_counter() - t1
    assert len(sliced) == 29 * 1440 + 1
    assert fetch_elapsed < 0.5

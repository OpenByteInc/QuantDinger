"""Key discrimination, mutation isolation, and scaling tests for backtest_batch._memoize."""

from __future__ import annotations

import math
from datetime import date, datetime, timedelta, timezone
from unittest.mock import Mock
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
import pytest

from app.services.backtest_batch import BatchBacktestService, _memoize, run_backtest_batch
from app.services.strategy_v2.snapshot import MarketDataSnapshotStore


def test_memoize_distinguishes_hidden_dataframe_values_index_columns_dtypes_and_attrs():
    first = pd.DataFrame({"open": np.arange(1000, dtype=np.int64), "close": np.arange(1000, dtype=np.int64)})
    second = first.copy()
    second.iloc[500, 1] = -1
    assert repr(first) == repr(second)

    # Different index value
    diff_index = first.copy()
    diff_index.index = pd.Index([*range(999), 9999])

    # Reversed column order
    diff_col_order = first[["close", "open"]]

    # Different dtype (float64 vs int64 with equal numeric values)
    diff_dtype = first.astype(np.float64)

    # Different attrs
    diff_attrs = first.copy()
    diff_attrs.attrs["source"] = "alt"

    source = Mock(
        side_effect=lambda df: (
            int(df.iloc[500, 1]),
            int(df.index[-1]),
            tuple(df.columns),
            str(df["open"].dtype),
            df.attrs.get("source"),
        )
    )
    cached = _memoize(source)

    r1 = cached(first)
    r2 = cached(second)
    r3 = cached(diff_index)
    r4 = cached(diff_col_order)
    r5 = cached(diff_dtype)
    r6 = cached(diff_attrs)
    # Repeated call with identical copy must hit cache.
    r1_again = cached(first.copy())

    assert r1 == (500, 999, ("open", "close"), "int64", None)
    assert r2 == (-1, 999, ("open", "close"), "int64", None)
    assert r3 == (500, 9999, ("open", "close"), "int64", None)
    assert r4 == (500, 999, ("close", "open"), "int64", None)
    assert r5 == (500, 999, ("open", "close"), "float64", None)
    assert r6 == (500, 999, ("open", "close"), "int64", "alt")
    assert r1_again == r1
    assert source.call_count == 6


def test_memoize_distinguishes_scalar_types_signed_zero_and_kwargs_order():
    source = Mock(side_effect=lambda *args, **kwargs: ([(type(a).__name__, a) for a in args], sorted(kwargs.items())))
    cached = _memoize(source)

    assert cached(True) != cached(1)
    assert cached(1) != cached(1.0)
    assert cached(0) != cached(0.0)
    assert cached(0.0) != cached(1.0)
    assert cached(-0.0) != cached(-1.0)
    assert math.copysign(1, cached(0.0)[0][0][1]) == 1
    assert math.copysign(1, cached(-0.0)[0][0][1]) == -1
    assert cached(date(2024, 1, 1)) != cached(datetime(2024, 1, 1))
    assert cached("x") != cached(b"x")
    assert cached("x") != cached(x="x")

    nan_src = Mock(return_value="nan_result")
    cached_nan = _memoize(nan_src)
    assert cached_nan(float("nan")) == "nan_result"
    assert cached_nan(float("nan")) == "nan_result"
    assert nan_src.call_count == 1

    # Keyword order does not split cache entries.
    a = cached(7, alpha=1, beta="two")
    b = cached(7, beta="two", alpha=1)
    assert a == b
    assert source.call_count == 13


def test_memoize_preserves_full_mutation_isolation_across_frames_containers_and_objects():
    numeric_df = pd.DataFrame({"close": [1.0, 2.0, 3.0], "volume": [10.0, 20.0, 30.0]})
    numeric_df.attrs["meta"] = {"v": 1}

    object_df = pd.DataFrame({"payload": [[1, 2], [3, 4]]})
    frames = {"BTC": numeric_df, "OBJ": object_df}
    arr = np.array([10, 20, 30], dtype=np.int64)
    obj_arr = np.empty(2, dtype=object)
    obj_arr[0] = [1]
    obj_arr[1] = [2]

    source = Mock(return_value={"frames": frames, "list": [{"k": 1}], "arr": arr, "obj_arr": obj_arr})
    cached = _memoize(source)

    first = cached("panel", market="Crypto")
    first["frames"]["BTC"].iloc[0, 0] = 999.0
    first["frames"]["BTC"]["extra"] = 42.0
    first["frames"]["BTC"].attrs["meta"]["v"] = 999
    first["frames"]["OBJ"].iloc[0, 0] = "replaced"
    first["list"][0]["k"] = 999
    first["arr"][0] = 999
    first["obj_arr"][0].append(999)

    second = cached("panel", market="Crypto")
    assert second["frames"]["BTC"].iloc[0, 0] == 1.0
    assert "extra" not in second["frames"]["BTC"].columns
    assert second["frames"]["BTC"].attrs["meta"]["v"] == 1
    assert second["frames"]["OBJ"].iloc[0, 0] == [1, 2]
    assert second["list"][0]["k"] == 1
    assert second["arr"][0] == 10
    assert second["obj_arr"][0] == [1]
    assert source.call_count == 1


def test_memoize_isolates_source_mutation_and_df_dict_keys():
    source_df = pd.DataFrame({"close": [1.0, 2.0]})
    cached = _memoize(lambda _df: _df)

    returned = cached(source_df)
    source_df.iloc[0, 0] = 77.0
    assert returned.iloc[0, 0] == 1.0

    # Dict[str, DataFrame] argument discrimination (fundamental_enricher pattern).
    panel_a = {"AAPL": pd.DataFrame({"close": [10.0, 11.0]})}
    panel_b = {"AAPL": pd.DataFrame({"close": [10.0, 12.0]})}
    enricher_src = Mock(side_effect=lambda panel: panel["AAPL"]["close"].iloc[-1])
    enricher = _memoize(enricher_src)
    assert enricher(panel_a) == 11.0
    assert enricher(panel_b) == 12.0
    assert enricher({"AAPL": pd.DataFrame({"close": [10.0, 11.0]})}) == 11.0
    assert enricher_src.call_count == 2


def test_memoize_handles_tz_aware_datetimes_and_ndarray_arguments():
    source = Mock(side_effect=lambda *args, **kwargs: len(args) + len(kwargs))
    cached = _memoize(source)

    utc_dt = datetime(2024, 1, 1, 0, 0, tzinfo=timezone.utc)
    plus8_dt = datetime(2024, 1, 1, 8, 0, tzinfo=timezone(timedelta(hours=8)))
    naive_dt = datetime(2024, 1, 1, 0, 0)
    cached(utc_dt)
    cached(plus8_dt)
    cached(naive_dt)
    assert source.call_count == 3

    a1 = np.arange(100, dtype=np.float64)
    a2 = a1.copy()
    a2[50] = -1.0
    arr_src = Mock(side_effect=lambda arr: float(arr[50]))
    cached_arr = _memoize(arr_src)
    assert cached_arr(a1) == 50.0
    assert cached_arr(a2) == -1.0
    assert cached_arr(a1.copy()) == 50.0
    assert arr_src.call_count == 2


def test_cache_distinguishes_repeated_wall_times_at_dst_transition():
    first = datetime(2026, 11, 1, 1, 30, tzinfo=ZoneInfo("America/New_York"))
    second = first.replace(fold=1)
    read = _memoize(lambda when: when.timestamp())
    assert read(second) - read(first) == 3600


def test_cache_keeps_structured_array_layout_and_nested_values():
    a = np.array([(2,)], dtype=[("bid", "i8")])
    b = np.array([(2,)], dtype=[("ask", "i8")])
    names = _memoize(lambda data: data.dtype.names)
    assert names(a) == ("bid",)
    assert names(b) == ("ask",)
    nested = np.empty(1, dtype=[("levels", object)])
    nested["levels"][0] = [1, 2]
    read = _memoize(lambda data: data)
    read(nested)["levels"][0].append(3)
    assert read(nested)["levels"][0] == [1, 2]


def test_batch_service_memoize_runs_20_candidates_with_single_fetch(tmp_path):
    code = """
def initialize(context):
    context.set_universe(["USStock:AAPL"])
    context.subscribe(frequency="1d")

def handle_data(context, data):
    if not context.portfolio.positions:
        order_target_percent("AAPL", float(context.params.get("weight", 0.5)))
"""
    idx = pd.date_range("2026-01-01", periods=10, freq="1D")
    frame = pd.DataFrame(
        {
            "open": [100.0 + i for i in range(10)],
            "high": [101.0 + i for i in range(10)],
            "low": [99.0 + i for i in range(10)],
            "close": [100.0 + i for i in range(10)],
            "volume": [1000.0] * 10,
        },
        index=idx,
    )
    fetch = Mock(return_value=frame)
    repo = Mock()
    repo.persist_run.side_effect = list(range(2000, 2020))
    engine = BatchBacktestService(
        repository=repo,
        frame_fetcher=fetch,
        snapshot_store=MarketDataSnapshotStore(tmp_path),
    )
    candidates = [{"weight": round(0.05 * (i + 1), 2)} for i in range(20)]
    result = run_backtest_batch(
        {
            "code": code,
            "startDate": "2026-01-01",
            "endDate": "2026-01-10",
            "__user_id": 7,
            "candidates": candidates,
            "commission": 0,
            "slippage": 0,
        },
        service=engine,
    )
    assert fetch.call_count == 1
    assert result["summary"]["completed"] == 20
    assert result["ranking"][0]["candidate"] == 20
    assert result["ranking"][-1]["candidate"] == 1


def test_nested_mutable_dataframe_cells_do_not_leak_between_trials():
    frame = pd.DataFrame({"payload": [{"values": [1]}]})
    cached = _memoize(lambda: frame)
    cached().iloc[0, 0]["values"].append(2)
    assert cached().iloc[0, 0] == {"values": [1]}

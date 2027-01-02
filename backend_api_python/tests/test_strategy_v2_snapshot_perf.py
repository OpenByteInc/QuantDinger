"""Byte-exact compatibility, edge-case, and scaling tests for strategy_v2 snapshot canonicalization and load."""

from __future__ import annotations

from datetime import date, datetime, timezone
import gzip
import hashlib
import json

import numpy as np
import pandas as pd
import pytest

from app.services.strategy_v2.equity import MODEL_COLUMNS
from app.services.strategy_v2.snapshot import (
    MarketDataSnapshotStore,
    SNAPSHOT_COLUMNS,
    _decode_snapshot_payload,
    canonical_frame_bytes,
)


def _reference_canonical_frame_bytes(frame: pd.DataFrame) -> bytes:
    columns = [column for column in (*SNAPSHOT_COLUMNS, *MODEL_COLUMNS) if column in frame.columns]
    normalized = frame.loc[:, columns].copy().sort_index()
    normalized = normalized[~normalized.index.duplicated(keep="last")]
    rows = []
    for timestamp, values in normalized.iterrows():
        rows.append([
            int(pd.Timestamp(timestamp).value),
            *[float(values[column]) for column in columns],
        ])
    return json.dumps(
        {"columns": columns, "rows": rows},
        ensure_ascii=True,
        allow_nan=False,
        separators=(",", ":"),
    ).encode("utf-8")


def _make_ohlcv(n: int, *, unit: str = "us", tz: str | None = None) -> pd.DataFrame:
    rng = np.random.default_rng(100 + n)
    idx = pd.date_range("2024-01-01", periods=n, freq="1min").as_unit(unit)
    if tz is not None:
        idx = idx.tz_localize("UTC").tz_convert(tz)
    close = 100.0 + np.cumsum(rng.standard_normal(n) * 0.1)
    return pd.DataFrame(
        {
            "open": close - 0.05,
            "high": close + 0.15,
            "low": close - 0.20,
            "close": close,
            "volume": rng.integers(10, 100000, size=n).astype(np.float64),
            "extra_ignored": np.arange(n),
        },
        index=idx,
    )


@pytest.mark.parametrize("unit", ["s", "ms", "us", "ns"])
def test_canonical_frame_bytes_exact_match_across_datetime_resolutions(unit: str):
    frame = _make_ohlcv(250, unit=unit)
    assert canonical_frame_bytes(frame) == _reference_canonical_frame_bytes(frame)


@pytest.mark.parametrize("tz", ["UTC", "US/Eastern", "Asia/Shanghai"])
def test_canonical_frame_bytes_exact_match_for_tz_aware_indices(tz: str):
    frame = _make_ohlcv(120, unit="us", tz=tz)
    assert canonical_frame_bytes(frame) == _reference_canonical_frame_bytes(frame)


def test_canonical_frame_bytes_exact_match_for_unsorted_duplicates_and_model_columns():
    base = _make_ohlcv(50, unit="us")
    # Introduce unsorted rows and duplicate timestamps where the later row must win.
    shuffled = pd.concat([base.iloc[20:], base.iloc[:25]], axis=0)
    shuffled.iloc[5, shuffled.columns.get_loc("close")] = 99999.25
    shuffled.iloc[-1, shuffled.columns.get_loc("close")] = 12345.5
    shuffled["split_ratio"] = 1.0
    shuffled["cash_dividend"] = 0.0
    shuffled["suspended"] = 0

    expected = _reference_canonical_frame_bytes(shuffled)
    actual = canonical_frame_bytes(shuffled)
    assert actual == expected


def test_canonical_frame_bytes_exact_match_for_non_datetime_indices_and_nullable_dtypes():
    # String date index
    df_str = pd.DataFrame(
        {"open": [1, 2, 3], "high": [2, 3, 4], "low": [0, 1, 2], "close": [1.5, 2.5, 3.5], "volume": [10, 20, 30]},
        index=pd.Index(["2026-01-03", "2026-01-01", "2026-01-01"], name="dt"),
    )
    assert canonical_frame_bytes(df_str) == _reference_canonical_frame_bytes(df_str)

    # datetime.date object index
    df_date = pd.DataFrame(
        {"open": [10.0, 11.0], "high": [12.0, 13.0], "low": [9.0, 10.0], "close": [11.0, 12.0], "volume": [100, 200]},
        index=pd.Index([date(2026, 1, 2), date(2026, 1, 1)]),
    )
    assert canonical_frame_bytes(df_date) == _reference_canonical_frame_bytes(df_date)

    # Nullable Int64 / Float64 and float32 columns
    idx = pd.date_range("2026-01-01", periods=4, freq="1h")
    df_nullable = pd.DataFrame(
        {
            "open": pd.Series([10, 20, 30, 40], dtype="Int64", index=idx),
            "high": pd.Series([11.0, 21.0, 31.0, 41.0], dtype="Float64", index=idx),
            "low": np.array([9.0, 19.0, 29.0, 39.0], dtype=np.float32),
            "close": np.array([10.5, 20.5, 30.5, 40.5], dtype=np.float64),
            "volume": np.array([100, 200, 300, 400], dtype=np.int64),
        },
        index=idx,
    )
    assert canonical_frame_bytes(df_nullable) == _reference_canonical_frame_bytes(df_nullable)


def test_canonical_frame_bytes_handles_empty_single_row_negative_epoch_and_rejects_nan():
    empty = pd.DataFrame(columns=list(SNAPSHOT_COLUMNS), index=pd.DatetimeIndex([], dtype="datetime64[ns]"))
    assert canonical_frame_bytes(empty) == _reference_canonical_frame_bytes(empty)

    pre_epoch = pd.DatetimeIndex([pd.Timestamp("1969-12-31 23:59:00"), pd.Timestamp("1969-12-31 23:58:00")]).as_unit("us")
    df_pre = pd.DataFrame(
        {"open": [1.0, 2.0], "high": [1.5, 2.5], "low": [0.5, 1.5], "close": [1.2, 2.2], "volume": [10.0, 20.0]},
        index=pre_epoch,
    )
    assert canonical_frame_bytes(df_pre) == _reference_canonical_frame_bytes(df_pre)

    with_nan = _make_ohlcv(5)
    with_nan.iloc[2, with_nan.columns.get_loc("close")] = np.nan
    with pytest.raises(ValueError):
        canonical_frame_bytes(with_nan)

    with_inf = _make_ohlcv(5)
    with_inf.iloc[1, with_inf.columns.get_loc("open")] = np.inf
    with pytest.raises(ValueError):
        canonical_frame_bytes(with_inf)


def test_snapshot_store_round_trip_bit_exact_multi_chunk_and_legacy_gzip(tmp_path):
    store = MarketDataSnapshotStore(tmp_path)

    # 1. Multi-chunk round-trip (> _CANONICAL_CHUNK_ROWS and > _LOAD_CHUNK_BYTES).
    large = _make_ohlcv(20000, unit="us")
    saved = store.save(large)
    expected_id = hashlib.sha256(_reference_canonical_frame_bytes(large)).hexdigest()
    assert saved == {
        "snapshotId": expected_id,
        "snapshotFormat": "strategy-v2-ohlcv-json-gzip-v1",
    }
    restored = store.load(expected_id)
    expected_frame = pd.DataFrame(
        {col: large[col].to_numpy(dtype=np.float64) for col in SNAPSHOT_COLUMNS},
        index=pd.DatetimeIndex(large.index.as_unit("ns").asi8.view("datetime64[ns]")),
    )
    pd.testing.assert_frame_equal(restored, expected_frame)
    assert canonical_frame_bytes(restored) == canonical_frame_bytes(large)

    # 2. IEEE-754 edge values (including -0.0, subnormals, scientific extremes).
    edge_vals = np.array(
        [
            0.0,
            -0.0,
            1e-308,
            1e-300,
            1e-5,
            1e15,
            1e300,
            np.finfo(np.float64).tiny,
            np.finfo(np.float64).max,
            np.nextafter(0.0, 1.0),
            1.0 + 2**-52,
            np.pi,
        ],
        dtype=np.float64,
    )
    edge_idx = pd.DatetimeIndex([1700000000000000001 + i for i in range(len(edge_vals))], dtype="datetime64[ns]")
    edge_df = pd.DataFrame({col: edge_vals for col in SNAPSHOT_COLUMNS}, index=edge_idx)
    edge_saved = store.save(edge_df)
    edge_loaded = store.load(edge_saved["snapshotId"])
    expected_bits = np.tile(edge_vals.view(np.uint64)[:, None], (1, len(SNAPSHOT_COLUMNS)))
    assert np.array_equal(np.ascontiguousarray(edge_loaded.to_numpy()).view(np.uint64), expected_bits)
    assert np.array_equal(edge_loaded.index.asi8, edge_idx.asi8)

    # 3. Legacy compresslevel=6 .json.gz written externally must load identically.
    small = _make_ohlcv(30, unit="ns")
    payload = canonical_frame_bytes(small)
    legacy_id = hashlib.sha256(payload).hexdigest()
    with gzip.open(tmp_path / f"{legacy_id}.json.gz", "wb", compresslevel=6) as handle:
        handle.write(payload)
    legacy_loaded = store.load(legacy_id)
    pd.testing.assert_frame_equal(
        legacy_loaded,
        pd.DataFrame(
            {col: small[col].to_numpy(dtype=np.float64) for col in SNAPSHOT_COLUMNS},
            index=pd.DatetimeIndex(small.index.asi8.view("datetime64[ns]")),
        ),
    )

    # 4. Hash mismatch and invalid ID validation remain intact.
    with pytest.raises(ValueError, match="strategyV2.snapshotIdInvalid"):
        store.load("not-a-sha256")
    tampered_id = "0" * 64
    with gzip.open(tmp_path / f"{tampered_id}.json.gz", "wb", compresslevel=1) as handle:
        handle.write(payload)
    with pytest.raises(ValueError, match="strategyV2.snapshotHashMismatch"):
        store.load(tampered_id)


def test_decode_snapshot_payload_fallback_on_non_canonical_key_order():
    payload = json.dumps(
        {
            "rows": [[1704067200000000000, 1.0, 2.0], [1704067201000000000, 3.0, 4.0]],
            "columns": ["open", "close"],
        },
        separators=(",", ":"),
    ).encode("utf-8")
    frame = _decode_snapshot_payload(payload)
    assert list(frame.columns) == ["open", "close"]
    assert frame.shape == (2, 2)
    assert frame["close"].tolist() == [2.0, 4.0]

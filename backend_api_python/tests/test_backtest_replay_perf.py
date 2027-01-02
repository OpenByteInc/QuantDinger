from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest

from app.services.backtest_replay import replay_page


SYMBOL = "Crypto:BTC/USDT@okx:swap"


def _make_run(start_str: str, end_str: str) -> dict:
    return {
        "timeframe": "1m",
        "start_date": start_str,
        "end_date": end_str,
        "result": {
            "dataProvenance": {
                "kind": "market",
                "requestedStart": start_str,
                "requestedEnd": end_str,
                "symbols": [{"instrument": SYMBOL, "snapshotId": "b" * 64}],
            }
        },
    }


def _reference_snapshot_candles(frame: pd.DataFrame, start: pd.Timestamp, end: pd.Timestamp, before: float, limit: int):
    copied = frame.copy()
    copied.index = pd.to_datetime(copied.index, utc=True)
    copied = copied.sort_index(kind="mergesort")
    copied = copied[~copied.index.duplicated(keep="last")]
    copied = copied.loc[
        (copied.index >= start)
        & (copied.index <= end)
        & (copied.index < pd.to_datetime(before, unit="s", utc=True))
    ]
    has_more = len(copied) > limit
    candles = [
        dict(
            time=int(timestamp.timestamp()),
            **{col: float(row[col]) for col in ("open", "high", "low", "close", "volume")},
        )
        for timestamp, row in copied.tail(limit).iterrows()
    ]
    return candles, has_more


@pytest.mark.parametrize(
    "tz,unit,unsorted,duplicates,string_index",
    [
        (None, "ns", False, False, False),
        (None, "us", False, False, False),
        (None, "ms", False, False, False),
        (None, "s", False, False, False),
        ("UTC", "ns", False, False, False),
        ("UTC", "us", False, False, False),
        ("Asia/Shanghai", "ns", False, False, False),
        ("Asia/Shanghai", "us", False, False, False),
        (None, "ns", True, False, False),
        (None, "ns", False, True, False),
        ("UTC", "ns", True, True, False),
        (None, "ns", False, False, True),
        ("UTC", "ns", True, True, True),
    ],
)
def test_replay_page_matches_reference_across_index_types_timezones_sorting_and_duplicates(
    tz, unit, unsorted, duplicates, string_index
):
    n = 120
    idx = pd.date_range("2025-01-01 00:00:00", periods=n, freq="min", tz=tz).as_unit(unit)
    base_idx = idx.tz_localize(None) if tz is not None else idx
    frame = pd.DataFrame(
        {
            "open": np.linspace(100.0, 150.0, n),
            "high": np.linspace(101.0, 151.0, n),
            "low": np.linspace(99.0, 149.0, n),
            "close": np.linspace(100.5, 150.5, n),
            "volume": np.linspace(10.0, 200.0, n),
        },
        index=idx,
    )
    if duplicates:
        dup_rows = frame.iloc[[5, 10, 50, 80]].copy()
        dup_rows["close"] += 9.5
        frame = pd.concat([frame, dup_rows])
    if unsorted:
        frame = frame.sample(frac=1.0, random_state=17)
    if string_index:
        frame = frame.copy()
        frame.index = [str(ts) for ts in frame.index]

    start_ts = idx[5]
    end_ts = idx[-6]
    start_utc = start_ts.tz_convert("UTC") if tz is not None else start_ts.tz_localize("UTC")
    end_utc = end_ts.tz_convert("UTC") if tz is not None else end_ts.tz_localize("UTC")
    run = _make_run(str(start_utc), str(end_utc))
    store = SimpleNamespace(load=lambda _: frame)

    # First page + follow-up pages via next_before token
    before_token = None
    seen_times: list[int] = []
    while True:
        page = replay_page(run, SYMBOL, before_time=before_token, limit=17, snapshot_store=store)
        times = [c["time"] for c in page["candles"]]
        assert times == sorted(times)
        assert len(times) == len(set(times))
        seen_times.extend(times)
        before_val = float(before_token) if before_token is not None else end_utc.timestamp() + 1.0
        ref_candles, ref_more = _reference_snapshot_candles(frame, start_utc, end_utc, before_val, 17)
        assert page["candles"] == ref_candles
        assert page["has_more"] == bool(ref_candles and ref_more)
        assert page["next_before"] == (ref_candles[0]["time"] if ref_candles else None)
        if not page["has_more"]:
            break
        before_token = page["next_before"]
    expected_times = [int(t.timestamp()) for t in pd.date_range(start_utc, end_utc, freq="min")]
    assert len(seen_times) == len(set(seen_times)) == len(expected_times)
    assert sorted(seen_times) == expected_times


def test_replay_page_handles_subsecond_before_cursor_empty_and_out_of_range():
    idx = pd.date_range("2025-01-01 00:00:00", periods=20, freq="s", unit="ns")
    frame = pd.DataFrame(
        {col: np.arange(20, dtype=np.float64) for col in ("open", "high", "low", "close", "volume")},
        index=idx,
    )
    run = _make_run("2025-01-01T00:00:05Z", "2025-01-01T00:00:15Z")
    store = SimpleNamespace(load=lambda _: frame)

    # Sub-second exclusive before_time excludes exact second 10 and keeps <= 09.999999999
    ts_10 = float(idx[10].timestamp())
    page = replay_page(run, SYMBOL, before_time=ts_10 + 0.5, limit=4, snapshot_store=store)
    assert [c["time"] for c in page["candles"]] == [int(idx[i].timestamp()) for i in range(7, 11)]
    assert page["has_more"] is True

    # Exact second before_time excludes that second; 5 remaining bars > limit=4 => has_more=True
    page_exact = replay_page(run, SYMBOL, before_time=ts_10, limit=4, snapshot_store=store)
    assert [c["time"] for c in page_exact["candles"]] == [int(idx[i].timestamp()) for i in range(6, 10)]
    assert page_exact["has_more"] is True

    # Before start yields empty page with has_more=False
    early = replay_page(run, SYMBOL, before_time=float(idx[4].timestamp()), limit=5, snapshot_store=store)
    assert early["candles"] == []
    assert early["has_more"] is False
    assert early["next_before"] is None

    # Empty frame yields empty page cleanly
    empty_store = SimpleNamespace(load=lambda _: frame.iloc[:0])
    empty = replay_page(run, SYMBOL, limit=5, snapshot_store=empty_store)
    assert empty["candles"] == []
    assert empty["has_more"] is False
    assert empty["next_before"] is None


def test_replay_page_supports_int_and_nullable_float_columns_without_mutating_input():
    idx = pd.date_range("2025-01-01 00:00:00", periods=12, freq="min", unit="ns")
    frame = pd.DataFrame(
        {
            "open": pd.array([100 + i for i in range(12)], dtype="Int64"),
            "high": np.array([101 + i for i in range(12)], dtype=np.int64),
            "low": np.array([99.5 + i for i in range(12)], dtype=np.float32),
            "close": [f"{100.25 + i:.2f}" for i in range(12)],
            "volume": [1000.0 + i for i in range(12)],
        },
        index=idx,
    )
    snap_before = frame.copy(deep=True)
    run = _make_run("2025-01-01T00:00:00Z", "2025-01-01T00:11:00Z")
    page = replay_page(run, SYMBOL, limit=5, snapshot_store=SimpleNamespace(load=lambda _: frame))

    assert len(page["candles"]) == 5
    assert page["candles"][0] == {
        "time": int(idx[7].timestamp()),
        "open": 107.0,
        "high": 108.0,
        "low": 106.5,
        "close": 107.25,
        "volume": 1007.0,
    }
    assert all(type(v) is float for k, v in page["candles"][0].items() if k != "time")
    assert all(type(c["time"]) is int for c in page["candles"])
    pd.testing.assert_frame_equal(frame, snap_before)

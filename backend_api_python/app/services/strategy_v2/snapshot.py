"""Content-addressed market-data snapshots for reproducible backtests."""

from __future__ import annotations

import gzip
import hashlib
import json
import os
import tempfile
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
from .equity import MODEL_COLUMNS


SNAPSHOT_COLUMNS = ("open", "high", "low", "close", "volume")
_CANONICAL_CHUNK_ROWS = 16384
_LOAD_CHUNK_BYTES = 512 * 1024
_COLS_KEY = b'"columns":'
_ROWS_KEY = b',"rows":['
_HEX_CHARS = frozenset("0123456789abcdef")


class MarketDataSnapshotStore:
    def __init__(self, root: Path | str | None = None) -> None:
        configured = root or os.getenv("BACKTEST_SNAPSHOT_DIR") or "data/backtest_snapshots"
        self.root = Path(configured)

    def save(self, frame: pd.DataFrame) -> dict[str, Any]:
        payload = canonical_frame_bytes(frame)
        snapshot_id = hashlib.sha256(payload).hexdigest()
        self.root.mkdir(parents=True, exist_ok=True)
        target = self.root / f"{snapshot_id}.json.gz"
        if not target.exists():
            with tempfile.NamedTemporaryFile(dir=self.root, prefix=f"{snapshot_id}.", suffix=".tmp", delete=False) as handle:
                temporary = Path(handle.name)
            try:
                with gzip.open(temporary, "wb", compresslevel=1) as handle:
                    handle.write(payload)
                os.replace(temporary, target)
            finally:
                temporary.unlink(missing_ok=True)
        return {
            "snapshotId": snapshot_id,
            "snapshotFormat": "strategy-v2-ohlcv-json-gzip-v1",
        }

    def load(self, snapshot_id: str) -> pd.DataFrame:
        normalized = str(snapshot_id or "").strip().lower()
        if len(normalized) != 64 or any(character not in _HEX_CHARS for character in normalized):
            raise ValueError("strategyV2.snapshotIdInvalid")
        path = self.root / f"{normalized}.json.gz"
        with gzip.open(path, "rb") as handle:
            payload = handle.read()
        if hashlib.sha256(payload).hexdigest() != normalized:
            raise ValueError("strategyV2.snapshotHashMismatch")
        return _decode_snapshot_payload(payload)


def canonical_frame_bytes(frame: pd.DataFrame) -> bytes:
    columns = [column for column in (*SNAPSHOT_COLUMNS, *MODEL_COLUMNS) if column in frame.columns]
    ns, col_arrays = _extract_canonical_arrays(frame, columns)
    n_rows = len(ns)
    header = (
        f'{{"columns":{json.dumps(columns, ensure_ascii=True, separators=(",", ":"))},"rows":['
    ).encode("utf-8")
    if n_rows == 0:
        return header + b"]}"

    dumps = json.dumps
    parts = [header]
    for start in range(0, n_rows, _CANONICAL_CHUNK_ROWS):
        end = min(start + _CANONICAL_CHUNK_ROWS, n_rows)
        col_lists = [ns[start:end].tolist()] + [arr[start:end].tolist() for arr in col_arrays]
        chunk_bytes = dumps(
            list(zip(*col_lists)),
            ensure_ascii=True,
            allow_nan=False,
            separators=(",", ":"),
        ).encode("utf-8")
        parts.append(chunk_bytes[1:-1])
        parts.append(b",")
    parts[-1] = b"]}"
    return b"".join(parts)


def _extract_canonical_arrays(
    frame: pd.DataFrame,
    columns: list[str],
) -> tuple[np.ndarray, list[np.ndarray]]:
    index = frame.index
    if isinstance(index, pd.DatetimeIndex):
        raw_ns = index.asi8 if index.unit == "ns" else index.as_unit("ns").asi8
        n_rows = len(raw_ns)
        if n_rows == 0:
            return raw_ns, [
                frame[column].to_numpy(dtype=np.float64, copy=False, na_value=np.nan)
                for column in columns
            ]
        positions: np.ndarray | None = None
        if not index.is_monotonic_increasing:
            if not index.is_unique:
                # Match pandas DataFrame.sort_index() tie ordering when both unsorted and duplicated.
                normalized = frame.loc[:, columns].sort_index()
                normalized = normalized[~normalized.index.duplicated(keep="last")]
                norm_idx = normalized.index
                ns = norm_idx.asi8 if norm_idx.unit == "ns" else norm_idx.as_unit("ns").asi8
                return ns, [
                    normalized[column].to_numpy(dtype=np.float64, copy=False, na_value=np.nan)
                    for column in columns
                ]
            order = np.argsort(raw_ns, kind="mergesort")
            raw_ns = raw_ns[order]
            positions = order
        if not index.is_unique:
            keep = np.empty(n_rows, dtype=bool)
            keep[:-1] = raw_ns[:-1] != raw_ns[1:]
            keep[-1] = True
            raw_ns = raw_ns[keep]
            positions = keep if positions is None else positions[keep]
        if positions is None:
            col_arrays = [
                frame[column].to_numpy(dtype=np.float64, copy=False, na_value=np.nan)
                for column in columns
            ]
        else:
            col_arrays = [
                frame[column].to_numpy(dtype=np.float64, copy=False, na_value=np.nan)[positions]
                for column in columns
            ]
        return raw_ns, col_arrays

    normalized = frame.loc[:, columns].copy().sort_index()
    normalized = normalized[~normalized.index.duplicated(keep="last")]
    norm_index = normalized.index
    if len(norm_index) == 0:
        return np.empty(0, dtype=np.int64), [
            normalized[column].to_numpy(dtype=np.float64, copy=False, na_value=np.nan)
            for column in columns
        ]
    if isinstance(norm_index, pd.DatetimeIndex):
        ns = norm_index.asi8 if norm_index.unit == "ns" else norm_index.as_unit("ns").asi8
    else:
        try:
            parsed = pd.to_datetime(norm_index, utc=True)
            ns = parsed.asi8 if parsed.unit == "ns" else parsed.as_unit("ns").asi8
        except (ValueError, TypeError):
            ns = np.fromiter(
                (int(pd.Timestamp(ts).value) for ts in norm_index),
                dtype=np.int64,
                count=len(norm_index),
            )
    col_arrays = [
        normalized[column].to_numpy(dtype=np.float64, copy=False, na_value=np.nan)
        for column in columns
    ]
    return ns, col_arrays


def _decode_snapshot_payload(payload: bytes) -> pd.DataFrame:
    if payload.startswith(b'{"columns":') and payload.endswith(b"]}"):
        try:
            return _parse_canonical_payload_fast(payload)
        except (ValueError, KeyError, IndexError, UnicodeDecodeError):
            pass
    document = json.loads(payload)
    columns = [str(item) for item in document["columns"]]
    rows = document["rows"]
    n_rows = len(rows)
    ts = np.fromiter((int(row[0]) for row in rows), dtype=np.int64, count=n_rows)
    if n_rows:
        arr = np.asarray([row[1:] for row in rows], dtype=np.float64)
    else:
        arr = np.empty((0, len(columns)), dtype=np.float64)
    return pd.DataFrame(
        arr,
        index=pd.DatetimeIndex(ts.view("datetime64[ns]")),
        columns=columns,
        copy=False,
    )


def _parse_canonical_payload_fast(payload: bytes) -> pd.DataFrame:
    prefix_end = payload.index(_ROWS_KEY)
    columns = [str(item) for item in json.loads(payload[1 + len(_COLS_KEY) : prefix_end])]
    n_cols = len(columns)
    body = memoryview(payload)[prefix_end + len(_ROWS_KEY) : -2]
    total_len = len(body)
    if total_len == 0:
        return pd.DataFrame(
            np.empty((0, n_cols), dtype=np.float64),
            index=pd.DatetimeIndex(np.empty(0, dtype="datetime64[ns]")),
            columns=columns,
            copy=False,
        )
    if n_cols == 0:
        raise ValueError("fallback_for_zero_columns")

    ts_chunks: list[np.ndarray] = []
    val_chunks: list[np.ndarray] = []
    pos = 0
    fromstring = np.fromstring
    while pos < total_len:
        if total_len - pos <= _LOAD_CHUNK_BYTES:
            end = total_len
        else:
            cut = bytes(body[pos + _LOAD_CHUNK_BYTES : pos + _LOAD_CHUNK_BYTES + 65536]).find(b"],[")
            end = total_len if cut == -1 else pos + _LOAD_CHUNK_BYTES + cut + 1
        rows_b = bytes(body[pos:end])[1:-1].split(b"],[")
        ts_list: list[int] = []
        float_parts: list[bytes] = []
        for row_bytes in rows_b:
            comma = row_bytes.find(b",")
            if comma <= 0:
                raise ValueError("malformed_row")
            ts_list.append(int(row_bytes[:comma]))
            float_parts.append(row_bytes[comma + 1 :])
        arr_chunk = fromstring(b",".join(float_parts).decode("ascii"), dtype=np.float64, sep=",").reshape(
            len(rows_b),
            n_cols,
        )
        ts_chunks.append(np.asarray(ts_list, dtype=np.int64))
        val_chunks.append(arr_chunk)
        pos = end + 1

    ts = np.concatenate(ts_chunks) if len(ts_chunks) > 1 else ts_chunks[0]
    arr = np.vstack(val_chunks) if len(val_chunks) > 1 else val_chunks[0]
    return pd.DataFrame(
        arr,
        index=pd.DatetimeIndex(ts.view("datetime64[ns]")),
        columns=columns,
        copy=False,
    )

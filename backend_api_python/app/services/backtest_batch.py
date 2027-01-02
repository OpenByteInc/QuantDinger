"""Bounded explicit parameter batches on one shared market-data snapshot."""
import copy
from datetime import date, datetime
import hashlib
import json
import math
import pickle

import numpy as np
import pandas as pd

from app.services.backtest_jobs import run_backtest_job
from app.services.backtest_comparison import compare_runs
from app.services.strategy_v2 import StrategyV2BacktestService
from app.services.strategy_v2.contract import strategy_source_code_hash


MAX_BATCH_CANDIDATES = 20


def validate_candidates(candidates, params):
    if not isinstance(candidates, list) or not 1 <= len(candidates) <= MAX_BATCH_CANDIDATES:
        raise ValueError(f"candidates must contain 1 to {MAX_BATCH_CANDIDATES} parameter objects")
    if not isinstance(params, dict):
        raise ValueError("params must be an object")
    seen, output = set(), []
    for index, candidate in enumerate([params, *candidates]):
        if not isinstance(candidate, dict) or len(candidate) > 100:
            raise ValueError("Each candidate must be a parameter object with at most 100 keys")
        for key, value in candidate.items():
            if not isinstance(key, str) or not key or len(key) > 128:
                raise ValueError("Invalid parameter name")
            try:
                valid = isinstance(value, (str, int, float, bool)) and (
                    not isinstance(value, (int, float)) or math.isfinite(value))
            except OverflowError:
                valid = False
            if not valid:
                raise ValueError("Parameter values must be finite numbers, booleans or strings")
        if index == 0:
            continue
        merged = {**params, **candidate}
        signature = json.dumps(merged, sort_keys=True, allow_nan=False)
        if signature in seen:
            raise ValueError("Duplicate parameter combinations are not allowed")
        seen.add(signature)
        output.append(merged)
    return output


_DF_TAG = object()
_NDARRAY_TAG = object()
_DF_DICT_TAG = object()
_PICKLE_TAG = object()
_KW_CALL_TAG = object()
_IMMUTABLE_ATOMS = frozenset({type(None), bool, int, float, str, bytes, complex, range})
_SCALAR_KEY_TYPES = frozenset({type(None), bool, int, float, str, bytes, date, datetime})


def _dataframe_fingerprint(df: pd.DataFrame) -> tuple[object, bytes]:
    digest = hashlib.sha256()
    digest.update(f"{type(df).__qualname__}:{df.shape}".encode("utf-8"))
    digest.update(b"|cols:")
    digest.update(pickle.dumps((df.columns, df.attrs), protocol=5))
    idx = df.index
    digest.update(f"|idx:{type(idx).__qualname__}:{idx.dtype!r}:{idx.names!r}".encode("utf-8"))
    idx_vals = getattr(idx, "_values", None)
    if type(idx_vals) is np.ndarray and idx_vals.dtype.kind in "biufcmM":
        digest.update(idx_vals.dtype.str.encode("ascii"))
        digest.update(memoryview(np.ascontiguousarray(idx_vals).view(np.uint8)))
    else:
        digest.update(pickle.dumps(idx, protocol=5))
    for blk in df._mgr.blocks:
        digest.update(blk.mgr_locs.as_array.tobytes())
        vals = blk.values
        if type(vals) is np.ndarray and vals.dtype.kind in "biufcmM":
            digest.update(blk.dtype.str.encode("ascii"))
            digest.update(blk.shape.__repr__().encode("ascii"))
            digest.update(memoryview(np.ascontiguousarray(vals).view(np.uint8)))
        elif isinstance(vals, pd.arrays.DatetimeArray):
            digest.update(str(vals.dtype).encode("utf-8"))
            digest.update(memoryview(np.ascontiguousarray(vals.asi8).view(np.uint8)))
        else:
            digest.update(pickle.dumps((str(blk.dtype), vals), protocol=5))
    return (_DF_TAG, digest.digest())


def _ndarray_fingerprint(arr: np.ndarray) -> tuple[object, str, tuple[int, ...], bytes]:
    return (
        _NDARRAY_TAG,
        arr.dtype.str,
        arr.shape,
        hashlib.sha256(memoryview(np.ascontiguousarray(arr).view(np.uint8))).digest(),
    )


def _freeze_scalar(value):
    t = type(value)
    if t is float:
        if math.isclose(value, 0.0, rel_tol=0.0, abs_tol=0.0):
            return (float, ("zero", math.copysign(1.0, value)))
        if math.isnan(value):
            return (float, "nan")
        return (float, value)
    if t is datetime:
        return (datetime, (value, value.tzinfo, value.fold))
    return (t, value)


def _freeze_arg(value):
    t = type(value)
    if t in _SCALAR_KEY_TYPES:
        return _freeze_scalar(value)
    if t is pd.DataFrame:
        return _dataframe_fingerprint(value)
    if t is np.ndarray and not value.dtype.hasobject and value.dtype.fields is None:
        return _ndarray_fingerprint(value)
    if t is dict and value and all(type(k) is str and type(v) is pd.DataFrame for k, v in value.items()):
        return (_DF_DICT_TAG, tuple((k, _dataframe_fingerprint(v)[1]) for k, v in sorted(value.items())))
    return (_PICKLE_TAG, hashlib.sha256(pickle.dumps(value, protocol=5)).digest())


def _make_cache_key(args, kwargs):
    # Fast path: direct structural key for immutable scalar/date calls (no pickle/sha256).
    atoms = _SCALAR_KEY_TYPES
    all_simple = True
    args_key = []
    for arg in args:
        t = type(arg)
        if t not in atoms:
            all_simple = False
            break
        if t is str or t is bytes or arg is None:
            args_key.append(arg)
        else:
            args_key.append(_freeze_scalar(arg))
    if all_simple:
        if not kwargs:
            return tuple(args_key)
        kw_key = []
        for name in sorted(kwargs):
            val = kwargs[name]
            t = type(val)
            if t not in atoms:
                all_simple = False
                break
            kw_key.append((name, val if (t is str or t is bytes or val is None) else _freeze_scalar(val)))
        if all_simple:
            return (_KW_CALL_TAG, tuple(args_key), tuple(kw_key))

    if kwargs:
        return (
            _KW_CALL_TAG,
            tuple(_freeze_arg(arg) for arg in args),
            tuple((name, _freeze_arg(kwargs[name])) for name in sorted(kwargs)),
        )
    return tuple(_freeze_arg(arg) for arg in args)


def _clone_dataframe(df: pd.DataFrame) -> pd.DataFrame:
    # pandas >= 3.0 enforces Copy-on-Write unconditionally and deep-copies attrs on
    # copy(deep=False), so non-object blocks stay mutation-isolated without eager copies.
    for blk in df._mgr.blocks:
        vals = blk.values
        if type(vals) is np.ndarray and vals.dtype == object:
            cloned = df.copy(deep=False)
            for pos, dtype in enumerate(df.dtypes):
                if dtype == object:
                    cloned.isetitem(pos, copy.deepcopy(df.iloc[:, pos].to_numpy()))
            return cloned
    return df.copy(deep=False)


def _clone_value(value):
    t = type(value)
    atoms = _IMMUTABLE_ATOMS
    if t in atoms:
        return value
    if t is pd.DataFrame:
        return _clone_dataframe(value)
    if t is pd.Series:
        vals = value._values
        if type(vals) is np.ndarray and vals.dtype == object:
            cloned = value.copy(deep=False)
            cloned.iloc[:] = copy.deepcopy(vals)
            return cloned
        return value.copy(deep=False)
    if t is np.ndarray:
        return copy.deepcopy(value) if value.dtype.hasobject else value.copy()
    if t is dict:
        out = {}
        for k, v in value.items():
            if type(k) not in atoms:
                k = _clone_value(k)
            if type(v) not in atoms:
                v = _clone_value(v)
            out[k] = v
        return out
    if t is list:
        for item in value:
            if type(item) not in atoms:
                return [_clone_value(x) for x in value]
        return value.copy()
    if t is tuple:
        for item in value:
            if type(item) not in atoms:
                return tuple(_clone_value(x) for x in value)
        return value
    return copy.deepcopy(value)


def _memoize(fn):
    cache = {}
    def call(*args, **kwargs):
        key = _make_cache_key(args, kwargs)
        if key not in cache:
            cache[key] = _clone_value(fn(*args, **kwargs))
        return _clone_value(cache[key])
    return call


class BatchBacktestService(StrategyV2BacktestService):
    """A batch-local cache; independent runs cannot mutate the retained input."""
    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        from app.services.fundamental_data import get_fundamental_data_service
        self.resolve_candidates = _memoize(self.resolve_candidates)
        self.fetch_frequency_frames = _memoize(self.fetch_frequency_frames)
        self.backtest_frame_fetcher = _memoize(self.backtest_frame_fetcher)
        # Freeze enrichment once; every candidate uses the same source and scope.
        self.fundamental_enricher = _memoize(self.fundamental_enricher or get_fundamental_data_service().enrich_panel)
        self.universe_service = copy.copy(self.universe_service)
        self.universe_service.resolve_members = _memoize(self.universe_service.resolve_members)
        self.instrument_rules_provider = copy.copy(self.instrument_rules_provider)
        self.instrument_rules_provider.historical_snapshot = _memoize(self.instrument_rules_provider.historical_snapshot)


def run_backtest_batch(payload, on_progress=None, *, service=None):
    candidates = validate_candidates(payload["candidates"], payload.get("params") or {})
    engine = service or BatchBacktestService()
    base = {key: value for key, value in payload.items() if key not in {"candidates", "sortBy", "__billing"}}
    rows = []
    for index, params in enumerate(candidates):
        def progress(event):
            if on_progress:
                on_progress({**event, "candidate": index + 1, "completed": index, "total": len(candidates),
                             "runIds": [row["id"] for row in rows]})
        progress({"phase": "candidate_start"})
        result = run_backtest_job({**base, "params": params}, progress, service=engine)
        if not result.get("runId"):
            raise RuntimeError("Candidate result was not persisted")
        manifest = result.get("manifest") or {}
        universe = manifest.get("universe") or {}
        instruments = universe.get("instruments") or []
        symbol = (f"universe:{universe['reference']}" if universe.get("reference") else
                  instruments[0].get("symbol") if len(instruments) == 1 else f"basket:{len(instruments)}")
        rows.append({"id": result["runId"], "params": params, "result": result,
                     "market": ",".join(manifest.get("markets") or []), "symbol": symbol,
                     "timeframe": (result.get("dataProvenance") or {}).get("frequency"),
                     "code_hash": strategy_source_code_hash(base["code"]),
                     "source_id": payload.get("__source_id"),
                     "strategy_name": payload.get("__strategy_name"),
                     **{key: result.get("executionAssumptions", {}).get(field) for key, field in (
                         ("start_date", "startDate"), ("end_date", "endDate"),
                         ("initial_capital", "initialCapital"), ("commission", "commission"),
                         ("slippage", "slippage"), ("leverage", "leverage"), ("engine_version", "engineVersion"))}})
        if on_progress:
            on_progress({"phase": "candidate_completed", "completed": len(rows), "total": len(candidates),
                         "candidate": index + 1, "runId": result["runId"],
                         "runIds": [row["id"] for row in rows]})
    comparison = compare_runs(rows, sort_by=payload.get("sortBy", "return"))
    by_id = {row["id"]: index + 1 for index, row in enumerate(rows)}
    for item in comparison["items"]:
        item["candidate"] = by_id[item["runId"]]
    return {"kind": "backtest_batch", "summary": {"completed": len(rows), "total": len(candidates),
            "baselineCandidate": 1, "baselineRunId": rows[0]["id"], "sortBy": comparison["sortBy"]},
            "ranking": comparison["items"], "deltaUnits": comparison["deltaUnits"]}

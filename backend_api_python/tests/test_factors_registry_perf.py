import math

import numpy as np
import pandas as pd
import pytest

from app.services.factors.registry import (
    FactorError,
    _BATCH_MIN_BARS,
    _ema_values,
    _wma_values,
    compute_factor,
    compute_panel_factor,
    get_factor,
)


def _make_ohlcv(n_bars: int, seed: int = 42, *, flat: bool = False, zero_vol: bool = False) -> pd.DataFrame:
    rng = np.random.default_rng(seed)
    idx = np.arange(n_bars, dtype=np.float64)
    if flat:
        close = np.full(n_bars, 100.0, dtype=np.float64)
    else:
        close = 100.0 + idx * 0.05 + np.sin(idx / 7.0) * 3.0 + rng.normal(0.0, 0.5, size=n_bars)
    open_p = close + rng.normal(0.0, 0.3, size=n_bars)
    high = np.maximum(open_p, close) + rng.uniform(0.1, 1.5, size=n_bars)
    low = np.minimum(open_p, close) - rng.uniform(0.1, 1.5, size=n_bars)
    volume = np.zeros(n_bars, dtype=np.float64) if zero_vol else rng.uniform(1e4, 1e6, size=n_bars)
    return pd.DataFrame({
        "open": open_p,
        "high": high,
        "low": low,
        "close": close,
        "volume": volume,
    })


def test_batch_panel_matches_scalar_for_all_batch_factors_and_outputs():
    panel = {f"S{i:03d}": _make_ohlcv(260, seed=100 + i) for i in range(16)}
    configs = [(fid, {}) for fid in sorted(_BATCH_MIN_BARS)] + [
        ("macd", {"output": "line"}),
        ("macd", {"output": "signal"}),
        ("bollinger_bands", {"output": "upper"}),
        ("bollinger_bands", {"output": "middle"}),
        ("bollinger_bands", {"output": "lower"}),
        ("bollinger_bands", {"output": "bandwidth"}),
        ("adx", {"output": "plus_di"}),
        ("adx", {"output": "minus_di"}),
        ("kdj", {"output": "k"}),
        ("kdj", {"output": "d"}),
        ("keltner_channels", {"output": "upper"}),
        ("keltner_channels", {"output": "lower"}),
        ("obv", {"output": "value"}),
        ("ad_line", {"output": "value"}),
        ("elder_ray", {"output": "bear"}),
    ]
    for factor_id, overrides in configs:
        params = {**get_factor(factor_id).default_params, **overrides}
        batched = compute_panel_factor(factor_id, panel, params)
        assert set(batched) == set(panel), (factor_id, overrides)
        for sym, frame in panel.items():
            expected = compute_factor(factor_id, frame, params)
            got = batched[sym]
            if math.isnan(expected):
                assert math.isnan(got), (factor_id, overrides, sym, got)
            else:
                tol = max(1e-11, 1e-11 * abs(expected))
                assert got == pytest.approx(expected, abs=tol, rel=0.0), (factor_id, overrides, sym, got, expected)


def test_batch_panel_handles_flat_prices_and_zero_volume_edge_cases():
    panel = {
        **{f"FLAT{i}": _make_ohlcv(120, seed=i, flat=True) for i in range(6)},
        **{f"ZVOL{i}": _make_ohlcv(120, seed=10 + i, zero_vol=True) for i in range(6)},
    }
    for factor_id in ("rsi", "kdj", "adx", "kama", "ema", "macd", "bollinger_bands", "obv", "ad_line", "amihud_illiquidity"):
        params = get_factor(factor_id).default_params
        batched = compute_panel_factor(factor_id, panel, params)
        for sym, frame in panel.items():
            expected = compute_factor(factor_id, frame, params)
            if math.isnan(expected):
                assert sym not in batched or math.isnan(batched[sym])
            else:
                assert sym in batched
                assert batched[sym] == pytest.approx(expected, abs=1e-10, rel=1e-10)


def test_panel_multi_chunk_and_mixed_fallback_symbols():
    clean_frames = {f"C{i:03d}": _make_ohlcv(200, seed=500 + i) for i in range(270)}
    # Add short, NaN-containing, inf-containing, and integer-typed fallback frames
    short = _make_ohlcv(10, seed=901)
    with_nan = _make_ohlcv(200, seed=902)
    with_nan.iloc[50, with_nan.columns.get_loc("close")] = np.nan
    with_inf = _make_ohlcv(200, seed=903)
    with_inf.iloc[80, with_inf.columns.get_loc("high")] = np.inf
    int_close = _make_ohlcv(200, seed=904)
    int_close["close"] = np.round(int_close["close"]).astype(np.int64)

    mixed = {**clean_frames, "SHORT": short, "NAN": with_nan, "INF": with_inf, "INT": int_close}
    for factor_id in ("rsi", "ema", "kama", "adx"):
        params = get_factor(factor_id).default_params
        batched = compute_panel_factor(factor_id, mixed, params)
        for sym in ("C000", "C255", "C256", "C269", "NAN", "INF", "INT"):
            expected = compute_factor(factor_id, mixed[sym], params)
            if math.isnan(expected):
                assert sym not in batched
            else:
                assert batched[sym] == pytest.approx(expected, abs=1e-10, rel=1e-10)
        assert "SHORT" not in batched


@pytest.mark.parametrize("factor_id,params", [
    ("rsi", {"period": True}),
    ("ema", {"period": 1}),
    ("macd", {"fast_period": 26, "slow_period": 12}),
    ("ppo", {"fast_period": 26, "slow_period": 12}),
    ("kama", {"fast_period": 30, "slow_period": 30}),
    ("chaikin_oscillator", {"fast_period": 10, "slow_period": 10}),
])
def test_panel_batch_preserves_invalid_parameter_errors(factor_id, params):
    panel = {f"S{i}": _make_ohlcv(60, seed=i) for i in range(12)}
    with pytest.raises(FactorError) as scalar_exc:
        compute_factor(factor_id, panel["S0"], params)
    assert scalar_exc.value.code == "factor.invalidParameter"
    with pytest.raises(FactorError) as batch_exc:
        compute_panel_factor(factor_id, panel, params)
    assert batch_exc.value.code == "factor.invalidParameter"


def test_trailing_nan_close_and_numeric_string_turnover_consistency():
    base = _make_ohlcv(60, seed=7)
    trailing_nan = base.copy()
    trailing_nan.iloc[-1, trailing_nan.columns.get_loc("close")] = np.nan
    trailing_inf = base.copy()
    trailing_inf.iloc[-1, trailing_inf.columns.get_loc("close")] = np.inf

    expected_same_close = base.copy()
    expected_same_close.iloc[-1, expected_same_close.columns.get_loc("close")] = float(base["close"].iloc[-2])

    for factor_id in ("atr_pct", "donchian_channels", "keltner_channels", "vwap", "elder_ray", "williams_r"):
        params = get_factor(factor_id).default_params
        val_nan = compute_factor(factor_id, trailing_nan, params)
        val_inf = compute_factor(factor_id, trailing_inf, params)
        assert math.isfinite(val_nan)
        assert math.isfinite(val_inf)
        assert val_nan == pytest.approx(val_inf, abs=1e-12)
        if factor_id == "donchian_channels":
            expected_last_valid = compute_factor(factor_id, expected_same_close, params)
            assert val_nan == pytest.approx(expected_last_valid, abs=1e-12)
        elif factor_id == "elder_ray":
            ema_clean = compute_factor("ema", trailing_nan.dropna(subset=["close"]).reset_index(drop=True), {"period": params["period"]})
            assert val_nan == pytest.approx(float(base["high"].iloc[-1]) - ema_clean, abs=1e-12)
        elif factor_id == "williams_r":
            win = params["period"]
            hi = float(base["high"].iloc[-win:].max())
            lo = float(base["low"].iloc[-win:].min())
            prev_c = float(base["close"].iloc[-2])
            assert val_nan == pytest.approx(-100.0 * (hi - prev_c) / (hi - lo), abs=1e-12)
        elif factor_id == "vwap":
            expected_19 = compute_factor(
                "vwap",
                trailing_nan.dropna(subset=["close"]).reset_index(drop=True),
                {"period": 19, "output": "distance"},
            )
            assert val_nan == pytest.approx(expected_19, abs=1e-12)

    str_frame = pd.DataFrame({
        "close": [str(v) for v in base["close"].tolist()],
        "volume": [str(v) for v in base["volume"].tolist()],
    })
    assert compute_factor("turnover_proxy", str_frame) == pytest.approx(
        compute_factor("turnover_proxy", base), abs=1e-9
    )


def test_vectorized_ema_and_wma_series_helpers_match_exact_recurrence():
    close = _make_ohlcv(80, seed=19)["close"]
    period = 14
    ema_s = _ema_values(close, period)
    assert ema_s.iloc[: period - 1].isna().all()
    assert ema_s.iloc[period - 1] == pytest.approx(float(close.iloc[:period].mean()), abs=1e-12)
    for i in range(period, len(close)):
        expected = (float(close.iloc[i]) - float(ema_s.iloc[i - 1])) * (2.0 / (period + 1.0)) + float(ema_s.iloc[i - 1])
        assert float(ema_s.iloc[i]) == pytest.approx(expected, abs=1e-12)

    wma_s = _wma_values(close, period)
    assert wma_s.iloc[: period - 1].isna().all()
    weights = np.arange(1.0, period + 1.0)
    for i in range(period - 1, len(close)):
        expected = float(np.dot(close.iloc[i - period + 1 : i + 1].to_numpy(), weights) / weights.sum())
        assert float(wma_s.iloc[i]) == pytest.approx(expected, abs=1e-12)


@pytest.mark.parametrize("factor,needed", [("dema", 9), ("tema", 13)])
def test_batch_ema_requires_all_smoothing_stages(factor, needed):
    panel = {str(i): _make_ohlcv(needed - 1, seed=i) for i in range(9)}
    assert not compute_panel_factor(factor, panel, {"period": 5})

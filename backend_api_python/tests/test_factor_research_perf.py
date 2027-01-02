import math

import numpy as np
import pandas as pd
import pytest

from app.services.factors import FactorError, compute_factor
from app.services.strategy_v2.factor_research import (
    FactorResearchEngine,
    _average_ranks,
    _neutralize_array,
    _pearson_corr,
    _qcut_rank_first_bins,
    _spearman_corr,
)


def test_average_ranks_and_correlations_match_pandas_with_ties_and_constants():
    rng = np.random.default_rng(2026)
    samples = [
        np.array([3.0, 1.0, 2.0, 1.0, 3.0, 3.0, 5.0, 2.0]),
        np.array([-0.0, 0.0, 1.0, 1.0, -1.0, 2.0]),
        np.array([7.0, 7.0, 7.0, 7.0]),
        np.array([42.0]),
        rng.normal(size=256),
        rng.integers(-5, 6, size=300).astype(float),
    ]
    for arr in samples:
        series = pd.Series(arr)
        expected_ranks = series.rank(method="average").to_numpy(dtype=np.float64)
        got_ranks = _average_ranks(arr)
        np.testing.assert_allclose(got_ranks, expected_ranks, atol=1e-12, rtol=0.0)

    for left, right in [
        (samples[0], np.array([10.0, 20.0, 20.0, 5.0, 10.0, 15.0, 1.0, 20.0])),
        (samples[4], samples[4] * 2.0 - 1.0),
        (samples[5], rng.normal(size=300)),
    ]:
        ref = pd.Series(left).rank(method="average").corr(
            pd.Series(right).rank(method="average"), method="pearson"
        )
        got = _spearman_corr(left, right)
        if pd.isna(ref):
            assert math.isnan(got)
        else:
            assert got == pytest.approx(float(ref), abs=1e-12)

    assert math.isnan(_pearson_corr(np.array([1.0]), np.array([1.0])))
    assert math.isnan(_spearman_corr(np.array([1.0, 1.0, 1.0]), np.array([1.0, 2.0, 3.0])))


@pytest.mark.parametrize("groups", [2, 3, 4, 5, 6, 7, 8, 10])
@pytest.mark.parametrize("size", [10, 15, 19, 22, 31, 36, 61, 100])
def test_qcut_rank_first_bins_matches_pandas_exactly_with_ties(groups, size):
    if size < groups:
        return
    rng = np.random.default_rng(size * 31 + groups)
    values = rng.integers(-3, 4, size=size).astype(np.float64)
    ref = pd.qcut(pd.Series(values).rank(method="first"), q=groups, labels=False).to_numpy() + 1
    order = np.argsort(values, kind="mergesort")
    bins_sorted = _qcut_rank_first_bins(size, groups)
    got = np.empty(size, dtype=np.intp)
    got[order] = bins_sorted
    np.testing.assert_array_equal(got, ref)


def test_neutralize_array_matches_pandas_including_singletons_and_unclassified():
    values = np.array([1.5, 2.5, 10.0, 4.0, 8.0, -2.0, 12.0], dtype=np.float64)
    sectors = pd.Series(
        ["Tech", "Tech", "Singleton", "Unclassified", None, "Unclassified", "Tech"]
    ).fillna("Unclassified")
    expected = FactorResearchEngine._neutralize(pd.Series(values), sectors).to_numpy(dtype=np.float64)

    # Codes: 0=Unclassified/missing, 1=Tech, 2=Singleton
    codes = np.array([1, 1, 2, 0, 0, 0, 1], dtype=np.int32)
    got = _neutralize_array(values, codes, 3)
    np.testing.assert_allclose(got, expected, atol=1e-12, rtol=0.0)


def test_factor_research_vectorized_matches_reference_with_dropouts_neutralization_and_correlation():
    rng = np.random.default_rng(77)
    n_dates, n_symbols = 55, 36
    dates = pd.bdate_range("2024-01-02", periods=n_dates)
    symbols = [f"USStock:S{i:03d}" for i in range(n_symbols)]
    industries = ["Tech", "Finance", "Health", "Unclassified", None]
    returns = rng.normal(0.0004, 0.018, size=(n_dates, n_symbols))
    close = 100.0 * np.exp(np.cumsum(returns, axis=0))
    open_p = close * (1.0 + rng.normal(0.0, 0.0025, size=(n_dates, n_symbols)))

    frames = {}
    members = []
    for j, sym in enumerate(symbols):
        c = close[:, j].copy()
        o = open_p[:, j].copy()
        # Force staggered dropouts and re-entries across rebalance dates
        if j % 7 == 0:
            c[24:29] = np.nan
        if j % 11 == 0:
            o[18:21] = np.nan
        if j == 3:
            c[23] = np.inf
        if j == 5:
            o[25] = -np.inf
        ind_val = industries[j % len(industries)]
        ind_col = [ind_val if (j != 4 or t < 30) else "Finance" for t in range(n_dates)]
        frames[sym] = pd.DataFrame({
            "open": o,
            "high": np.maximum(o, c) * 1.01,
            "low": np.minimum(o, c) * 0.99,
            "close": c,
            "volume": np.where(j == 9, 0.0, rng.uniform(1e5, 2e6, size=n_dates)),
            "pe_ratio": rng.uniform(5.0, 45.0, size=n_dates),
            "return_on_equity": rng.normal(0.14, 0.06, size=n_dates),
            "market_cap": rng.uniform(1e9, 5e11, size=n_dates),
            "industry": ind_col,
        }, index=dates)
        if j % 3 == 0:
            members.append({"key": sym, "valid_from": dates[14], "valid_to": dates[42]})
        else:
            members.append({"key": sym, "valid_from": dates[0], "valid_to": None})

    sig_panel = pd.DataFrame(
        rng.integers(-3, 4, size=(n_dates, n_symbols)).astype(np.float64),
        index=dates,
        columns=symbols,
    )
    sig_panel.iloc[22, 2] = np.nan
    sig_panel.iloc[24, 4] = np.inf
    sig_panel.iloc[26, 6] = -np.inf

    engine = FactorResearchEngine()
    for kwargs in (
        dict(factor_id="momentum_20", groups=6, holding_period=5, neutralize_industry=True, include_factor_correlation=True),
        dict(factor_id="signal", factor_panel=sig_panel, groups=6, holding_period=3, direction=-1, neutralize_industry=True, members=members, include_factor_correlation=False),
        dict(factor_id="size", groups=5, holding_period=4, neutralize_industry=True, include_factor_correlation=False),
    ):
        result = engine.run(frames=frames, start_date=dates[12], end_date=dates[-1], **kwargs)
        # Independently verify group turnovers directly from stored member lists
        prev_by_group: dict[int, dict[str, float]] = {}
        cost_rate = 0.001
        for obs in result["groupObservations"]:
            group = obs["group"]
            curr = {sym: 1.0 / len(obs["members"]) for sym in obs["members"]}
            prev = prev_by_group.get(group)
            expected_turnover = FactorResearchEngine._weight_turnover(prev or {}, curr)
            assert obs["turnover"] == pytest.approx(expected_turnover, abs=1e-12)
            mult = 1.0 if not prev else 2.0
            assert obs["cost"] == pytest.approx(expected_turnover * mult * cost_rate, abs=1e-12)
            assert obs["netReturn"] == pytest.approx(obs["grossReturn"] - obs["cost"], abs=1e-12)
            assert obs["members"] == sorted(obs["members"])
            prev_by_group[group] = curr

        # Verify factor correlation matrix symmetry and bounds
        corr_info = result["factorCorrelation"]
        if corr_info["factors"]:
            mat = np.array([[np.nan if v is None else v for v in row] for row in corr_info["matrix"]])
            np.testing.assert_allclose(mat, mat.T, atol=1e-12, equal_nan=True)
            assert corr_info["observations"] == [list(row) for row in zip(*corr_info["observations"])]


@pytest.mark.parametrize("kind", ["normal", "flat", "nan", "inf"])
@pytest.mark.parametrize("factor_id,period", [
    ("rsi", 14),
    ("skewness", 10),
    ("amihud_illiquidity", 10),
    ("sma", 10),
    ("momentum", 10),
])
def test_registered_causal_panel_matches_compute_factor_on_every_prefix(kind, factor_id, period):
    prices = [100.0 + (i % 13) * 0.7 - (i % 7) * 0.4 + i * 0.03 for i in range(70)]
    if kind == "flat":
        prices = [100.0] * 70
    vols = [1000.0 + (i % 7) * 40.0 for i in range(70)]
    dates = pd.bdate_range("2025-01-02", periods=70)
    frame = pd.DataFrame({"close": prices, "volume": vols}, index=dates)
    if kind == "nan":
        frame.iloc[[12, 28, 45], frame.columns.get_loc("close")] = np.nan
    if kind == "inf":
        frame.iloc[25, frame.columns.get_loc("close")] = np.inf

    engine = FactorResearchEngine()
    close_panel = engine._panel({"S0": frame}, "close")
    panel = engine._factor_panel({"S0": frame}, factor_id, close_panel, {"period": period}, dates)
    for pos in range(len(dates)):
        ts = dates[pos]
        try:
            expected = compute_factor(factor_id, frame.iloc[: pos + 1], {"period": period})
        except FactorError:
            expected = float("nan")
        got = float(panel.at[ts, "S0"])
        if math.isnan(expected):
            assert math.isnan(got), (kind, factor_id, pos, got)
        else:
            assert got == pytest.approx(expected, abs=1e-12), (kind, factor_id, pos, got, expected)


def test_factor_research_handles_datetime_units_and_unsorted_tz_frames():
    dates_s = pd.date_range("2025-01-01", periods=40, freq="B", unit="s")
    dates_us = pd.date_range("2025-01-01", periods=40, freq="B", unit="us")
    dates_utc = pd.date_range("2025-01-01", periods=40, freq="B", tz="UTC")
    frames = {}
    for offset, sym in enumerate(["A", "B", "C", "D", "E", "F"]):
        idx = [dates_s, dates_us, dates_utc][offset % 3]
        order = np.arange(len(idx))
        if offset % 2 == 1:
            order = order[::-1]
            idx = idx[::-1]
        close = 100.0 + offset * 2.0 + order * (0.2 + offset * 0.05)
        frames[f"USStock:{sym}"] = pd.DataFrame({"open": close, "close": close}, index=idx)

    result = FactorResearchEngine().run(
        frames=frames,
        factor_id="momentum_10",
        start_date="2025-01-20",
        end_date="2025-03-01",
        groups=3,
        holding_period=5,
        neutralize_industry=False,
    )
    assert result["icSeries"]
    assert result["rankIc"] == pytest.approx(1.0, abs=1e-12)


def test_symbol_local_prefix_positions_and_shared_timezone_index():
    engine = FactorResearchEngine()
    dates = pd.date_range("2025-02-01", periods=18, tz="Asia/Hong_Kong")
    frame = pd.DataFrame({"close": np.arange(1., 19.)}, index=dates)
    other = frame.copy(deep=False)
    frames = engine._prepare_frames({"a": frame, "b": other, "c": frame.iloc[::2]}, pd.Timestamp("2025-03-01"))
    assert frames["b"].index.equals(frames["a"].index)
    panel = engine._panel(frames, "close")
    values = engine._factor_panel(frames, "sma", panel, {"period": 3}, panel.index)
    for ts in panel.index[4:]:
        expected = compute_factor("sma", frames["c"].loc[:ts], {"period": 3})
        assert values.at[ts, "c"] == pytest.approx(expected)

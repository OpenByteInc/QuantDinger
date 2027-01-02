"""Tests for CSCV PBO and Monte Carlo block bootstrap correctness and scaling."""

from __future__ import annotations

import itertools
import math
import random
from statistics import mean
import time

import numpy as np
import pytest

from app.services.strategy_evolution.statistics import (
    monte_carlo_bootstrap,
    probability_of_backtest_overfitting,
)


def _reference_pbo(score_matrix: list[list[float]], *, max_combinations: int = 2000) -> dict[str, object]:
    matrix = [row for row in score_matrix if len(row) >= 4]
    if len(matrix) < 2:
        return {"available": False, "reason": "insufficientCandidates", "probability": 0.0, "samples": 0, "logits": []}
    periods = min(len(row) for row in matrix)
    if periods < 4:
        return {"available": False, "reason": "insufficientFolds", "probability": 0.0, "samples": 0, "logits": []}
    half = periods // 2
    combinations = list(itertools.combinations(range(periods), half))
    if len(combinations) > max_combinations:
        combinations = random.Random(1776).sample(combinations, max_combinations)
    logits: list[float] = []
    for train_indexes in combinations:
        train_set = set(train_indexes)
        test_indexes = [index for index in range(periods) if index not in train_set]
        train_scores = [mean(row[index] for index in train_indexes) for row in matrix]
        winner = max(range(len(matrix)), key=lambda index: train_scores[index])
        test_scores = [mean(row[index] for index in test_indexes) for row in matrix]
        ordered = sorted(test_scores)
        rank = ordered.index(test_scores[winner]) + 1
        percentile = min(1.0 - 1e-9, max(1e-9, rank / (len(matrix) + 1.0)))
        logits.append(math.log(percentile / (1.0 - percentile)))
    probability = sum(1 for value in logits if value <= 0.0) / len(logits) if logits else 0.0
    ordered_logits = sorted(logits)
    mid = len(ordered_logits) // 2
    med = (
        ordered_logits[mid]
        if len(ordered_logits) % 2 == 1
        else (ordered_logits[mid - 1] + ordered_logits[mid]) / 2.0
    )
    return {
        "available": bool(logits),
        "probability": round(probability, 6),
        "samples": len(logits),
        "medianLogit": round(med, 6) if logits else 0.0,
        "logits": [round(value, 5) for value in logits[:200]],
    }


def _reference_mc_for_starts(
    returns: list[float],
    starts: np.ndarray,
    block: int,
) -> tuple[np.ndarray, np.ndarray]:
    length = len(returns)
    terminal: list[float] = []
    drawdowns: list[float] = []
    for row in starts:
        path: list[float] = []
        for st in row:
            for offset in range(block):
                path.append(returns[(int(st) + offset) % length])
        equity = 1.0
        peak = 1.0
        worst = 0.0
        for value in path[:length]:
            equity *= 1.0 + value
            peak = max(peak, equity)
            worst = min(worst, (equity / peak - 1.0) * 100.0)
        terminal.append((equity - 1.0) * 100.0)
        drawdowns.append(worst)
    return np.asarray(terminal, dtype=np.float64), np.asarray(drawdowns, dtype=np.float64)


@pytest.mark.parametrize("periods,candidates", [(4, 5), (5, 8), (6, 3), (7, 12), (10, 15), (11, 20), (12, 20)])
def test_pbo_exact_enumeration_matches_reference_bit_for_bit(periods: int, candidates: int):
    rng = np.random.default_rng(1000 + periods * 31 + candidates)
    matrix = rng.standard_normal((candidates, periods)).tolist()

    expected = _reference_pbo(matrix, max_combinations=2000)
    actual = probability_of_backtest_overfitting(matrix, max_combinations=2000)

    assert actual == expected


def test_pbo_exact_preserves_tie_breaking_and_jagged_rows():
    matrix = [
        [10.0, 10.0, 10.0, 10.0, 10.0, 10.0, 999.0],
        [10.0, 10.0, 10.0, 10.0, 10.0, 10.0],
        [5.0, 5.0, 5.0, 5.0, 5.0, 5.0],
        [5.0, 5.0, 5.0, 5.0, 5.0, 5.0],
    ]
    expected = _reference_pbo(matrix, max_combinations=2000)
    actual = probability_of_backtest_overfitting(matrix, max_combinations=2000)

    assert actual == expected
    assert actual["samples"] == math.comb(6, 3)


@pytest.mark.parametrize("periods,candidates,max_comb", [
    (16, 20, 500),
    (24, 40, 1000),
    (30, 50, 2000),
    (50, 30, 1000),
    (80, 20, 500),
])
def test_pbo_large_periods_avoids_combinatorial_explosion_and_is_reproducible(
    periods: int,
    candidates: int,
    max_comb: int,
):
    rng = np.random.default_rng(2027 + periods)
    matrix = rng.standard_normal((candidates, periods)).tolist()

    t0 = time.perf_counter()
    first = probability_of_backtest_overfitting(matrix, max_combinations=max_comb)
    elapsed = time.perf_counter() - t0
    second = probability_of_backtest_overfitting(matrix, max_combinations=max_comb)

    assert elapsed < 2.0
    assert first == second
    assert first["available"] is True
    assert first["samples"] == max_comb
    assert 0.0 <= first["probability"] <= 1.0
    assert len(first["logits"]) == min(200, max_comb)


def test_pbo_sampling_distribution_matches_exact_on_moderate_periods():
    rng = np.random.default_rng(77)
    # 14 periods has C(14, 7) = 3,432 combinations; exact and high-budget sampled estimates agree closely.
    matrix = rng.standard_normal((24, 14)).tolist()
    exact = probability_of_backtest_overfitting(matrix, max_combinations=5000)
    sampled = probability_of_backtest_overfitting(matrix, max_combinations=2000)

    assert exact["samples"] == 3432
    assert sampled["samples"] == 2000
    assert abs(exact["probability"] - sampled["probability"]) < 0.08
    assert abs(exact["medianLogit"] - sampled["medianLogit"]) < 0.25


def test_pbo_edge_cases():
    assert probability_of_backtest_overfitting([])["reason"] == "insufficientCandidates"
    assert probability_of_backtest_overfitting([[1.0, 2.0, 3.0]])["reason"] == "insufficientCandidates"
    assert probability_of_backtest_overfitting([[1.0, 2.0, 3.0], [4.0, 5.0, 6.0]])["reason"] == "insufficientCandidates"
    zero_budget = probability_of_backtest_overfitting(
        [[1.0, 2.0, 3.0, 4.0], [2.0, 3.0, 4.0, 5.0]],
        max_combinations=0,
    )
    assert zero_budget["available"] is False
    assert zero_budget["samples"] == 0

    # Non-finite entries should not trigger inf - inf cancellation corruption.
    non_finite = [
        [1.0, 2.0, 3.0, 4.0, 5.0, 6.0],
        [2.0, 3.0, 4.0, 5.0, 6.0, float("inf")],
    ]
    res = probability_of_backtest_overfitting(non_finite)
    assert res["available"] is True
    assert res["samples"] == 20


@pytest.mark.parametrize("length,block_size", [
    (4, 1),
    (4, 5),
    (5, 2),
    (10, 2),
    (15, 4),
    (17, 5),
    (252, 10),
    (253, 10),
])
def test_monte_carlo_block_decomposition_matches_multiplicative_reference(
    length: int,
    block_size: int,
    monkeypatch,
):
    rng = np.random.default_rng(500 + length)
    returns = (rng.standard_normal(length) * 0.015).tolist()
    block = max(1, min(block_size, int(round(length ** (1.0 / 3.0))), length - 1))
    n_blocks = (length + block - 1) // block
    fixed_starts = np.random.default_rng(777).integers(0, length, size=(64, n_blocks), dtype=np.int64)

    from app.services.strategy_evolution import statistics as stats_mod

    class _FixedRng:
        def __init__(self, _seed: int) -> None:
            pass

        def integers(self, low: int, high: int, size: tuple[int, int]):
            assert low == 0 and high == length and size == (n_blocks, 64)
            return np.ascontiguousarray(fixed_starts.T)

    monkeypatch.setattr(np.random, "default_rng", lambda _seed: _FixedRng(_seed))
    result = monte_carlo_bootstrap(returns, paths=64, block_size=block_size, seed=42)
    ref_terminal, ref_dd = _reference_mc_for_starts(returns, fixed_starts, block)

    assert result["available"] is True
    assert abs(result["percentiles"]["50"] - round(float(np.percentile(ref_terminal, 50)), 4)) <= 1e-3
    assert abs(result["drawdownPercentiles"]["50"] - round(float(np.percentile(ref_dd, 50)), 4)) <= 1e-3
    assert abs(result["lossProbability"] - round(float(np.mean(ref_terminal < 0.0)), 6)) <= 1e-6


def test_monte_carlo_exact_matches_reference_percentiles_with_fixed_starts(monkeypatch):
    from app.services.strategy_evolution import statistics as stats_mod

    orig_default_rng = np.random.default_rng
    rng = orig_default_rng(31415)
    for length in (5, 16, 253):
        returns = (rng.standard_normal(length) * 0.012).tolist()
        block = max(1, min(8, int(round(length ** (1.0 / 3.0))), length - 1))
        n_blocks = (length + block - 1) // block
        fixed_starts = orig_default_rng(888 + length).integers(0, length, size=(32, n_blocks), dtype=np.int64)

        class _FixedRng:
            def __init__(self, _seed: int) -> None:
                pass

            def integers(self, low: int, high: int, size: tuple[int, int]):
                return np.ascontiguousarray(fixed_starts.T)

        monkeypatch.setattr(np.random, "default_rng", lambda _seed: _FixedRng(_seed))
        actual = monte_carlo_bootstrap(returns, paths=32, block_size=block, seed=42)
        ref_term, ref_dd = _reference_mc_for_starts(returns, fixed_starts, block)
        ordered_term = sorted(ref_term.tolist())
        ordered_dd = sorted(ref_dd.tolist())
        for key, prob in (("1", 0.01), ("50", 0.5), ("99", 0.99)):
            pos = (len(ordered_term) - 1) * prob
            lo, hi = math.floor(pos), math.ceil(pos)
            q_term = ordered_term[lo] if lo == hi else ordered_term[lo] * (hi - pos) + ordered_term[hi] * (pos - lo)
            q_dd = ordered_dd[lo] if lo == hi else ordered_dd[lo] * (hi - pos) + ordered_dd[hi] * (pos - lo)
            assert actual["percentiles"][key] == round(q_term, 4)
            assert actual["drawdownPercentiles"][key] == round(q_dd, 4)


def test_monte_carlo_extreme_positive_compounding_avoids_nan_drawdown():
    # 15,000 steps of +5% exceeds float64 equity (~1e318) in multiplicative space,
    # which previously caused equity / peak -> inf / inf = nan in drawdowns.
    returns = [0.05] * 7499 + [0.049] + [0.05] * 7500
    result = monte_carlo_bootstrap(returns, paths=200, block_size=20, seed=99)

    assert result["available"] is True
    assert sum(row["count"] for row in result["terminalReturns"]) == 200
    assert all(math.isfinite(val) for val in result["drawdownPercentiles"].values())
    assert result["drawdownPercentiles"]["99"] <= 0.0
    assert result["lossProbability"] == 0.0


def test_monte_carlo_wipeout_negative_and_invalid_inputs():
    mixed_wipeout = monte_carlo_bootstrap([0.05, -1.0, 0.02, -0.03, 0.01], paths=100, block_size=2, seed=7)
    assert mixed_wipeout["available"] is True
    assert all(math.isfinite(v) for v in mixed_wipeout["drawdownPercentiles"].values())
    assert mixed_wipeout["drawdownPercentiles"]["1"] <= -100.0
    assert 0.0 < mixed_wipeout["lossProbability"] < 1.0

    guaranteed_wipeout = monte_carlo_bootstrap([-0.5, -1.0, -0.5, -1.0, -1.0], paths=100, block_size=2, seed=7)
    assert guaranteed_wipeout["available"] is True
    assert guaranteed_wipeout["drawdownPercentiles"]["99"] <= -100.0
    assert guaranteed_wipeout["lossProbability"] == 1.0

    negative = monte_carlo_bootstrap([0.05, -1.2, 0.02, -0.03, 0.01], paths=100, block_size=2, seed=7)
    assert negative["available"] is True
    assert negative["drawdownPercentiles"]["1"] < -100.0

    assert monte_carlo_bootstrap([0.01], paths=100, block_size=2, seed=7)["reason"] == "insufficientObservations"
    assert monte_carlo_bootstrap([0.01, 0.01, 0.01, 0.01], paths=100, block_size=2, seed=7)["reason"] == "insufficientVariation"
    assert monte_carlo_bootstrap([0.01, -0.02, 0.03, -0.01], paths=0, block_size=2, seed=7)["reason"] == "insufficientPaths"

    # Deterministic seed reproducibility.
    rets = [0.01, -0.02, 0.005, 0.03, -0.015, 0.022, 0.008, -0.004]
    r1 = monte_carlo_bootstrap(rets, paths=300, block_size=3, seed=123)
    r2 = monte_carlo_bootstrap(rets, paths=300, block_size=3, seed=123)
    assert r1 == r2

"""Robustness statistics and chart-ready datasets."""

from __future__ import annotations

import math
import random
import sys
from statistics import NormalDist, mean, median, pstdev
from typing import Any, Iterable

import numpy as np
from numpy.lib.stride_tricks import sliding_window_view


def metric_snapshot(result: dict[str, Any]) -> dict[str, float]:
    closed_trades = _number(result.get("totalTrades"))
    executions = _number(result.get("totalExecutions"))
    metric_values = [result.get(name) for name in ("totalReturn", "sharpeRatio", "maxDrawdown", "winRate")]
    return {
        "return": _number(result.get("totalReturn")),
        "sharpe": _number(result.get("sharpeRatio")),
        "drawdown": _number(result.get("maxDrawdown")),
        "winRate": _number(result.get("winRate")),
        "trades": closed_trades,
        "activity": max(closed_trades, executions),
        "valid": 1.0 if all(_finite(value) for value in metric_values) else 0.0,
        "samples": _number(result.get("sampleCount")),
    }


def training_score(train: list[dict[str, float]], weights: dict[str, float]) -> tuple[float, dict[str, float]]:
    train_sharpe = mean(row["sharpe"] for row in train) if train else 0.0
    train_return = _compounded_return(row["return"] for row in train)
    drawdown = mean(abs(row["drawdown"]) for row in train) if train else 100.0
    variation = pstdev(row["return"] for row in train) if len(train) > 1 else 0.0
    stability = max(0.0, 1.0 - min(1.0, variation / (abs(train_return) + 12.0)))
    activity = sum(max(0.0, row.get("activity", row.get("trades", 0.0))) for row in train)
    components = {
        "return": _sigmoid_score(train_return / 12.0),
        "sharpe": _sigmoid_score(train_sharpe),
        "drawdown": max(0.0, 1.0 - min(drawdown / 50.0, 1.0)),
        "stability": stability,
    }
    active_weights = {key: max(0.0, float(weights.get(key, 0.0))) for key in components}
    total_weight = sum(active_weights.values()) or 1.0
    raw_score = 100.0 * sum(active_weights[key] * components[key] for key in components) / total_weight
    evidence = min(1.0, activity / max(8.0, len(train) * 2.0))
    score = raw_score * math.sqrt(evidence) if activity > 0 else 0.0
    return round(score, 4), {
        **{key: round(value * 100.0, 2) for key, value in components.items()},
        "trainSharpe": round(train_sharpe, 4),
        "trainReturn": round(train_return, 4),
        "trainDrawdown": round(drawdown, 4),
        "trainingActivity": round(activity, 2),
        "trainingActivityEvidence": round(evidence * 100.0, 2),
    }


def composite_score(train: list[dict[str, float]], validation: list[dict[str, float]], weights: dict[str, float]) -> tuple[float, dict[str, float]]:
    train_sharpe = mean(row["sharpe"] for row in train) if train else 0.0
    oos_sharpe = mean(row["sharpe"] for row in validation) if validation else 0.0
    train_return = _compounded_return(row["return"] for row in train)
    oos_return = _compounded_return(row["return"] for row in validation)
    drawdown = mean(abs(row["drawdown"]) for row in validation) if validation else 100.0
    variation = pstdev(row["return"] for row in validation) if len(validation) > 1 else 0.0
    stability = max(0.0, 1.0 - min(1.0, variation / (abs(oos_return) + 12.0)))
    decay = max(0.0, (train_sharpe - oos_sharpe) / max(abs(train_sharpe), 0.5))
    validation_activity = sum(max(0.0, row.get("activity", row.get("trades", 0.0))) for row in validation)
    active_folds = sum(1 for row in validation if row.get("activity", row.get("trades", 0.0)) > 0)
    active_fold_rate = active_folds / len(validation) if validation else 0.0
    components = {
        "return": _sigmoid_score(oos_return / 12.0),
        "sharpe": _sigmoid_score(oos_sharpe),
        "drawdown": max(0.0, 1.0 - min(drawdown / 50.0, 1.0)),
        "stability": stability,
        "decay": max(0.0, 1.0 - min(decay, 1.0)),
    }
    raw_score = 100.0 * sum(weights.get(key, 0.0) * value for key, value in components.items())
    evidence = min(1.0, validation_activity / max(8.0, len(validation) * 2.0))
    score = raw_score * math.sqrt(evidence) * active_fold_rate if validation_activity > 0 else 0.0
    return round(score, 4), {
        **{key: round(value * 100.0, 2) for key, value in components.items()},
        "trainSharpe": round(train_sharpe, 4),
        "trainReturn": round(train_return, 4),
        "oosSharpe": round(oos_sharpe, 4),
        "oosReturn": round(oos_return, 4),
        "maxDrawdown": round(drawdown, 4),
        "decayRate": round(decay * 100.0, 2),
        "validationActivity": round(validation_activity, 2),
        "activeValidationFolds": active_folds,
        "activityEvidence": round(evidence * 100.0, 2),
    }


def _compounded_return(values: Iterable[float]) -> float:
    growth = 1.0
    found = False
    for value in values:
        number = float(value)
        if not math.isfinite(number):
            continue
        growth *= max(0.0, 1.0 + number / 100.0)
        found = True
    return (growth - 1.0) * 100.0 if found else 0.0


def deflated_sharpe(returns: list[float], *, observed_sharpe: float, trials: int) -> dict[str, float | int | bool | str]:
    values = [float(value) for value in returns if math.isfinite(float(value))]
    sample_count = len(values)
    if sample_count < 3:
        return {"available": False, "reason": "insufficientObservations", "probability": 0.0, "benchmarkSharpe": 0.0, "observations": sample_count}
    avg = mean(values)
    sigma = pstdev(values)
    if sigma <= 1e-12:
        return {"available": False, "reason": "insufficientVariation", "probability": 0.0, "benchmarkSharpe": 0.0, "observations": sample_count}
    skew = mean(((value - avg) / sigma) ** 3 for value in values)
    kurtosis = mean(((value - avg) / sigma) ** 4 for value in values)
    effective_trials = max(1, int(trials))
    denominator = math.sqrt(max(1e-12, 1.0 - skew * observed_sharpe + ((kurtosis - 1.0) / 4.0) * observed_sharpe**2))
    if effective_trials == 1:
        benchmark = 0.0
    else:
        gamma = 0.5772156649
        normal = NormalDist()
        sharpe_standard_error = denominator / math.sqrt(sample_count - 1)
        benchmark = sharpe_standard_error * (
            (1.0 - gamma) * normal.inv_cdf(1.0 - 1.0 / effective_trials)
            + gamma * normal.inv_cdf(1.0 - 1.0 / (effective_trials * math.e))
        )
    statistic = (observed_sharpe - benchmark) * math.sqrt(sample_count - 1) / denominator
    return {
        "available": True,
        "probability": round(NormalDist().cdf(statistic), 6),
        "observedSharpe": round(observed_sharpe, 6),
        "benchmarkSharpe": round(benchmark, 6),
        "observations": sample_count,
        "skew": round(skew, 6),
        "kurtosis": round(kurtosis, 6),
    }


def probability_of_backtest_overfitting(score_matrix: list[list[float]], *, max_combinations: int = 2000) -> dict[str, Any]:
    matrix = [row for row in score_matrix if len(row) >= 4]
    if len(matrix) < 2:
        return {"available": False, "reason": "insufficientCandidates", "probability": 0.0, "samples": 0, "logits": []}
    periods = min(len(row) for row in matrix)
    if periods < 4:
        return {"available": False, "reason": "insufficientFolds", "probability": 0.0, "samples": 0, "logits": []}
    if max_combinations <= 0:
        return {"available": False, "reason": "insufficientCombinations", "probability": 0.0, "samples": 0, "logits": []}

    arr = np.asarray([row[:periods] for row in matrix], dtype=np.float64)
    n_candidates = arr.shape[0]
    half = periods // 2
    total_combinations = math.comb(periods, half)
    exact = total_combinations <= max_combinations
    comb_table = _build_comb_table(periods, half)
    if exact:
        ranks: Iterable[int] = range(total_combinations)
        n_samples = total_combinations
    else:
        ranks = _sample_combination_ranks(total_combinations, max_combinations, seed=1776)
        n_samples = len(ranks)

    # Keep per-chunk score working set around ~512 KiB to stay L2-resident across candidate counts.
    chunk_k = max(32, min(512, (64 * 1024) // max(1, n_candidates)))
    w_buf = np.zeros((min(chunk_k, n_samples), periods), dtype=np.float64)
    x_t = np.ascontiguousarray(arr.T)
    all_finite = bool(np.isfinite(arr).all())
    total_sum = arr.sum(axis=1) if all_finite else None

    # Precompute exact logit lookup table for ranks 1..n_candidates.
    logit_lut = np.array(
        [
            math.log(percentile / (1.0 - percentile))
            for rank_idx in range(1, n_candidates + 1)
            for percentile in (min(1.0 - 1e-9, max(1e-9, rank_idx / (n_candidates + 1.0))),)
        ],
        dtype=np.float64,
    )
    logits = np.empty(n_samples, dtype=np.float64)

    if not exact:
        t_by_k = [tuple(comb_table[x][k] for x in range(periods + 1)) for k in range(half + 1)]
        rank_list = list(ranks)
        for start in range(0, n_samples, chunk_k):
            end = min(start + chunk_k, n_samples)
            m = end - start
            w = w_buf[:m]
            _unrank_clex_chunk(periods, half, rank_list[start:end], t_by_k, w)
            if all_finite:
                train_sums = w @ x_t
                test_sums = total_sum - train_sums
            else:
                with np.errstate(invalid="ignore"):
                    train_sums = w @ x_t
                    test_sums = (1.0 - w) @ x_t
            winners = np.argmax(train_sums, axis=1)
            winner_test = test_sums[np.arange(m), winners]
            ranks_1 = 1 + np.sum(test_sums < winner_test[:, None], axis=1)
            logits[start:end] = logit_lut[ranks_1 - 1]
    else:
        rank_list = list(ranks)
        for start in range(0, n_samples, chunk_k):
            end = min(start + chunk_k, n_samples)
            m = end - start
            w = w_buf[:m]
            _unrank_lex_chunk(periods, half, rank_list[start:end], comb_table, w)
            if all_finite:
                train_sums = w @ x_t
                test_sums = total_sum - train_sums
            else:
                with np.errstate(invalid="ignore"):
                    train_sums = w @ x_t
                    test_sums = (1.0 - w) @ x_t
            winners = np.argmax(train_sums, axis=1)
            winner_test = test_sums[np.arange(m), winners]
            ranks_1 = 1 + np.sum(test_sums < winner_test[:, None], axis=1)
            logits[start:end] = logit_lut[ranks_1 - 1]

    probability = float(np.mean(logits <= 0.0)) if n_samples else 0.0
    return {
        "available": bool(n_samples),
        "probability": round(probability, 6),
        "samples": n_samples,
        "medianLogit": round(float(np.median(logits)), 6) if n_samples else 0.0,
        "logits": [round(float(value), 5) for value in logits[:200]],
    }


def monte_carlo_bootstrap(returns: list[float], *, paths: int, block_size: int, seed: int) -> dict[str, Any]:
    samples = [float(value) for value in returns if math.isfinite(float(value))]
    if len(samples) < 2:
        return {"available": False, "reason": "insufficientObservations", "paths": 0, "terminalReturns": [], "percentiles": {}, "drawdownPercentiles": {}, "lossProbability": 0.0}
    if paths <= 0:
        return {"available": False, "reason": "insufficientPaths", "paths": 0, "terminalReturns": [], "percentiles": {}, "drawdownPercentiles": {}, "lossProbability": 0.0}
    if pstdev(samples) <= 1e-12:
        return {"available": False, "reason": "insufficientVariation", "paths": 0, "terminalReturns": [], "percentiles": {}, "drawdownPercentiles": {}, "lossProbability": 0.0}

    arr = np.asarray(samples, dtype=np.float64)
    length = len(arr)
    adaptive_block = max(1, int(round(length ** (1.0 / 3.0))))
    block = max(1, min(block_size, adaptive_block, length - 1))
    terminal_arr, drawdowns_arr = _run_monte_carlo_paths(arr, paths=paths, block=block, seed=seed)

    terminal_list = terminal_arr.tolist()
    return {
        "available": True,
        "paths": paths,
        "observations": length,
        "requestedBlockSize": block_size,
        "effectiveBlockSize": block,
        "uniqueTerminalReturns": len({round(value, 10) for value in terminal_list}),
        "terminalReturns": _histogram_array(terminal_arr, bins=24),
        "percentiles": _percentiles_array(terminal_arr),
        "drawdownPercentiles": _percentiles_array(drawdowns_arr),
        "lossProbability": round(float(np.mean(terminal_arr < 0.0)), 6),
    }


def sample_sharpe(returns: list[float]) -> float:
    values = [float(value) for value in returns if math.isfinite(float(value))]
    if len(values) < 2:
        return 0.0
    sigma = pstdev(values)
    return mean(values) / sigma if sigma > 1e-12 else 0.0


def parameter_heatmap(trials: list[dict[str, Any]]) -> dict[str, Any]:
    completed = [row for row in trials if not row.get("pruned") and row.get("params")]
    numeric_names: list[str] = []
    if completed:
        for name in completed[0]["params"]:
            values = {row["params"].get(name) for row in completed}
            if len(values) > 1 and all(isinstance(value, (int, float)) and not isinstance(value, bool) for value in values):
                numeric_names.append(name)
    if len(numeric_names) < 2:
        return {"xParameter": "", "yParameter": "", "points": []}
    numeric_names.sort(key=lambda name: len({row["params"].get(name) for row in completed}), reverse=True)
    x_name, y_name = numeric_names[:2]
    points = [
        [row["params"][x_name], row["params"][y_name], round(float(row.get("searchScore", row.get("score")) or 0.0), 4)]
        for row in completed
    ]
    scores = [float(point[2]) for point in points]
    return {
        "xParameter": x_name,
        "yParameter": y_name,
        "scoreMetric": "trainingCompositeScore",
        "scoreMin": round(min(scores), 4) if scores else 0.0,
        "scoreMax": round(max(scores), 4) if scores else 0.0,
        "points": points,
    }


def equity_returns(curve: Iterable[dict[str, Any]]) -> list[float]:
    points = list(curve)
    daily_values: dict[str, float] = {}
    for index, point in enumerate(points):
        timestamp = str(point.get("time") or point.get("date") or "").strip()
        day = timestamp[:10] if len(timestamp) >= 10 else str(index)
        daily_values[day] = _number(point.get("value"))
    values = list(daily_values.values())
    if len(values) < 2:
        values = [_number(point.get("value")) for point in points]
    output: list[float] = []
    for previous, current in zip(values, values[1:]):
        if previous > 0:
            output.append(current / previous - 1.0)
    return output


def _build_comb_table(n: int, k: int) -> list[list[int]]:
    table = [[0] * (k + 1) for _ in range(n + 1)]
    for i in range(n + 1):
        table[i][0] = 1
        for j in range(1, min(i, k) + 1):
            table[i][j] = table[i - 1][j - 1] + table[i - 1][j]
    return table


def _sample_combination_ranks(total: int, count: int, *, seed: int) -> list[int]:
    rng = random.Random(seed)
    if count >= total:
        ranks = list(range(total))
        rng.shuffle(ranks)
        return ranks
    if total <= sys.maxsize:
        return rng.sample(range(total), count)
    seen: set[int] = set()
    ranks: list[int] = []
    while len(ranks) < count:
        rank = rng.randrange(total)
        if rank not in seen:
            seen.add(rank)
            ranks.append(rank)
    return ranks


def _unrank_lex_chunk(
    periods: int,
    half: int,
    ranks: list[int],
    comb_table: list[list[int]],
    w: np.ndarray,
) -> None:
    w.fill(0.0)
    for i, r in enumerate(ranks):
        x = 0
        rem_k = half
        row = w[i]
        while rem_k > 0:
            c = comb_table[periods - 1 - x][rem_k - 1]
            if r < c:
                row[x] = 1.0
                x += 1
                rem_k -= 1
            else:
                r -= c
                x += 1


def _unrank_clex_chunk(
    periods: int,
    half: int,
    ranks: list[int],
    t_by_k: list[tuple[int, ...]],
    w: np.ndarray,
) -> None:
    w.fill(0.0)
    for i, r in enumerate(ranks):
        x = periods - 1
        rem_k = half
        row = w[i]
        while rem_k > 1:
            tk = t_by_k[rem_k]
            while r < tk[x]:
                x -= 1
            r -= tk[x]
            row[x] = 1.0
            x -= 1
            rem_k -= 1
        if rem_k == 1:
            row[r] = 1.0


def _run_monte_carlo_paths(
    arr: np.ndarray,
    *,
    paths: int,
    block: int,
    seed: int,
) -> tuple[np.ndarray, np.ndarray]:
    length = len(arr)
    n_blocks = (length + block - 1) // block
    rem = length - (n_blocks - 1) * block
    full_blocks = n_blocks if rem == block else n_blocks - 1

    # Log-space domain avoids intermediate equity overflow while remaining mathematically
    # equivalent to multiplicative drawdown whenever every step satisfies 1 + r > 0.
    use_log = bool(arr.min() > -1.0)
    if use_log:
        with np.errstate(over="ignore"):
            log_r = np.log1p(arr)
        use_log = bool(np.isfinite(log_r).all())

    buf = np.empty(length + block - 1, dtype=np.float64)
    if use_log:
        buf[:length] = log_r
        buf[length:] = log_r[: block - 1]
    else:
        buf[:length] = arr
        buf[length:] = arr[: block - 1]

    windows = sliding_window_view(buf, block)
    rng = np.random.default_rng(seed)
    terminal = np.empty(paths, dtype=np.float64)
    drawdowns = np.empty(paths, dtype=np.float64)

    if not use_log:
        chunk_p = max(16, min(256, (256 * 1024) // max(1, length)))
        with np.errstate(over="ignore", divide="ignore", invalid="ignore"):
            for start in range(0, paths, chunk_p):
                m = min(chunk_p, paths - start)
                starts = rng.integers(0, length, size=(m, n_blocks))
                path_returns = windows[starts].reshape(m, n_blocks * block)[:, :length]
                equity = np.cumprod(1.0 + path_returns, axis=1)
                peaks = np.maximum(1.0, np.maximum.accumulate(equity, axis=1))
                worst = np.minimum(0.0, ((equity / peaks) - 1.0).min(axis=1) * 100.0)
                terminal[start : start + m] = (equity[:, -1] - 1.0) * 100.0
                drawdowns[start : start + m] = worst
        return terminal, drawdowns

    # Exact block-prefix decomposition in log-space:
    # For block b with prefix sum S_b, prior global peak P_b, intra-block cumsum c_k,
    # intra-block peak p_k = max(0, max_{j<=k} c_j), and intra-block drawdown d_b = min_k(c_k - p_k):
    #   min_k (L_{b,k} - M_{b,k}) = min(S_b + min_k(c_k) - P_b, d_b)
    #   P_{b+1} = max(P_b, S_b + max_k(c_k)).
    # This reduces work from O(paths * length) to O(length * block + paths * ceil(length / block)).
    block_cumsum = windows.cumsum(axis=1)
    block_total = np.ascontiguousarray(block_cumsum[:, -1])
    block_cmax = np.ascontiguousarray(block_cumsum.max(axis=1))
    block_cmin = np.ascontiguousarray(block_cumsum.min(axis=1))
    block_peaks = np.maximum(0.0, np.maximum.accumulate(block_cumsum, axis=1))
    block_dintra = np.ascontiguousarray((block_cumsum - block_peaks).min(axis=1))

    # Keep transposed (n_blocks, m) scratch buffers L1/L2-resident and unit-stride across m paths
    # so cumsum, maximum.accumulate, and min vectorize across independent paths simultaneously.
    chunk_p = max(32, min(256, (24 * 1024) // max(1, n_blocks)))
    m_max = min(chunk_p, paths)
    ends_flat = np.empty((n_blocks + 1) * m_max, dtype=np.float64)
    tmp_flat = np.empty(full_blocks * m_max, dtype=np.float64)
    peaks_flat = np.empty(full_blocks * m_max, dtype=np.float64)
    bd_flat = np.empty(full_blocks * m_max, dtype=np.float64)

    with np.errstate(over="ignore"):
        for start in range(0, paths, chunk_p):
            m = min(chunk_p, paths - start)
            starts = rng.integers(0, length, size=(n_blocks, m))

            ends = ends_flat[: (n_blocks + 1) * m].reshape(n_blocks + 1, m)
            ends[0].fill(0.0)
            np.take(block_total, starts, out=ends[1:])
            np.cumsum(ends[1:], axis=0, out=ends[1:])

            tmp = tmp_flat[: full_blocks * m].reshape(full_blocks, m)
            peaks = peaks_flat[: full_blocks * m].reshape(full_blocks, m)
            np.take(block_cmax, starts[:full_blocks], out=tmp)
            tmp += ends[:full_blocks]
            np.maximum(tmp, 0.0, out=tmp)
            np.maximum.accumulate(tmp, axis=0, out=peaks)

            np.take(block_cmin, starts[:full_blocks], out=tmp)
            tmp += ends[:full_blocks]
            if full_blocks > 1:
                tmp[1:] -= peaks[:-1]
            bd_buf = bd_flat[: full_blocks * m].reshape(full_blocks, m)
            np.take(block_dintra, starts[:full_blocks], out=bd_buf)
            np.minimum(tmp, bd_buf, out=tmp)
            dd = tmp.min(axis=0)

            if rem < block:
                last_c = block_cumsum[starts[full_blocks], :rem].T
                lv = last_c + ends[full_blocks : full_blocks + 1]
                lp = np.maximum(peaks[full_blocks - 1 : full_blocks], np.maximum.accumulate(lv, axis=0))
                dd = np.minimum(0.0, np.minimum(dd, (lv - lp).min(axis=0)))
                term_log = lv[-1]
            else:
                dd = np.minimum(0.0, dd)
                term_log = ends[full_blocks]

            terminal[start : start + m] = np.expm1(term_log) * 100.0
            drawdowns[start : start + m] = np.expm1(dd) * 100.0
    return terminal, drawdowns


def _histogram_array(values: np.ndarray, *, bins: int) -> list[dict[str, float | int]]:
    finite_mask = np.isfinite(values)
    if not finite_mask.any():
        low = float(values.min())
        return [{"value": round(low, 4), "count": int(values.size)}]
    finite_vals = values[finite_mask]
    low = float(finite_vals.min())
    high = float(finite_vals.max())
    if math.isclose(low, high) and finite_mask.all():
        return [{"value": round(low, 4), "count": int(values.size)}]
    width = (high - low) / bins if not math.isclose(low, high) else 1.0
    counts = np.zeros(bins, dtype=np.intp)
    if finite_vals.size:
        indices = np.clip(((finite_vals - low) / width).astype(np.intp), 0, bins - 1)
        counts += np.bincount(indices, minlength=bins)
    if not finite_mask.all():
        counts[0] += int(np.sum(np.isneginf(values)))
        counts[bins - 1] += int(np.sum(np.isposinf(values)))
    return [
        {"value": round(low + (index + 0.5) * width, 4), "count": int(count)}
        for index, count in enumerate(counts.tolist())
    ]


def _percentiles_array(values: np.ndarray) -> dict[str, float]:
    if values.size == 0:
        return {}
    ordered = np.sort(values)
    n = ordered.size
    result: dict[str, float] = {}
    for item in (1, 5, 25, 50, 75, 95, 99):
        position = (n - 1) * (item / 100.0)
        lower = int(math.floor(position))
        upper = int(math.ceil(position))
        if lower == upper:
            quantile = float(ordered[lower])
        else:
            quantile = float(ordered[lower]) * (upper - position) + float(ordered[upper]) * (position - lower)
        result[str(item)] = round(quantile, 4)
    return result


def _number(value: Any) -> float:
    try:
        number = float(value or 0.0)
        return number if math.isfinite(number) else 0.0
    except (TypeError, ValueError):
        return 0.0


def _finite(value: Any) -> bool:
    try:
        return value is not None and math.isfinite(float(value))
    except (TypeError, ValueError):
        return False


def _sigmoid_score(value: float) -> float:
    return 1.0 / (1.0 + math.exp(-max(-30.0, min(30.0, value))))

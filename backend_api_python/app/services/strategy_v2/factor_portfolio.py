"""Explicit long-only group portfolios and bounded rank-weighted combinations."""

from __future__ import annotations

import math



def compound_curve(rows):
    nav = 1.0
    peak = 1.0
    drawdown = 0.0
    points = []
    for row in rows:
        value = float(row["netReturn"])
        if not math.isfinite(value):
            raise ValueError("factor.noData")
        nav *= max(0.0, 1.0 + value)
        peak = max(peak, nav)
        drawdown = max(drawdown, 1.0 - nav / peak)
        points.append({"time": row.get("returnTime", row["time"]), "net": nav})
    return points, nav - 1.0, drawdown


def portfolio_summary(selected, baseline):
    curve, net_return, drawdown = compound_curve(selected)
    baseline_curve, baseline_return, _ = compound_curve(baseline)
    return {
        "kind": "equal_weight_top_group",
        "curve": curve,
        "baselineCurve": baseline_curve,
        "netReturn": net_return,
        "baselineReturn": baseline_return,
        "excessReturn": net_return - baseline_return,
        "maxDrawdown": drawdown,
        "rebalanceCount": len(selected),
        "winRate": sum(float(row["netReturn"]) > 0 for row in selected) / len(selected) if selected else None,
        "averageTurnover": sum(float(row["turnover"]) for row in selected[1:]) / max(1, len(selected) - 1),
    }


def combine_rank_panels(panels, weights, membership):
    """Use same-time active-universe percentile ranks; require every component."""
    if len(panels) < 2 or len(panels) != len(weights):
        raise ValueError("strategyV2.factorBenchmarkMinimumFactors:2")
    numbers = [float(value) for value in weights]
    if any(not math.isfinite(value) or value <= 0 for value in numbers):
        raise ValueError("factor.invalidParams")
    total = sum(numbers)
    result = None
    for panel, weight in zip(panels, numbers):
        ranked = panel.where(membership).rank(axis=1, method="average", pct=True)
        weighted = ranked * (weight / total)
        result = weighted if result is None else result + weighted
    return result

import numpy as np
import pandas as pd
import pytest

from app.services.strategy_v2.factor_portfolio import combine_rank_panels, portfolio_summary
from app.services.strategy_v2.factor_research import FactorResearchEngine


def test_combination_normalizes_weights_uses_current_members_and_requires_all_components():
    first = pd.DataFrame([[1, 2, 3, 100], [3, 1, 2, 999]], columns=list("ABCD"))
    second = pd.DataFrame([[3, 2, 1, 100], [1, np.nan, 2, 999]], columns=list("ABCD"))
    membership = pd.DataFrame([[True, True, True, False]] * 2, columns=list("ABCD"))
    combined = combine_rank_panels([first, second], [3, 1], membership)
    assert list(combined.loc[0, list("ABC")]) == pytest.approx([0.5, 2 / 3, 5 / 6])
    assert pd.isna(combined.loc[0, "D"])
    assert pd.isna(combined.loc[1, "B"])
    pd.testing.assert_frame_equal(combined, combine_rank_panels([first, second], [30, 10], membership))
    first.loc[1] *= -100
    pd.testing.assert_series_equal(combined.loc[0], combine_rank_panels([first, second], [3, 1], membership).loc[0])


@pytest.mark.parametrize("weights", [[0, 1], [-1, 1], [np.nan, 1], [np.inf, 1]])
def test_combination_rejects_invalid_weights(weights):
    panel = pd.DataFrame([[1, 2, 3]])
    with pytest.raises(ValueError, match="factor.invalidParams"):
        combine_rank_panels([panel, panel], weights, panel.notna())


def test_compounding_counts_initial_loss_and_uses_realized_dates():
    selected = [
        {"time": "signal1", "returnTime": "exit1", "netReturn": -0.1, "turnover": 1},
        {"time": "signal2", "returnTime": "exit2", "netReturn": 0.2, "turnover": 0.5},
    ]
    result = portfolio_summary(selected, [{"time": "exit1", "netReturn": 0.02}])
    assert result["netReturn"] == pytest.approx(0.08)
    assert result["maxDrawdown"] == pytest.approx(0.1)
    assert result["excessReturn"] == pytest.approx(0.06)
    assert result["curve"][0]["time"] == "exit1"
    assert result["averageTurnover"] == 0.5


def test_direction_costs_and_frame_order_do_not_change_group_identity():
    dates = pd.date_range("2025-01-01", periods=30)
    frames = {letter: pd.DataFrame({"open": [100 + i * offset for i in range(30)], "close": [100 + i * offset for i in range(30)], "signal": offset}, index=dates) for offset, letter in enumerate("ABCDEF", 1)}
    engine = FactorResearchEngine()
    def run(direction=1, cost=0, data=None):
        return engine.run(frames=data or frames, factor_id="signal", start_date=dates[0], end_date=dates[-1], groups=3, holding_period=2, direction=direction, commission=cost, slippage=0)
    positive = run()
    negative = run(-1)
    assert positive["rankIc"] > 0 > negative["rankIc"]
    assert positive["portfolio"]["netReturn"] > negative["portfolio"]["netReturn"]
    assert run(cost=0.01)["portfolio"]["netReturn"] < positive["portfolio"]["netReturn"]
    assert positive["portfolio"]["curve"][0]["time"] == str(dates[3])
    assert run(data=dict(reversed(list(frames.items()))))["portfolio"] == positive["portfolio"]


@pytest.mark.parametrize("factor_id", ["momentum_20", "volatility_20", "reversal_5"])
def test_technical_lookbacks_use_each_instruments_own_trading_bars(factor_id):
    business_dates = pd.bdate_range("2025-01-01", periods=60)
    calendar_dates = pd.date_range(business_dates[0], business_dates[-1])
    frames = {
        "STOCK": pd.DataFrame({"close": 100 + np.arange(60) + np.sin(np.arange(60))}, index=business_dates),
        "CRYPTO": pd.DataFrame({"close": 100 + np.arange(len(calendar_dates))}, index=calendar_dates),
    }
    engine = FactorResearchEngine()
    close = engine._panel(frames, "close")
    panel = engine._factor_panel(frames, factor_id, close, {}, close.index)
    stock_only = {"STOCK": frames["STOCK"]}
    expected = engine._factor_panel(stock_only, factor_id, engine._panel(stock_only, "close"), {}, business_dates)
    pd.testing.assert_series_equal(panel["STOCK"].reindex(business_dates), expected["STOCK"], check_freq=False)
    assert panel["STOCK"].notna().sum() >= 40
    assert panel.loc[panel.index.dayofweek >= 5, "STOCK"].isna().all()

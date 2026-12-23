from copy import deepcopy
from decimal import Decimal

import pytest
from flask import Flask

from app.routes.strategy_ledger_routes import _trade_payload
from app.utils.trade_order_groups import group_trade_orders


def fill(id, amount, price, **extra):
    return dict(dict(id=id, user_id=1, strategy_id=7, credential_id=3, exchange_id="alpaca",
                     market_type="usstock", symbol="INTC", type="open_long", pending_order_id=275862,
                     exchange_order_id="alpaca-one", amount=Decimal(str(amount)), price=Decimal(str(price)),
                     value=Decimal(str(amount)) * Decimal(str(price)), profit=None, net_pnl=None,
                     commission=Decimal("0"), commission_quote=Decimal("0"), commission_ccy="USD",
                     fee_status="actual_zero", reference_price=Decimal("60.19"), created_at=100 + id), **extra)


def test_donchian_partial_fills_are_one_order_with_original_details():
    rows = [fill(3, "1.262447963", "60.2"), fill(2, 7, "60.19"), fill(1, 6, "60.18667")]
    original = deepcopy(rows)
    grouped = group_trade_orders(rows)
    assert len(grouped) == 1
    summary = grouped[0]
    assert summary["amount"] == pytest.approx(14.262447963)
    assert summary["price"] == pytest.approx(sum(float(r["value"]) for r in rows) / 14.262447963)
    assert summary["fill_count"] == 3
    assert [r["id"] for r in summary["children"]] == [3, 2, 1]
    assert all(r["is_fill_detail"] for r in summary["children"])
    assert summary["profit"] is None
    assert summary["commission_quote"] == 0
    assert rows == original


@pytest.mark.parametrize("field,value", [
    ("user_id", 2), ("strategy_id", 8), ("credential_id", 4), ("exchange_id", "forthright"),
    ("market_type", "swap"), ("symbol", "AAPL"), ("type", "close_long"),
    ("exchange_order_id", "another-order"), ("grid_order_id", 9),
    ("pnl_source", "grid_exchange_order_pairs"),
])
def test_distinct_order_and_account_boundaries_are_never_merged(field, value):
    assert len(group_trade_orders([fill(2, 1, 60, **{field: value}), fill(1, 1, 60)])) == 2


def test_missing_exchange_identity_requires_same_pending_order():
    rows = [fill(i, 1, 60, exchange_order_id="", pending_order_id=pending) for i, pending in [(4, 7), (3, 7), (2, None), (1, None)]]
    grouped = group_trade_orders(rows)
    assert len(grouped) == 3
    assert grouped[0]["fill_count"] == 2
    assert "children" not in grouped[1]


def test_order_pagination_cannot_split_fills_and_default_api_stays_compatible():
    rows = [fill(3, 2, 61), fill(2, 1, 60, exchange_order_id="other"), fill(1, 3, 60)]
    with Flask(__name__).test_request_context("/?group_by=order&page=1&page_size=1"):
        payload = _trade_payload(rows, leverage=1, market_type="spot", cost_summary={"net_realized_pnl": 12})
    assert payload["total"] == 2
    assert payload["items"][0]["amount"] == 5
    assert isinstance(payload["items"][0]["children"][0]["amount"], float)
    assert payload["cost_summary"] == {"net_realized_pnl": 12}
    with Flask(__name__).test_request_context("/?page=1&page_size=1"):
        raw = _trade_payload(rows, leverage=1, market_type="spot")
    assert raw["total"] == 3
    assert raw["items"][0]["id"] == 3


def test_close_profit_and_fees_sum_but_reported_order_pnl_is_not_multiplied():
    rows = [fill(2, 2, 61, type="close_long", profit=4, profit_gross=5, net_pnl=4,
                 commission=1, commission_quote=1, fee_status="actual", exchange_pnl={"status": "reported", "amount": 10}),
            fill(1, 1, 60, type="close_long", profit=-2, profit_gross=-1, net_pnl=-2,
                 commission=1, commission_quote=1, fee_status="actual", exchange_pnl={"status": "order_total_elsewhere"})]
    result = group_trade_orders(rows)[0]
    assert result["net_pnl"] == result["profit"] == 2
    assert result["commission_quote"] == 2
    assert result["exchange_pnl"]["amount"] == 10
    assert result["price_deviation_pct"] == pytest.approx(-(result["price"] / 60.19 - 1) * 100)


@pytest.mark.parametrize('query', ['/', '/?page=1&page_size=1', '/?group_by=order&page=2&page_size=1'])
def test_win_rate_uses_all_net_exit_fills_before_pagination_and_grouping(query):
    rows = [
        fill(5, 1, 60, type='close_long', profit=0.0055, net_pnl=-0.0121469),
        fill(4, 1, 60, type='close_long', profit=1, net_pnl=0.9),
        fill(3, 1, 60, type='reduce_long', profit=0, net_pnl=0),
        fill(2, 1, 60),
        fill(1, 1, 60, type='bad_debt', profit=50),
    ]
    with Flask(__name__).test_request_context(query):
        payload = _trade_payload(rows, leverage=1, market_type='spot')
    assert payload['trade_stats'] == {'completed_trades': 3, 'wins': 1, 'win_rate': 1 / 3}


def test_incomplete_fees_or_references_stay_unknown():
    rows = [fill(2, 1, 61, commission=1, commission_quote=1, fee_status="actual"),
            fill(1, 1, 60, fee_status="pending", reference_price=None)]
    result = group_trade_orders(rows)[0]
    assert result["fee_status"] == "pending"
    assert result["commission"] is result["commission_quote"] is None
    assert result["reference_price"] is result["price_deviation_pct"] is None


def test_native_commissions_in_different_currencies_are_not_added():
    result = group_trade_orders([fill(2, 1, 60, commission=1, commission_quote=1, fee_status="actual"),
                                fill(1, 1, 60, commission=2, commission_quote=15, commission_ccy="BNB", fee_status="actual")])[0]
    assert result["commission"] is None
    assert result["commission_ccy"] == "MIXED"
    assert result["commission_quote"] == 16

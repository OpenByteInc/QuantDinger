import pytest

from app.services.live_trading.account_positions import (
    account_legs_from_exchange_maps, snapshot_rows_to_account_legs,
)
from app.services.live_trading.account_snapshot import _position_valuation
from app.services.live_trading.broker_snapshot import broker_position_maps
from app.services.pending_orders.position_sync_cache import (
    get_position_sync_snapshot, invalidate_position_sync_snapshot, set_position_sync_snapshot,
)


@pytest.mark.parametrize("fields, expected", [
    ({"markPx": "2780", "upl": "0"}, 0),
    ({"markPrice": "2780", "unRealizedProfit": "-221.3"}, -221.3),
    ({"markPrice": "2780", "unrealisedPnl": "NaN"}, -220),
    ({"mark_price": "2780", "unrealised_pnl": "-219.8"}, -219.8),
    ({"markPrice": "2780", "settleCoin": "ETH"}, None),
])
def test_snapshot_and_cached_mirror_agree(fields, expected):
    symbol = "ETH/USDT"
    row = dict(symbol=symbol, size=1, side="long", entry_price=3000, **_position_valuation(fields))
    live = snapshot_rows_to_account_legs([row])[0]
    assert live["mark_price"] == 2780
    assert live["unrealized_pnl"] == expected
    key = "test-position-valuation"
    set_position_sync_snapshot(key, {symbol: {"long": 1}}, {symbol: {"long": 3000}},
                               {}, {(symbol, "long"): row["valuation"]})
    try:
        leg = account_legs_from_exchange_maps(*get_position_sync_snapshot(key))[0]
        assert leg.mark_price == 2780
        assert leg.unrealized_pnl == expected
    finally:
        invalidate_position_sync_snapshot(key)


def test_broker_combines_lots_without_losing_zero_pnl():
    quotes = {}
    row = {"symbol": "AAPL", "quantity": 1, "current_price": 100}
    maps = broker_position_maps([dict(row, avgCost=98, unrealized_pnl=2),
                                 dict(row, avgCost=102, unrealized_pnl=-2)], valuations=quotes)
    leg = account_legs_from_exchange_maps(*maps, quotes, "spot")[0]
    assert (leg.size, leg.entry_price, leg.mark_price, leg.unrealized_pnl) == (2, 100, 100, 0)

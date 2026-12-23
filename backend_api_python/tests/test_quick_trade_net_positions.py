"""Quick Trade should reconstruct exposure using the mode of each fill."""

import json
from decimal import Decimal

import pytest

from app.services.live_trading.binance import BinanceFuturesClient
from app.services.quick_trade.position_activity import (
    binance_position_history,
    quick_trade_position_history,
    tracked_quick_trade_legs,
)


def fill(n, side, qty, price=100, *, position="BOTH", close="", fee=0):
    raw = {"positionSide": position} if position else {}
    if close:
        raw["_quick_trade"] = {"is_close": True, "close_side": close}
    return {
        "id": n,
        "created_at": f"2026-01-01T00:00:{n:02d}",
        "exchange_order_id": str(n),
        "side": side,
        "filled_amount": Decimal(str(qty)),
        "avg_fill_price": price,
        "status": "filled",
        "leverage": n,
        "commission_quote": fee,
        "raw_result": raw,
    }


def test_one_way_btc_reversal_clears_both_old_legs_and_replays_idempotently():
    rows = [
        fill(1, "sell", "0.0106", 46777),
        fill(2, "buy", "0.0107", 46334.4),
        fill(3, "buy", "0.0107", 46334.4),
        fill(4, "sell", "0.0108", 46321.07777778, close="long"),
        fill(5, "sell", "0.0107", 46320.30560748),
    ]
    rows[1]["raw_result"] = json.dumps(rows[1]["raw_result"])
    assert tracked_quick_trade_legs(rows[:2])["legs"] == [
        dict(side="long", quantity=0.0001, entry_price=pytest.approx(46334.4),
             leverage=2, opened_at=rows[1]["created_at"])
    ]
    assert tracked_quick_trade_legs(rows[:4])["legs"] == []
    for _ in range(3):
        tracked = tracked_quick_trade_legs(rows[::-1])
        assert tracked["recorded_ids"] == {"1", "2", "3", "4", "5"}
        assert tracked["legs"] == [
            dict(side="short", quantity=0.0107, entry_price=pytest.approx(46320.30560748),
                 opened_at=rows[-1]["created_at"], leverage=5)
        ]
    history = quick_trade_position_history(rows, "BTC/USDT")["positions"]
    assert [(p["side"], p["quantity"]) for p in history] == [("long", 0.0108), ("short", 0.0106)]


@pytest.mark.parametrize("mode", [{"positionSide": "BOTH"}, {"posSide": "net"}, {"positionIdx": 0}])
def test_sell_first_reduces_long_then_opens_short_with_only_remaining_fees(mode):
    rows = [
        fill(1, "buy", 2, 100, fee=2),
        fill(2, "sell", 1, 101, fee=1),
        fill(3, "sell", 3, 110, fee=3),
        fill(4, "buy", 2, 105, fee=2),
    ]
    for row in rows:
        row["raw_result"] = mode
    assert tracked_quick_trade_legs(rows[:2])["legs"] == [
        dict(side="long", quantity=1, entry_price=100, opened_at=rows[0]["created_at"], leverage=1)
    ]
    assert tracked_quick_trade_legs(rows[:3])["legs"] == [
        dict(side="short", quantity=2, entry_price=110, opened_at=rows[2]["created_at"], leverage=3)
    ]
    assert tracked_quick_trade_legs(rows)["legs"] == []
    closed = quick_trade_position_history(rows, "BTC/USDT")["positions"]
    assert [(p["side"], p["quantity"], p["fee"], p["pnl"]) for p in closed] == [
        ("short", 2, 4, 6), ("long", 1, 2, 8), ("long", 1, 2, -1)
    ]


@pytest.mark.parametrize("mode", ["hedge", "unknown"])
def test_never_offset_separate_legs_without_one_way_evidence(mode):
    rows = [
        fill(1, "buy", 2, position="LONG" if mode == "hedge" else ""),
        fill(2, "sell", 3, position="SHORT" if mode == "hedge" else ""),
        fill(3, "buy", 1, position="SHORT" if mode == "hedge" else "", close="short"),
    ]
    legs = tracked_quick_trade_legs(rows)["legs"]
    assert [(leg["side"], leg["quantity"]) for leg in legs] == [("long", 2), ("short", 2)]
    assert len(quick_trade_position_history(rows, "BTC/USDT")["positions"]) == 1


@pytest.mark.parametrize("flag", [True, "true"])
def test_reduce_only_cannot_open_remainder_even_if_local_records_are_incomplete(flag):
    rows = [fill(1, "sell", 1), fill(2, "buy", 3)]
    rows[-1]["raw_result"]["reduceOnly"] = flag
    assert tracked_quick_trade_legs(rows)["legs"] == []
    assert tracked_quick_trade_legs(rows[1:])["legs"] == []
    assert quick_trade_position_history(rows, "BTC/USDT")["positions"][0]["quantity"] == 1


def test_spot_and_unfilled_orders_do_not_create_short_inventory():
    rows = [fill(1, "buy", 1), fill(2, "sell", 2), fill(3, "buy", 1)]
    rows[-1]["status"] = "submitted"
    assert tracked_quick_trade_legs(rows, "spot") == {"legs": [], "recorded_ids": {"1", "2"}}


def test_each_fill_uses_its_own_mode_and_never_nets_hedge_legs():
    rows = [
        fill(1, "sell", 1),
        fill(2, "buy", 1),
        fill(3, "sell", 2, position="SHORT"),
        fill(4, "buy", 3, position="LONG"),
        fill(5, "sell", 1, position="LONG"),
    ]
    legs = tracked_quick_trade_legs(rows)["legs"]
    assert [(leg["side"], leg["quantity"]) for leg in legs] == [("long", 2), ("short", 2)]
    history = quick_trade_position_history(rows, "BTC/USDT")["positions"]
    assert [(p["side"], p["quantity"]) for p in history] == [("long", 1), ("short", 1)]


@pytest.mark.parametrize("base_qty", [0, None, "NaN", "bad"])
def test_missing_or_invalid_fill_cannot_turn_margin_into_a_position(base_qty):
    row = dict(fill(1, "buy", 1), filled_amount=base_qty, amount=500)
    assert not tracked_quick_trade_legs([row])["legs"]


def test_binance_reversal_realized_pnl_belongs_entirely_to_the_closing_part(monkeypatch):
    client = object.__new__(BinanceFuturesClient)
    rows = [
        dict(id=1, side="SELL", qty="1", price="105", realizedPnl="0", commission="1"),
        dict(id=2, side="BUY", qty="3", price="100", realizedPnl="5", commission="3"),
        dict(id=3, side="SELL", qty="2", price="110", realizedPnl="20", commission="2"),
    ]
    for row in rows:
        row.update(time=1700000000000 + row["id"], positionSide="BOTH", symbol="BTCUSDT")
    monkeypatch.setattr(client, "get_user_trades", lambda **kw: rows)
    closed = binance_position_history(client, "BTC/USDT")["positions"]
    assert [(p["side"], p["gross_pnl"], p["fee"], p["pnl"]) for p in closed] == [
        ("long", 20, 4, 16), ("short", 5, 2, 3)
    ]

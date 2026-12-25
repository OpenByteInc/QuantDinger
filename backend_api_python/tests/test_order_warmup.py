from collections import OrderedDict
import threading
from unittest.mock import Mock

import pytest

from app.services.live_trading import order_warmup as module


def test_warmup_is_bounded_coalesced_and_scoped(monkeypatch):
    queued = []
    monkeypatch.setattr(module, "_executor", Mock(submit=lambda fn: queued.append(fn)))
    monkeypatch.setattr(module, "_slots", threading.BoundedSemaphore(2))
    monkeypatch.setattr(module, "_pending", set())
    monkeypatch.setattr(module, "_completed", OrderedDict())
    client = object()
    factory = Mock(return_value=client)
    warm = Mock()
    monkeypatch.setattr("app.services.live_trading.factory.create_client", factory)
    monkeypatch.setattr("app.services.quick_trade.account_warmup.warm_quick_trade_account", warm)
    config = {"exchange_id": "okx", "environment": "demo"}
    def schedule(user=1, cfg=config):
        return module.schedule_order_warmup(cfg, user_id=user, market_type="spot", symbol="BTC/USDT")
    assert schedule()
    assert not schedule()
    assert schedule(user=2)
    assert not schedule(user=3)
    assert not warm.called
    queued.pop(0)()
    warm.assert_called_once()
    assert not schedule()
    assert schedule(cfg={**config, "environment": "live"})
    factory.assert_called_once_with(config, market_type="spot", user_id=1)
    for task in queued:
        task()
    assert not module._pending


def test_warmup_resumes_next_credential_after_saturation(monkeypatch):
    cursor = Mock()
    rows = [dict(id=i, user_id=i, symbol="NVDA", exchange_config={"exchange_id": "alpaca"}) for i in range(1, 11)]
    cursor.fetchall.side_effect = [rows, rows[8:]]
    from contextlib import nullcontext
    monkeypatch.setattr("app.utils.db.get_db_connection", lambda: nullcontext(Mock(cursor=lambda: cursor)))
    monkeypatch.setattr("app.services.exchange_execution.resolve_exchange_config", lambda cfg, **kw: cfg)
    monkeypatch.setattr(module, "_warmup_cursor", 0)
    monkeypatch.setattr(module, "_pending", set())
    monkeypatch.setattr(module, "schedule_order_warmup", lambda cfg, **kw: module._pending.add(kw["user_id"]))
    module.warm_running_strategy_accounts()
    assert module._pending == set(range(1, 9))
    module._pending.clear()
    module.warm_running_strategy_accounts()
    assert cursor.execute.call_args.args[1] == (8,)
    assert module._pending == {9, 10}
    assert module._warmup_cursor == 0


def test_failed_executor_releases_warmup_slot(monkeypatch):
    monkeypatch.setattr(module, "_executor", Mock(submit=Mock(side_effect=RuntimeError("shutdown"))))
    monkeypatch.setattr(module, "_slots", threading.BoundedSemaphore(1))
    monkeypatch.setattr(module, "_pending", set())
    assert not module.schedule_order_warmup({"exchange_id": "okx"}, user_id=2, market_type="spot", symbol="BTC/USDT")
    assert module._slots.acquire(blocking=False)
    assert not module._pending


@pytest.mark.parametrize("venue,spot,swap", [
    ("binance", "get_symbol_filters", "get_symbol_filters"),
    ("bybit", "get_instrument_info", "get_instrument_info"),
    ("gate", "get_currency_pair", "get_contract"),
    ("htx", "get_spot_symbol_info", "get_contract_info"),
    ("bitget", "get_symbol_meta", "prepare_ws_order_entry"),
    ("okx", "prepare_ws_order_entry", "prepare_ws_order_entry"),
])
@pytest.mark.parametrize("market", ["spot", "swap"])
def test_strategy_warmup_only_reads_rules_and_prepares_transport(monkeypatch, venue, spot, swap, market):
    method = spot if market == "spot" else swap
    client = Mock(spec=[method])
    monkeypatch.setattr(module, "_executor", Mock(submit=lambda fn: fn()))
    monkeypatch.setattr(module, "_completed", OrderedDict())
    monkeypatch.setattr("app.services.live_trading.factory.create_client", Mock(return_value=client))
    prepare = Mock()
    monkeypatch.setattr("app.services.quick_trade.account_warmup.warm_websocket_order_client", prepare)
    assert module.schedule_order_warmup({"exchange_id": venue}, user_id=4, market_type=market,
                                        symbol="BTC/USDT", preload_specs=True)
    getattr(client, method).assert_called_once()
    prepare.assert_called_once_with(client, exchange_id=venue, market_type=market)
    assert not module.schedule_order_warmup({"exchange_id": venue}, user_id=4, market_type=market,
                                            symbol="basket:100", preload_specs=True)


def test_binance_public_filters_reused_across_entry_clients_only(monkeypatch):
    from app.services.live_trading.binance import BinanceFuturesClient
    from app.services.live_trading.public_specs import strategy_specs

    def client(demo=False):
        return BinanceFuturesClient(api_key="fixture", secret_key="fixture", enable_demo_trading=demo)

    request = Mock(return_value={"symbols": [
        {"symbol": symbol, "status": "TRADING", "filters": [{"filterType": "LOT_SIZE", "stepSize": step}]}
        for symbol, step in [("XAUUSDT", "0.01"), ("XAUTUSDT", "0.001")]
    ]})
    monkeypatch.setattr(BinanceFuturesClient, "_public_request", request)
    with strategy_specs():
        for _ in range(3):
            assert client().get_symbol_filters(symbol="XAU/USDT")["LOT_SIZE"]["stepSize"] == "0.01"
            assert client().get_symbol_filters(symbol="XAUT/USDT")["LOT_SIZE"]["stepSize"] == "0.001"
        assert request.call_count == 2
        client(demo=True).get_symbol_filters(symbol="XAU/USDT")
        assert request.call_count == 3
    client().get_symbol_filters(symbol="XAU/USDT")
    assert request.call_count == 4

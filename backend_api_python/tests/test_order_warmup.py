from collections import OrderedDict
import threading
from unittest.mock import Mock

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


def test_failed_executor_releases_warmup_slot(monkeypatch):
    monkeypatch.setattr(module, "_executor", Mock(submit=Mock(side_effect=RuntimeError("shutdown"))))
    monkeypatch.setattr(module, "_slots", threading.BoundedSemaphore(1))
    monkeypatch.setattr(module, "_pending", set())
    assert not module.schedule_order_warmup({"exchange_id": "okx"}, user_id=2, market_type="spot", symbol="BTC/USDT")
    assert module._slots.acquire(blocking=False)
    assert not module._pending

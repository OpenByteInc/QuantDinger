"""Viewer notifications are tenant scoped, bounded and never required for orders."""

import inspect
import json
from contextlib import contextmanager
from decimal import Decimal
from unittest.mock import Mock

import pytest
from flask import Flask, g

from app.services import account_changes as changes


class MemoryRedis:
    def __init__(self):
        self.values = {}
        self.sorted = {}

    def setex(self, key, ttl, value):
        assert ttl > 0
        self.values[key] = value

    def get(self, key):
        return self.values.get(key)

    def mget(self, keys):
        return [self.get(key) for key in keys]

    def pipeline(self, **kwargs):
        return self

    def execute(self):
        return []

    def zadd(self, key, values):
        self.sorted.setdefault(key, {}).update(values)

    def zremrangebyscore(self, key, lower, upper):
        self.sorted[key] = {k: v for k, v in self.sorted.get(key, {}).items() if v > upper}

    def zrangebyscore(self, key, lower, upper, **kwargs):
        return [k for k, v in self.sorted.get(key, {}).items() if v >= lower]


def test_revisions_isolate_owners_accounts_and_retain_multiple_symbols(monkeypatch):
    redis = MemoryRedis()
    store = changes.AccountChangeStore(redis)
    monkeypatch.setattr(changes.time, "time", lambda: 1000)
    store.publish(1, 10)
    first = store.revision(1, 10)
    assert first and not store.revision(2, 10) and not store.revision(1, 11)
    store.publish(1, 10)
    assert store.revision(1, 10) != first
    for symbol in ["BTC/USDT", "ETH/USDT"]:
        store.touch(1, 10, symbol)
    assert {row["symbol"] for row in store.active()} == {"BTC/USDT", "ETH/USDT"}
    monkeypatch.setattr(changes.time, "time", lambda: 1091)
    assert store.active() == []


def test_cache_outage_does_not_fail_execution(monkeypatch):
    monkeypatch.setattr(changes, "AccountChangeStore", Mock(side_effect=RuntimeError("offline")))
    changes.publish_account_change(1, 10)


@pytest.mark.parametrize("credential,owned,status", [("9", False, 404), ("-1", True, 400), ("x", True, 400), ("9", True, 200)])
def test_route_checks_ownership_before_subscribing(monkeypatch, credential, owned, status):
    from app.routes import quick_trade
    cur = Mock()
    cur.fetchone.return_value = {"id": 9} if owned else None
    db = Mock()
    db.cursor.return_value = cur

    @contextmanager
    def connection():
        yield db

    monkeypatch.setattr("app.utils.db.get_db_connection", connection)
    feed = Mock(return_value=("stream", 200))
    monkeypatch.setattr(changes, "account_change_response", feed)
    app = Flask(__name__)
    with app.test_request_context(f"/?credential_id={credential}&symbol=BTC%2FUSDT"):
        g.user_id = 71
        response = inspect.unwrap(quick_trade.account_events)()
        assert response[1] == status
    if status == 200:
        feed.assert_called_once_with(71, 9, "BTC/USDT")
        assert cur.execute.call_args.args[1] == (9, 71)
    else:
        feed.assert_not_called()


@pytest.mark.parametrize("has_slot", [False, True])
def test_stream_first_frame_and_cleanup_do_not_leak_slots(monkeypatch, has_slot):
    from app.services.market import quote_stream
    store = changes.AccountChangeStore(MemoryRedis())
    store.publish(71, 9)
    monkeypatch.setattr(changes, "AccountChangeStore", lambda: store)
    sessions = Mock()
    sessions.acquire_stream.return_value = ("lease", "token")
    monkeypatch.setattr(quote_stream, "QuoteSnapshotStore", lambda **kwargs: sessions)
    monkeypatch.setattr(quote_stream, "acquire_stream_slot", lambda: has_slot)
    release = Mock()
    monkeypatch.setattr(quote_stream, "release_stream_slot", release)
    with Flask(__name__).test_request_context():
        response = changes.account_change_response(71, 9, "BTC/USDT")
        first = next(iter(response.response))
        assert json.loads(first.split("data: ", 1)[1])["revision"] == store.revision(71, 9)
        assert response.headers["X-Account-Reconnect-Ms"] == ("1000" if has_slot else "5000")
        response.close()
        response.close()
    assert release.call_count == int(has_slot)
    assert sessions.release_stream.call_count == int(has_slot)


def test_projection_notification_happens_after_commit(monkeypatch):
    from app.services.execution_streams import repository
    sequence = []
    cur = Mock()
    cur.fetchone.return_value = {"user_id": 71, "credential_id": 9}
    db = Mock()
    db.cursor.return_value = cur
    db.commit.side_effect = lambda: sequence.append("commit")

    @contextmanager
    def connection():
        yield db

    monkeypatch.setattr(repository, "get_db_connection", connection)
    monkeypatch.setattr(changes, "publish_account_change", lambda user, cred: sequence.append((user, cred)))
    repository.ExecutionEventRepository().mark_processed(10)
    assert sequence == ["commit", (71, 9)]
    sequence.clear()
    db.commit.side_effect = RuntimeError("rollback")
    with pytest.raises(RuntimeError):
        repository.ExecutionEventRepository().mark_processed(11)
    assert sequence == []


@pytest.mark.parametrize("filled,expected", [(0.1, []), (0.2, [(71, 9)])])
def test_reconciliation_notifies_real_changes_without_numeric_type_feedback(monkeypatch, filled, expected):
    from app.services.quick_trade import order_reconciliation as reconciliation
    sequence = []
    cur = Mock()
    db = Mock(cursor=lambda: cur)
    db.commit.side_effect = lambda: sequence.append("commit")

    @contextmanager
    def connection():
        yield db

    monkeypatch.setattr(reconciliation, "get_db_connection", connection)
    monkeypatch.setattr(reconciliation, "build_exchange_config", lambda *a, **k: {})
    monkeypatch.setattr(reconciliation, "create_exchange_client", lambda *a, **k: object())
    monkeypatch.setattr(reconciliation, "guarded_cached", lambda *a, **k: {
        1: {"status": "partial", "filled_amount": filled, "avg_fill_price": 10.1,
            "exchange_status": "partially_filled"},
    })
    monkeypatch.setattr(changes, "publish_account_change", lambda user, cred: sequence.append((user, cred)))
    rows = [{"id": 1, "exchange_id": "okx", "exchange_order_id": "order", "status": "partial",
             "filled_amount": Decimal("0.1"), "avg_fill_price": Decimal("10.1")}]
    reconciliation.reconcile_quick_trade_orders(rows, user_id=71, credential_id=9,
                                               symbol="BTC/USDT", market_type="swap")
    assert sequence == ["commit", *expected]

"""Unread sound cursors retain notification tenancy and read-state semantics."""
from contextlib import contextmanager
import inspect
import sqlite3

from flask import Flask, g
import pytest

from app.routes import strategy_notifications as routes


@pytest.fixture
def summary(monkeypatch):
    db = sqlite3.connect(':memory:')
    db.row_factory = lambda cur, row: {column[0]: value for column, value in zip(cur.description, row)}
    db.executescript('''
        CREATE TABLE qd_strategies_trading (id INTEGER, user_id INTEGER);
        CREATE TABLE qd_strategy_notifications (
            id INTEGER PRIMARY KEY, user_id INTEGER, strategy_id INTEGER,
            signal_type TEXT, is_read INTEGER
        );
        INSERT INTO qd_strategies_trading VALUES (100, 1), (200, 2);
        INSERT INTO qd_strategy_notifications VALUES
            (10, 1, NULL, 'indicator_signal', 0),
            (11, 1, NULL, 'trade', 0),
            (12, 1, NULL, 'indicator_signal', 1),
            (13, NULL, 100, 'indicator_signal', 0),
            (14, 2, NULL, 'indicator_signal', 0),
            (15, NULL, 200, 'indicator_signal', 0);
    ''')

    @contextmanager
    def connection():
        yield db

    monkeypatch.setattr(routes, 'get_db_connection', connection)
    keys = []

    def cached(key, compute, **kwargs):
        keys.append(key)
        return compute()

    monkeypatch.setattr(routes, 'guarded_cached', cached)
    app = Flask(__name__)

    def fetch(user_id):
        with app.test_request_context():
            g.user_id = user_id
            return inspect.unwrap(routes.get_unread_notification_count)().get_json()['data']

    yield fetch, db, keys
    db.close()


def test_notification_sound_cursor_is_user_scoped_and_ignores_read_or_other_types(summary):
    fetch, _, keys = summary
    assert fetch(1) == {'unread': 3, 'latest_indicator_signal_id': 13}
    assert fetch(2) == {'unread': 2, 'latest_indicator_signal_id': 15}
    assert fetch(3) == {'unread': 0, 'latest_indicator_signal_id': 0}
    assert len(set(keys)) == 3


def test_notification_sound_cursor_advances_when_unread_count_does_not(summary):
    fetch, db, _ = summary
    before = fetch(1)
    db.execute('UPDATE qd_strategy_notifications SET is_read = 1 WHERE id = 13')
    db.execute("INSERT INTO qd_strategy_notifications VALUES (16, 1, NULL, 'indicator_signal', 0)")
    after = fetch(1)
    assert after['unread'] == before['unread']
    assert after['latest_indicator_signal_id'] == 16


def test_no_indicator_cursor_when_only_other_unread_notifications_remain(summary):
    fetch, db, _ = summary
    db.execute("UPDATE qd_strategy_notifications SET is_read = 1 WHERE signal_type = 'indicator_signal'")
    assert fetch(1) == {'unread': 1, 'latest_indicator_signal_id': 0}

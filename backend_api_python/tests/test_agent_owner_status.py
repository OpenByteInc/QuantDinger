"""Exercise the real token lookup against an isolated SQL database."""

import sqlite3
from contextlib import contextmanager
from unittest.mock import Mock

import pytest
from flask import Flask, g, jsonify

from app.utils import agent_auth


@pytest.fixture
def token_store(monkeypatch):
    connection = sqlite3.connect(":memory:")
    connection.row_factory = sqlite3.Row
    connection.executescript("""
        CREATE TABLE qd_users (id INTEGER PRIMARY KEY, role TEXT, status TEXT);
        CREATE TABLE qd_agent_tokens (
            id INTEGER PRIMARY KEY, user_id INTEGER, token_hash TEXT, name TEXT,
            scopes TEXT, markets TEXT, instruments TEXT, paper_only INTEGER,
            rate_limit_per_min INTEGER, max_order_notional REAL,
            max_daily_notional REAL, status TEXT, expires_at TEXT
        );
        INSERT INTO qd_users VALUES (7, 'user', 'active');
    """)
    raw_token = agent_auth.TOKEN_PREFIX + "isolated-owner-status-test"
    connection.execute(
        "INSERT INTO qd_agent_tokens VALUES (1, 7, ?, 'test', ?, '*', '*', 1, 60, 0, 0, 'active', NULL)",
        (agent_auth._hash_token(raw_token), ",".join(sorted(agent_auth.ALL_SCOPES))),
    )

    class Cursor:
        def __init__(self):
            self.cursor = connection.cursor()

        def execute(self, sql, params):
            self.cursor.execute(sql.replace("%s", "?"), params)

        def fetchone(self):
            row = self.cursor.fetchone()
            return dict(row) if row else None

        def close(self):
            self.cursor.close()

    class Database:
        def cursor(self):
            return Cursor()

    @contextmanager
    def get_db():
        yield Database()

    monkeypatch.setattr(agent_auth, "get_db_connection", get_db)
    monkeypatch.setattr(agent_auth, "_ensure_schema", lambda: None)
    monkeypatch.setattr(agent_auth, "_audit", lambda *args: None)
    monkeypatch.setattr(agent_auth, "_touch_token_last_used", lambda *args: None)
    rate = Mock(return_value={"allowed": True})
    reserve = Mock(return_value=("new", None))
    monkeypatch.setattr(agent_auth, "_check_rate_limit", rate)
    monkeypatch.setattr(agent_auth, "_reserve_idempotency", reserve)
    monkeypatch.setattr(agent_auth, "_complete_idempotency", lambda *args: None)
    application = Flask(__name__)
    executed = Mock()

    def handler():
        executed()
        return jsonify({"user_id": g.agent_user_id})

    for scope in agent_auth.ALL_SCOPES:
        application.add_url_rule(
            "/" + scope, scope, agent_auth.agent_required(scope)(handler), methods=["GET", "POST"],
        )
    headers = {"Authorization": "Bearer " + raw_token, "Idempotency-Key": "previous-result"}
    yield connection, application.test_client(), headers, executed, rate, reserve
    connection.close()


@pytest.mark.parametrize("scope", sorted(agent_auth.ALL_SCOPES))
@pytest.mark.parametrize("status", ["disabled", "pending", None, "deleted"])
@pytest.mark.parametrize("method", ["GET", "POST"])
def test_inactive_owner_cannot_use_active_token_or_replay_results(token_store, scope, status, method):
    database, client, headers, executed, rate, reserve = token_store
    if status == "deleted":
        database.execute("DELETE FROM qd_users WHERE id = 7")
    else:
        database.execute("UPDATE qd_users SET status = ? WHERE id = 7", (status,))
    response = client.open("/" + scope, method=method, headers=headers)
    assert response.status_code == 401
    executed.assert_not_called()
    rate.assert_not_called()
    reserve.assert_not_called()
    assert database.execute("SELECT status FROM qd_agent_tokens").fetchone()[0] == "active"


@pytest.mark.parametrize("scope", sorted(agent_auth.ALL_SCOPES))
def test_owner_status_is_rechecked_on_every_request(token_store, scope):
    database, client, headers, executed, _, _ = token_store
    assert client.post("/" + scope, headers=headers).status_code == 200
    database.execute("UPDATE qd_users SET status = 'disabled'")
    assert client.post("/" + scope, headers=headers).status_code == 401
    assert executed.call_count == 1
    database.execute("UPDATE qd_users SET status = 'active'")
    assert client.post("/" + scope, headers=headers).status_code == 200
    assert executed.call_count == 2


def test_revoked_token_stays_revoked_when_owner_is_reenabled(token_store):
    database, client, headers, executed, _, _ = token_store
    database.execute("UPDATE qd_agent_tokens SET status = 'revoked'")
    assert client.get("/R", headers=headers).status_code == 401
    executed.assert_not_called()

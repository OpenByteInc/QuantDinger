"""Exercise duplicate manual commands against isolated PostgreSQL, without a broker."""

import os
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from uuid import uuid4

import pytest
from flask import Flask, g, jsonify, request


@pytest.fixture
def order_app(monkeypatch):
    dsn = os.getenv("QD_TEST_POSTGRES_DSN")
    if not dsn:
        pytest.skip("QD_TEST_POSTGRES_DSN is required")
    import psycopg2
    from psycopg2 import sql
    from psycopg2.pool import ThreadedConnectionPool
    from app.utils import db_postgres as pg
    from app.utils.manual_order_idempotency import manual_order_idempotency

    schema = "qd_manual_" + uuid4().hex
    admin = psycopg2.connect(dsn)
    admin.autocommit = True
    ddl = (Path(__file__).parents[2] / "migrations/init.sql").read_text()
    start = ddl.index("CREATE TABLE IF NOT EXISTS qd_manual_order_requests")
    ddl = ddl[start:ddl.index(";", start) + 1]
    with admin.cursor() as cursor:
        cursor.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
        cursor.execute(sql.SQL("SET search_path TO {}").format(sql.Identifier(schema)))
        cursor.execute(ddl)
    pool = ThreadedConnectionPool(1, 16, dsn, options=f"-c search_path={schema}")
    monkeypatch.setattr(pg, "_get_connection_pool", lambda: pool)
    monkeypatch.setattr(pg, "_acquire_conn_with_wait", lambda p: p.getconn())
    app = Flask(__name__)
    app.config["TESTING"] = True
    state = {"calls": 0, "wait": False, "crash": False}
    entered, release = threading.Event(), threading.Event()
    guard = threading.Lock()

    @app.before_request
    def principal():
        g.user_id = int(request.headers.get("Test-User", "1"))

    @app.post("/order")
    @manual_order_idempotency
    def order():
        with guard:
            state["calls"] += 1
            number = state["calls"]
        entered.set()
        if state["wait"]:
            assert release.wait(5)
        if state["crash"]:
            raise RuntimeError("response lost after submission")
        return jsonify(success=True, order_id=str(number), status="accepted"), 202

    def submit(*, key="test-intent-00000001", user=1, body=None, query=""):
        headers = {"Test-User": str(user)}
        if key is not None:
            headers["Idempotency-Key"] = key
        with app.test_client() as client:
            response = client.post("/order" + query, json=body or {"quantity": 1}, headers=headers)
            return response.status_code, response.get_json()

    try:
        yield submit, state, entered, release
    finally:
        release.set()
        pool.closeall()
        with admin.cursor() as cursor:
            cursor.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema)))
        admin.close()


def test_concurrent_clicks_submit_once_and_replay_same_ack(order_app):
    submit, state, entered, release = order_app
    state["wait"] = True
    with ThreadPoolExecutor(max_workers=9) as executor:
        first = executor.submit(submit)
        assert entered.wait(3)
        duplicates = list(executor.map(lambda _: submit(), range(8)))
        assert all(code == 409 and body["error"] == "manualOrder.pending" for code, body in duplicates)
        assert state["calls"] == 1
        release.set()
        accepted = first.result(timeout=3)
    assert accepted[0] == 202
    assert submit() == accepted
    assert state["calls"] == 1


def test_body_query_and_principal_are_isolated(order_app):
    submit, state, _, _ = order_app
    first = submit(query="?credential_id=13")
    assert first[0] == 202
    assert submit(query="?credential_id=14")[0] == 409
    assert submit(query="?credential_id=13", body={"quantity": 2})[0] == 409
    assert submit(query="?credential_id=13", user=2)[0] == 202
    assert state["calls"] == 2


def test_unknown_outcome_keeps_reservation_without_second_submission(order_app):
    submit, state, _, _ = order_app
    state["crash"] = True
    with pytest.raises(RuntimeError, match="response lost"):
        submit()
    assert submit()[0] == 409
    assert state["calls"] == 1


def test_invalid_key_rejected_and_legacy_clients_still_work(order_app):
    submit, state, _, _ = order_app
    assert submit(key="bad")[0] == 400
    assert state["calls"] == 0
    assert submit(key=None)[0] == 202
    assert submit(key=None)[0] == 202
    assert state["calls"] == 2

"""Size rejection recovery and cross-worker notification arbitration."""

import json
import os
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import replace
from unittest.mock import MagicMock

import pytest

from app.services.pending_orders import live_order_support as support
from app.services.pending_orders.error_classification import (
    exit_retry_rejection_kind, exit_size_rejection_kind, is_forthright_authorization_rejection,
)
from app.services.pending_orders.live_order_support import LiveOrderNotifier
from app.services.strategy_v2 import live_execution


@pytest.mark.parametrize("error,expected", [
    ("Filter failure: MIN_NOTIONAL", "notional"),
    ("Order's notional must be no smaller than 5", "notional"),
    ("Filter failure: LOT_SIZE", ""),
    ("Filter failure: MARKET_LOT_SIZE", ""),
    ("quantity must be a multiple of the board lot size", ""),
    ("Odd-lot orders are not supported", ""),
    ("qty too small", "quantity"),
    ("bad precision", ""),
    ("invalid amount; actual order quantity is 0; minimum notional is about 50", ""),
    ("insufficient balance", ""), ("ReduceOnly order is rejected", ""),
    ("strategyRuntime.noStrategyInventory", ""),
    ("strategyRuntime.spotBalanceUnavailable", ""),
    ("connection timed out", ""), ("invalid api key", ""),
    ("order size too large", ""),
    ("position not found; actual order quantity is 0; min_notional=10", ""),
    ("invalid amount: insufficient balance", ""),
])
def test_size_rejections_do_not_imply_dust(error, expected):
    assert exit_size_rejection_kind(error) == expected


def _notifier(**changes):
    values = {
        "order_id": 101, "strategy_id": 7,
        "order_row": {"user_id": 12, "strategy_run_id": 42, "credential_id": 5},
        "payload": {"symbol": "BTC/USDT", "signal_type": "close_long", "amount": 0.001,
                    "ref_price": 1000, "market_type": "spot", "notification_config": {"email": True}},
        "notifier": MagicMock(notify_signal=MagicMock(return_value={"email": {"ok": True}})),
        "load_notification_config": lambda _: {}, "load_strategy_name": lambda _: "Test strategy",
        "resolved_exchange_id": "binance", "resolved_credential_id": 5,
    }
    values.update(changes)
    return LiveOrderNotifier(**values)


def _mock_db(monkeypatch, result):
    db = MagicMock()
    db.cursor.return_value.fetchone.return_value = result
    monkeypatch.setattr(support, "get_db_connection", lambda: db)
    db.__enter__.return_value = db
    return db


@pytest.mark.parametrize("error", [
    "qty too small", "brokerAccounts.forthright.belowBoardLot",
    "brokerAccounts.forthright.wholeBoardLot", "positionOwnership.noStrategyInventory",
    "create_client_failed:brokerAccounts.forthright.serviceUnavailable",
])
def test_duplicate_failure_does_not_send_any_channel(monkeypatch, error):
    db = _mock_db(monkeypatch, None)
    notice = _notifier()
    notice.notify(status="failed", error=error)
    notice.notifier.notify_signal.assert_not_called()
    query, params = db.cursor.return_value.execute.call_args.args
    assert "ON CONFLICT" in query and "DO NOTHING" in query and "INTERVAL" not in query
    assert params[:2] == (0, 7)
    db.commit.assert_called_once()


@pytest.mark.parametrize("error", ["qty too small", "brokerAccounts.forthright.belowBoardLot", "positionOwnership.noStrategyInventory"])
def test_pending_id_and_price_do_not_change_failure_key(monkeypatch, error):
    db = _mock_db(monkeypatch, {"state_key": "claimed"})
    first = _notifier()
    claim1 = first._claim_exit_failure_notice(error, "")
    second = _notifier(order_id=999, payload={**first.payload, "ref_price": 1005})
    claim2 = second._claim_exit_failure_notice(error, "binance")
    assert claim1[0] == claim2[0] and claim1[1] != claim2[1]
    assert len(claim1[0]) <= 128
    assert db.commit.call_count == 2


@pytest.mark.parametrize("changes", [
    {"payload": {"symbol": "ETH/USDT", "signal_type": "close_long", "amount": 0.001, "market_type": "spot"}},
    {"resolved_exchange_id": "okx"}, {"resolved_credential_id": 6},
    {"order_row": {"user_id": 13, "strategy_run_id": 42}},
    {"payload": {"symbol": "BTC/USDT", "signal_type": "close_short", "amount": 0.001, "market_type": "swap"}},
])
def test_notification_scope_separates_accounts_symbols_and_legs(changes):
    assert _notifier()._exit_notice_scope("") != _notifier(**changes)._exit_notice_scope("")


@pytest.mark.parametrize("error", ["invalid api key", "insufficient balance", "strategyRuntime.noStrategyInventory"])
def test_unrelated_critical_errors_are_not_throttled(monkeypatch, error):
    monkeypatch.setattr(support, "get_db_connection", lambda: pytest.fail("no size failure claim"))
    notice = _notifier()
    notice.notify(status="failed", error=error)
    notice.notifier.notify_signal.assert_called_once()


def test_success_is_sent_and_resets_previous_size_notices(monkeypatch):
    db = _mock_db(monkeypatch, None)
    notice = _notifier()
    notice.notify(status="sent", exchange_id="binance")
    notice.notifier.notify_signal.assert_called_once()
    query, params = db.cursor.return_value.execute.call_args.args
    assert "DELETE FROM strategy_runtime_state" in query
    assert "::bigint <= %s" in query and params[-1] == 101


@pytest.mark.parametrize("signal", ["open_long", "add_long", "reduce_long", "close_long", "close_short"])
def test_success_clears_both_exit_actions_only_for_its_own_leg(monkeypatch, signal):
    db = _mock_db(monkeypatch, None)
    notice = _notifier()
    notice.payload["signal_type"] = signal
    notice.notify(status="sent", exchange_id="binance")
    query, params = db.cursor.return_value.execute.call_args.args
    side = signal.split("_")[1]
    prefixes = tuple(notice._exit_notice_scope("binance", signal_type=f"{action}_{side}")[1] + "%"
                     for action in ("close", "reduce"))
    assert params == (0, 7, *prefixes, notice.order_id)
    assert "::bigint <= %s" in query
    opposite = "short" if side == "long" else "long"
    assert notice._exit_notice_scope("binance", signal_type=f"close_{opposite}")[1] + "%" not in params
    other_account = _notifier(resolved_credential_id=6)
    assert other_account._exit_notice_scope("binance", signal_type=f"close_{side}")[1] + "%" not in params


@pytest.mark.parametrize("raises", [False, True])
def test_failed_delivery_releases_only_its_own_claim(monkeypatch, raises):
    db = _mock_db(monkeypatch, {"state_key": "claimed"})
    notice = _notifier()
    notice.notifier.notify_signal.return_value = {"email": {"ok": False}}
    if raises:
        notice.notifier.notify_signal.side_effect = RuntimeError("delivery failed")
    notice.notify(status="failed", error="qty too small")
    first, last = db.cursor.return_value.execute.call_args_list
    token = json.loads(first.args[1][3])["claim"]
    assert "state_json->>'claim' = %s" in last.args[0]
    assert last.args[1][-1] == token


def test_database_failure_does_not_hide_alert(monkeypatch):
    def unavailable():
        raise RuntimeError("test database unavailable")
    monkeypatch.setattr(support, "get_db_connection", unavailable)
    notice = _notifier()
    notice.notify(status="failed", error="qty too small")
    notice.notifier.notify_signal.assert_called_once()


@pytest.mark.integration
def test_postgres_notification_claim_concurrency_without_expiry(monkeypatch):
    """Optional isolated database test; never accepts an application database."""
    dsn = os.getenv("QD_EXIT_NOTICE_TEST_DSN", "")
    if not dsn:
        pytest.skip("set QD_EXIT_NOTICE_TEST_DSN to a disposable local test database")
    import psycopg2
    from psycopg2.extras import RealDictCursor
    from psycopg2.extensions import parse_dsn

    config = parse_dsn(dsn)
    assert config.get("host") in {"127.0.0.1", "localhost"}
    assert config.get("dbname") == "quantdinger_exit_notice_test"
    schema = "exit_notice_test_" + uuid.uuid4().hex

    @contextmanager
    def connection():
        conn = psycopg2.connect(dsn, options=f"-c search_path={schema}", cursor_factory=RealDictCursor)
        try:
            yield conn
        finally:
            conn.close()

    admin = psycopg2.connect(dsn)
    admin.autocommit = True
    try:
        with admin.cursor() as cur:
            cur.execute(f"CREATE SCHEMA {schema}")
            cur.execute(f"""CREATE TABLE {schema}.strategy_runtime_state (
                strategy_run_id INTEGER NOT NULL, strategy_id INTEGER NOT NULL,
                state_key VARCHAR(128) NOT NULL, state_json JSONB NOT NULL,
                version BIGINT NOT NULL DEFAULT 1, updated_at TIMESTAMP NOT NULL DEFAULT NOW(),
                UNIQUE(strategy_run_id, strategy_id, state_key))""")
        monkeypatch.setattr(support, "get_db_connection", connection)
        sender = MagicMock(notify_signal=MagicMock(return_value={"email": {"ok": True}}))

        def send(index):
            _notifier(order_id=index, notifier=sender).notify(status="failed", error="qty too small")

        with ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(send, range(100, 124)))
        assert sender.notify_signal.call_count == 1
        send(125)
        assert sender.notify_signal.call_count == 1
        with connection() as conn:
            with conn.cursor() as cur:
                cur.execute("UPDATE strategy_runtime_state SET updated_at = NOW() - INTERVAL '30 days'")
            conn.commit()
        send(126)
        assert sender.notify_signal.call_count == 1
        _notifier(order_id=127, notifier=sender).notify(status="sent", exchange_id="binance")
        send(128)
        assert sender.notify_signal.call_count == 3
        _notifier(strategy_id=8, notifier=sender).notify(status="failed", error="qty too small")
        _notifier(order_row={"user_id": 12, "strategy_run_id": 43}, notifier=sender).notify(
            status="failed", error="qty too small")
        assert sender.notify_signal.call_count == 4
        with connection() as conn:
            with conn.cursor() as cur:
                cur.execute("""CREATE TABLE pending_orders (
                    id SERIAL PRIMARY KEY, user_id INTEGER, strategy_id INTEGER,
                    symbol TEXT, market_type TEXT, execution_mode TEXT, signal_type TEXT,
                    exchange_id TEXT, credential_id INTEGER, status TEXT, amount NUMERIC,
                    filled NUMERIC, last_error TEXT, payload_json TEXT,
                    updated_at TIMESTAMP NOT NULL DEFAULT NOW())""")
                cur.execute("""INSERT INTO pending_orders VALUES
                    (1, 12, 7, 'META', 'spot', 'live', 'close_long', 'alpaca', 5,
                     'failed', 0.00000001, 0, 'qty too small', %s, NOW())""",
                            (json.dumps({"amount": 0.00000001}),))
            conn.commit()
        monkeypatch.setattr(live_execution, "get_db_connection", connection)
        request = live_execution.LiveOrderRequest(
            user_id=12, strategy_id=7, strategy_run_id=99, symbol="META", market_type="spot",
            execution_mode="live", action="close_long", exchange_id="alpaca", credential_id=5,
            quantity=0.00000001, reference_price=500, signal_timestamp=999999999,
        )
        for _ in range(20):
            # A fresh gateway models an evaluator restart; no in-memory latch.
            assert live_execution.StrategyV2OrderGateway()._exit_size_retry_deferred(request)
        for changes in ({"credential_id": 6}, {"exchange_id": "ibkr"}, {"user_id": 13},
                        {"strategy_id": 8}, {"symbol": "AAPL"}, {"quantity": 1}):
            assert not live_execution.StrategyV2OrderGateway()._exit_size_retry_deferred(replace(request, **changes))
    finally:
        with admin.cursor() as cur:
            cur.execute(f"DROP SCHEMA IF EXISTS {schema} CASCADE")
        admin.close()


@pytest.mark.parametrize("error,expected", [
    ("brokerAccounts.forthright.belowBoardLot", "board_lot"),
    ("brokerAccounts.forthright.wholeBoardLot", "board_lot"),
    ("forthright_exception:brokerAccounts.forthright.belowBoardLot", "board_lot"),
    ("forthright_order_failed:brokerAccounts.forthright.wholeBoardLot", "board_lot"),
    ("positionOwnership.noStrategyInventory", "inventory"),
    ("brokerAccounts.forthright.lotUnavailable", ""),
    ("positionOwnership.snapshotUnavailable", ""),
    ("qty too small", "quantity"),
    ("create_client_failed:brokerAccounts.forthright.serviceUnavailable", "client_unavailable"),
    ("create_client_failed:read timed out", "client_unavailable"),
    ("create_client_failed:HTTP 503", "client_unavailable"),
    ("create_client_failed:invalid api key", ""),
    ("brokerAccounts.forthright.serviceUnavailable", ""),
    ("forthright_order_exception:read timed out", ""),
    ("brokerAccounts.forthright.executionUnknown", ""),
])
def test_broker_caps_are_distinct_from_permanent_dust(error, expected):
    assert exit_retry_rejection_kind(error) == expected


def test_first_broker_failure_is_delivered_and_repeated_failures_are_suppressed(monkeypatch):
    db = _mock_db(monkeypatch, None)
    db.cursor.return_value.fetchone.side_effect = [{"state_key": "claimed"}] + [None] * 39
    sender = MagicMock(notify_signal=MagicMock(return_value={"email": {"ok": True}}))
    for order_id in range(270645, 270685):
        _notifier(order_id=order_id, notifier=sender, resolved_exchange_id="forthright",
                  payload={"symbol": "06808.HK", "signal_type": "close_long", "amount": 7500,
                           "notification_config": {"email": True}}).notify(
            status="failed", error="brokerAccounts.forthright.belowBoardLot",
        )
    assert sender.notify_signal.call_count == 1


@pytest.mark.parametrize("authorization", [False, True])
def test_service_outage_sends_once_for_98_orders_and_alerts_again_after_recovery(monkeypatch, authorization):
    db = _mock_db(monkeypatch, None)
    claims = {}
    cursor = db.cursor.return_value

    def execute(query, params):
        cursor.fetchone.return_value = None
        if "INSERT INTO strategy_runtime_state" in query:
            scope = tuple(params[:3])
            if scope not in claims:
                claims[scope] = json.loads(params[3])
                cursor.fetchone.return_value = {"state_key": params[2]}
        elif "DELETE FROM strategy_runtime_state" in query:
            for scope, value in list(claims.items()):
                if (scope[:2] == tuple(params[:2])
                        and any(scope[2].startswith(prefix[:-1]) for prefix in params[2:-1])
                        and value["order_id"] <= params[-1]):
                    del claims[scope]

    cursor.execute.side_effect = execute
    sender = MagicMock(notify_signal=MagicMock(return_value={"email": {"ok": True}}))

    def notice(order_id, **changes):
        return _notifier(
            order_id=order_id, strategy_id=1373, notifier=sender,
            order_row={"user_id": 12, "strategy_run_id": order_id, "credential_id": 1177},
            resolved_exchange_id="forthright", resolved_credential_id=1177,
            payload={"symbol": "CPRT", "signal_type": "close_long", "amount": 52.0276,
                     "market_type": "spot", "notification_config": {"email": True}, **changes},
        )

    error = "create_client_failed:brokerAccounts.forthright.serviceUnavailable"
    if authorization:
        error = "forthright_exception:brokerAccounts.forthright.secondAuthRequired"
    for order_id in range(302014, 302112):
        changes = ({"symbol": "ROST" if order_id % 2 else "CPRT",
                    "signal_type": "open_long" if order_id % 2 else "close_long"} if authorization else {})
        notice(order_id, amount=52.0276 + (order_id % 2), **changes).notify(status="failed", error=error)
    assert sender.notify_signal.call_count == 1
    assert len(claims) == 1
    notice(302112, signal_type="reduce_long").notify(status="sent")
    assert sender.notify_signal.call_count == 2
    assert not claims
    notice(302113).notify(status="failed", error=error)
    assert sender.notify_signal.call_count == 3
    notice(302114).notify(status="failed", error=error)
    assert sender.notify_signal.call_count == 3


@pytest.mark.parametrize("prefix", ["", "forthright_exception:", "forthright_order_failed:", "create_client_failed:"])
@pytest.mark.parametrize("reason", ["secondAuthRequired", "unlockRequired"])
def test_auth_failure_recognizes_raw_and_persisted_worker_errors(prefix, reason):
    assert is_forthright_authorization_rejection(prefix + "brokerAccounts.forthright." + reason)


@pytest.mark.parametrize("error", [
    "brokerAccounts.forthright.executionUnknown", "forthright_exception:read timed out",
    "brokerAccounts.forthright.serviceUnavailable", "invalid api key", "insufficient balance",
    "brokerAccounts.forthright.secondAuthRequired: execution status unknown",
])
def test_auth_gate_does_not_swallow_unknown_or_unrelated_errors(error):
    assert not is_forthright_authorization_rejection(error)


def test_auth_notice_scope_keeps_tenants_credentials_and_strategies_separate(monkeypatch):
    _mock_db(monkeypatch, {"state_key": "claimed"})
    first = _notifier(resolved_exchange_id="forthright")
    reason = "brokerAccounts.forthright.secondAuthRequired"
    first_key = first._claim_exit_failure_notice(reason, "")[0]
    same = replace(first, order_id=999, payload={**first.payload, "symbol": "ROST", "signal_type": "open_short", "amount": 7.804})
    assert same._claim_exit_failure_notice("forthright_exception:" + reason, "")[0] == first_key
    for other in [replace(first, resolved_credential_id=6),
                  replace(first, order_row={**first.order_row, "user_id": 13})]:
        assert other._claim_exit_failure_notice(reason, "")[0] != first_key


def test_unrelated_success_does_not_clear_authorization_claim(monkeypatch):
    db = _mock_db(monkeypatch, None)
    first = _notifier(resolved_exchange_id="forthright")
    first.notify(status="sent")
    query, params = db.cursor.return_value.execute.call_args.args
    assert first._authorization_notice_prefix("") + "%" in params
    assert "::bigint <= %s" in query and params[-1] == first.order_id
    other = replace(first, resolved_credential_id=6)
    assert other._authorization_notice_prefix("") + "%" not in params

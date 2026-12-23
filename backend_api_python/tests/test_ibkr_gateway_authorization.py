"""Gateway authorization tests never connect to a broker or submit real orders."""

from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from flask import Flask, g

from app.services.ibkr_trading import client as ibkr_module
from app.services.ibkr_trading.client import IBKRClient, IBKRConfig
from app.services.live_trading import factory
from app.services.quick_trade.credentials import create_exchange_client
from app.utils import auth, local_brokers


@pytest.fixture
def owners(monkeypatch):
    from app.services.ibkr_trading.session import close_sessions
    close_sessions()
    users = {1: {"role": "admin", "status": "active"}, 7: {"role": "user", "status": "active"}}
    monkeypatch.setattr(local_brokers, "_get_user_auth_state", lambda uid: users.get(uid))
    monkeypatch.setattr(local_brokers, "is_trading_venue_enabled", lambda venue: True)
    monkeypatch.setattr(factory, "is_trading_venue_enabled", lambda venue: True)
    yield users
    close_sessions()


@pytest.mark.parametrize("uid", [None, 0, -1, True, "1", 7, 99])
def test_gateway_requires_active_admin_owner(owners, uid):
    with pytest.raises(PermissionError):
        local_brokers.require_local_desktop_brokers_allowed(uid)


@pytest.mark.parametrize("state", [{"role": "admin", "status": "disabled"}, {"role": "viewer", "status": "active"}, None])
def test_owner_removal_disable_and_demotion_block_cached_client(owners, monkeypatch, state):
    client = IBKRClient(IBKRConfig(owner_user_id=1))
    sdk = Mock()
    sdk.isConnected.return_value = True
    sdk.positions.return_value = []
    client._ib = sdk
    monkeypatch.setattr(ibkr_module, "_ensure_event_loop", lambda: None)
    assert client.get_positions(raise_on_error=True) == []
    sdk.reset_mock()
    owners[1] = state
    with pytest.raises(PermissionError):
        client.get_positions(raise_on_error=True)
    assert client.place_market_order("AAPL", "buy", 1).success is False
    sdk.positions.assert_not_called()
    sdk.placeOrder.assert_not_called()


@pytest.mark.parametrize("identity", ["user_id", "agent_user_id"])
def test_payload_and_explicit_owner_cannot_override_request_user(owners, monkeypatch, identity):
    client_class = Mock()
    monkeypatch.setattr(factory, "IBKRClient", client_class)
    monkeypatch.setattr(factory, "IBKRConfig", IBKRConfig)
    app = Flask(__name__)
    config = {"exchange_id": "ibkr", "owner_user_id": 1, "user_id": 1, "role": "admin", "ibkr_account": "ADMIN"}
    with app.test_request_context("/", json=config):
        setattr(g, identity, 7)
        with pytest.raises(PermissionError):
            factory.create_client(config, user_id=1)
        with pytest.raises(PermissionError):
            create_exchange_client(config)
    client_class.assert_not_called()


def test_anonymous_request_cannot_supply_background_admin_identity(owners):
    with Flask(__name__).test_request_context("/"):
        assert local_brokers.local_desktop_brokers_allowed(1) is False


def test_gateway_fails_closed_when_owner_database_is_unavailable(monkeypatch):
    from app.utils import db

    monkeypatch.setattr(local_brokers, "is_trading_venue_enabled", lambda venue: True)
    monkeypatch.setattr(db, "get_db_connection", Mock(side_effect=RuntimeError("database unavailable")))
    with pytest.raises(PermissionError):
        local_brokers.require_local_desktop_brokers_allowed(1)


def test_stale_admin_role_in_request_cannot_override_current_owner_role(owners):
    with Flask(__name__).test_request_context("/"):
        g.user_id, g.user_role = 7, "admin"
        assert local_brokers.local_desktop_brokers_allowed() is False


def test_admin_worker_factory_binds_trusted_identity_not_config(owners, monkeypatch):
    client_class = Mock()
    client_class.return_value.connect.return_value = True
    monkeypatch.setattr(factory, "IBKRClient", client_class)
    monkeypatch.setattr(factory, "IBKRConfig", IBKRConfig)
    config = {"exchange_id": "ibkr", "owner_user_id": 7, "user_id": 7}
    create_exchange_client(config, market_type="spot", user_id=1)
    assert client_class.call_args.args[0].owner_user_id == 1
    client_class.reset_mock()
    with pytest.raises(PermissionError):
        create_exchange_client({**config, "owner_user_id": 1}, user_id=7)
    client_class.assert_not_called()


def test_admin_client_cannot_be_reused_by_another_admin(owners, monkeypatch):
    owners[8] = {"role": "admin", "status": "active"}
    client = IBKRClient(IBKRConfig(owner_user_id=1))
    sdk = Mock()
    client._ib = sdk
    with Flask(__name__).test_request_context("/"):
        g.user_id = 8
        with pytest.raises(PermissionError):
            client._ensure_connected()
    sdk.isConnected.assert_not_called()


def test_non_admin_connection_fails_before_sdk_loading(owners, monkeypatch):
    ensure_sdk = Mock()
    monkeypatch.setattr(ibkr_module, "_ensure_ib_insync", ensure_sdk)
    assert IBKRClient(IBKRConfig(owner_user_id=7)).connect() is False
    ensure_sdk.assert_not_called()


def test_active_admin_can_connect_without_network(owners, monkeypatch):
    sdk = Mock()
    sdk.isConnected.return_value = False
    sdk.managedAccounts.return_value = ["DU-TEST"]
    monkeypatch.setattr(ibkr_module, "ib_insync", SimpleNamespace(IB=lambda: sdk))
    monkeypatch.setattr(ibkr_module, "_ensure_event_loop", lambda: None)
    client = IBKRClient(IBKRConfig(owner_user_id=1))
    assert client.connect() is True
    assert client._account == "DU-TEST"
    sdk.connect.assert_called_once()


def test_other_brokers_do_not_require_admin(owners, monkeypatch):
    create_alpaca = Mock(return_value=object())
    monkeypatch.setattr(factory, "create_alpaca_client", create_alpaca)
    factory.create_client({"exchange_id": "alpaca", "api_key": "PKtest", "secret_key": "test"}, user_id=7)
    create_alpaca.assert_called_once()


IBKR_ENDPOINTS = [
    ("GET", "/status"), ("POST", "/connect"), ("POST", "/disconnect"),
    ("GET", "/account"), ("GET", "/positions"), ("GET", "/orders"),
    ("GET", "/fills"), ("POST", "/order"), ("DELETE", "/order/1"), ("GET", "/quote"),
]


@pytest.mark.parametrize("method,path", IBKR_ENDPOINTS)
@pytest.mark.parametrize("role", ["user", "viewer"])
def test_all_ibkr_http_endpoints_deny_non_admins(app, owners, monkeypatch, method, path, role):
    from app.routes import ibkr

    monkeypatch.setattr(ibkr, "is_trading_venue_enabled", lambda venue: True)
    monkeypatch.setattr(auth, "verify_token", lambda token: {"user_id": 7, "_verified_user_role": role})
    sessions = Mock()
    client_class = Mock()
    monkeypatch.setattr(ibkr, "_sessions", sessions)
    monkeypatch.setattr(ibkr, "IBKRClient", client_class)
    response = app.test_client().open("/api/ibkr" + path, method=method, headers={"Authorization": "Bearer test"}, json={})
    assert response.status_code == 403
    assert sessions.mock_calls == []
    client_class.assert_not_called()


@pytest.mark.parametrize("endpoint", ["create", "test"])
def test_credentials_cannot_create_or_probe_shared_gateway(app, owners, monkeypatch, endpoint):
    from app.routes import credentials

    monkeypatch.setattr(auth, "verify_token", lambda token: {"user_id": 7, "_verified_user_role": "user"})
    create = Mock()
    monkeypatch.setattr(credentials, "create_client", create)
    response = app.test_client().post(
        "/api/credentials/" + endpoint,
        headers={"Authorization": "Bearer test"},
        json={"exchange_id": "ibkr", "name": "shared", "ibkr_host": "127.0.0.1", "ibkr_account": "ADMIN"},
    )
    assert response.status_code == 403
    create.assert_not_called()


def test_admin_http_connection_binds_authenticated_owner(app, owners, monkeypatch):
    from app.routes import ibkr

    monkeypatch.setattr(ibkr, "is_trading_venue_enabled", lambda venue: True)
    monkeypatch.setattr(auth, "verify_token", lambda token: {"user_id": 1, "_verified_user_role": "admin"})
    client_class = Mock()
    client_class.return_value.connect.return_value = True
    client_class.return_value.get_connection_status.return_value = {"connected": True}
    monkeypatch.setattr(ibkr, "IBKRClient", client_class)
    monkeypatch.setattr(ibkr, "_sessions", Mock())
    response = app.test_client().post(
        "/api/ibkr/connect", headers={"Authorization": "Bearer test"}, json={"owner_user_id": 7},
    )
    assert response.status_code == 200
    assert client_class.call_args.args[0].owner_user_id == 1


@pytest.mark.parametrize("owner_id", [0, 7])
def test_existing_non_admin_strategy_order_is_blocked_in_worker(owners, monkeypatch, owner_id):
    from app.services import pending_order_worker as worker_module

    context = SimpleNamespace(
        strategy_id=9, signal_type="open_long", symbol="AAPL", amount=1,
        cfg={}, exchange_config={"exchange_id": "ibkr", "owner_user_id": 1},
        safe_exchange_config={}, exchange_id="ibkr", market_category="USStock",
        market_type="spot", strategy_user_id=owner_id,
    )
    monkeypatch.setattr(worker_module, "build_live_order_context", lambda **kwargs: context)
    monkeypatch.setattr(worker_module, "equity_order_session_error", lambda *args, **kwargs: None)
    client_class = Mock()
    monkeypatch.setattr(factory, "IBKRClient", client_class)
    worker = object.__new__(worker_module.PendingOrderWorker)
    worker._mark_failed = Mock()
    worker._live_order_notifier = Mock(return_value=SimpleNamespace(notify=Mock()))
    worker._execute_live_order(order_id=4, order_row={"user_id": 1}, payload={"user_id": 1})
    assert "create_client_failed:" in worker._mark_failed.call_args.kwargs["error"]
    client_class.assert_not_called()


@pytest.mark.parametrize("owner_id,allowed", [(1, True), (7, False)])
def test_background_account_snapshot_preserves_owner(owners, monkeypatch, owner_id, allowed):
    from app.services.live_trading import account_snapshot

    monkeypatch.setattr(account_snapshot, "resolve_exchange_config", lambda *args, **kwargs: {"exchange_id": "ibkr"})
    client_class = Mock(spec=IBKRClient)
    client_class.return_value.connect.return_value = True
    client_class.return_value.is_futures = False
    client_class.return_value.get_positions.return_value = []
    client_class.return_value.get_open_orders.return_value = []
    monkeypatch.setattr(factory, "IBKRClient", client_class)
    monkeypatch.setattr(factory, "IBKRConfig", IBKRConfig)
    snapshot = account_snapshot.fetch_account_snapshot(user_id=owner_id, credential_id=42)
    if allowed:
        assert client_class.call_args.args[0].owner_user_id == owner_id
        assert not snapshot.get("warnings")
    else:
        client_class.assert_not_called()
        assert "brokerAccounts.snapshotConnectionFailed" in snapshot["warnings"]


@pytest.mark.parametrize("owner_id", [0, 7])
def test_execution_stream_cannot_open_gateway_for_non_admin(owners, monkeypatch, owner_id):
    from app.services.execution_streams.adapters import IBKRExecutionAdapter

    client_class = Mock()
    monkeypatch.setattr(factory, "IBKRClient", client_class)
    events, states = Mock(), Mock()
    adapter = IBKRExecutionAdapter(
        credential_id=42, user_id=owner_id, config={"owner_user_id": 1}, on_event=events, on_state=states,
    )
    adapter._run()
    client_class.assert_not_called()
    events.assert_not_called()
    assert any(call.args[0] == "error" for call in states.call_args_list)


def test_execution_stream_rechecks_disabled_owner_and_disconnects(owners, monkeypatch):
    from app.services.execution_streams import adapters

    class Event:
        def __iadd__(self, callback):
            return self

    sdk = SimpleNamespace(
        execDetailsEvent=Event(), commissionReportEvent=Event(),
        sleep=lambda delay: owners[1].update(status="disabled"),
    )
    client = SimpleNamespace(_ib=sdk, connected=True, disconnect=Mock())
    create = Mock(return_value=client)
    monkeypatch.setattr(factory, "create_ibkr_client", create)
    ticks = iter([0.0, 6.0])
    monkeypatch.setattr(adapters, "time", SimpleNamespace(monotonic=lambda: next(ticks)))
    adapter = adapters.IBKRExecutionAdapter(
        credential_id=42, user_id=1, config={}, on_event=Mock(), on_state=Mock(),
    )
    adapter._run()
    assert create.call_args.kwargs == {"user_id": 1, "shared_session": False}
    assert adapter._stop.is_set()
    client.disconnect.assert_called_once()


def test_disabled_stream_callbacks_drop_execution_and_commission(owners):
    from app.services.execution_streams.adapters import IBKRExecutionAdapter

    events = Mock()
    adapter = IBKRExecutionAdapter(credential_id=42, user_id=1, config={}, on_event=events, on_state=Mock())
    execution = SimpleNamespace(orderId=1, permId=1, orderRef="qd-test", execId="test-fill",
                                side="BOT", price=100, shares=1, cumQty=1, time=None)
    fill = SimpleNamespace(execution=execution, contract=SimpleNamespace(symbol="AAPL"))
    adapter._on_exec_details(None, fill)
    assert events.call_count == 1
    owners[1]["status"] = "disabled"
    adapter._on_exec_details(None, fill)
    adapter._on_commission(None, fill, SimpleNamespace(execId="test-fill", commission=1, currency="USD"))
    assert events.call_count == 1
    assert adapter._stop.is_set()

import json
from contextlib import contextmanager
from dataclasses import asdict, replace
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from app.services.openapi_brokers import forthright, forthright_authorization as auth
from app.services.openapi_brokers.base import BrokerApiError


@pytest.fixture
def client(monkeypatch):
    key = Ed25519PrivateKey.from_private_bytes(bytes(range(32)))
    pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                            serialization.NoEncryption()).decode()
    monkeypatch.setattr(forthright._RequestPacer, "wait", lambda self, **kwargs: None)
    return forthright.ForthrightClient(forthright.ForthrightConfig("OPA_test", "account-test", pem, "test-only"))


@pytest.fixture
def storage(client, monkeypatch):
    state = {"config": asdict(client.config), "writes": 0}
    class Cursor:
        def execute(self, sql, params):
            self.owner = params[-3:]
            assert "user_id = %s" in sql and "exchange_id = %s" in sql
            if sql.startswith("UPDATE"):
                assert self.owner == (18, 101, "forthright")
                state["config"] = json.loads(params[0])
                state["writes"] += 1
        def fetchone(self):
            if self.owner == (18, 101, "forthright"):
                return {"encrypted_config": json.dumps(state["config"])}
        def close(self): pass
    @contextmanager
    def connection():
        yield SimpleNamespace(cursor=Cursor, commit=lambda: None)
    monkeypatch.setattr(auth, "get_db_connection", connection)
    monkeypatch.setattr(auth, "encrypt_credential_blob", lambda value: value)
    monkeypatch.setattr(auth, "decrypt_credential_blob", lambda value: value)
    auth.bind_authorization_observer(client, user_id=101, credential_id=18)
    return state


def responses(client, *statuses):
    client.session.post = Mock(side_effect=[SimpleNamespace(
        ok=True, status_code=200, json=lambda status=status: {"status": status, "data": {}},
    ) for status in statuses])


@pytest.mark.parametrize("info,code,expected", [
    ("Please enter your password again", "passwordRejected", "unknown"),
    ("SMS verification failed", "smsRejected", "needs_sms"),
    ("Your account is locked", "unlockLimited", "unknown"),
])
def test_unlock_errors_clear_stale_state_without_exposing_inputs(client, storage, info, code, expected):
    storage["config"]["trade_authorization"] = {"state": "needs_sms"}
    client.session.post = Mock(return_value=SimpleNamespace(
        ok=True, status_code=200, json=lambda: {"status": 10000, "info": info + " ephemeral-test"},
    ))
    with pytest.raises(BrokerApiError, match=code) as exc:
        if code == "smsRejected":
            client.unlock("4521")
        else:
            client.unlock(trade_password="ephemeral-test")
    assert "ephemeral-test" not in str(exc.value) + json.dumps(storage)
    assert storage["config"]["trade_authorization"]["state"] == expected
    assert client.session.post.call_count == 1


def test_unlock_endpoint_separates_challenge_steps_and_rejects_ambiguous_inputs(app, client, storage, monkeypatch):
    from inspect import unwrap

    from flask import g
    from app.routes import openapi_brokers as routes

    monkeypatch.setattr(routes, "_broker_id", lambda name: name)
    monkeypatch.setattr(routes, "_connected_client", lambda broker: (client, None))
    responses(client, 10003, 0)

    def submit(body):
        with app.test_request_context("/api/forthright/unlock", method="POST", json=body):
            g.user_id = 101
            result = unwrap(routes.forthright_unlock)()
            return (result[0] if isinstance(result, tuple) else result).get_json()

    assert not submit({"tradePassword": "temporary"})["success"]
    assert not submit({"credential_id": 18, "tradePassword": "temporary", "smsCode": "1234"})["success"]
    assert not submit({"credential_id": 18, "smsCode": "  "})["success"]
    assert not client.session.post.called
    challenge = submit({"credential_id": 18, "tradePassword": "temporary", "smsCode": ""})
    assert challenge["error"] == "brokerAccounts.forthright.secondAuthRequired"
    assert storage["config"]["trade_authorization"]["state"] == "needs_sms"
    verified = submit({"credential_id": 18, "smsCode": "1234"})
    assert verified["data"]["unlocked"] is True
    assert "temporary" not in json.dumps([challenge, verified, storage])
    assert client.session.post.call_count == 2


def test_explicit_unlock_is_transient_and_verification_never_sends_an_order(client, storage):
    responses(client, 10003, 0)
    with pytest.raises(BrokerApiError, match="secondAuthRequired"):
        client.unlock(trade_password="ephemeral-test")
    assert client.unlock("4521")
    calls = client.session.post.call_args_list
    assert [call.args[0].split("/")[-1] for call in calls] == ["unlock", "second_auth"]
    assert json.loads(calls[0].kwargs["data"])["password"] == "ephemeral-test"
    assert "password" not in json.loads(calls[1].kwargs["data"])
    assert storage["config"]["trade_authorization"]["state"] == "verified"
    assert storage["config"]["trade_password"] == client.config.trade_password == "test-only"


def test_saved_update_survives_new_worker_and_one_explicit_unlock_challenge(client, storage, monkeypatch, app):
    from inspect import unwrap
    from flask import g
    from app.routes import openapi_brokers as routes

    monkeypatch.setattr(routes, "_broker_id", lambda name: name)
    monkeypatch.setattr(routes, "_connected_client", lambda broker: (client, None))
    verifier = forthright.ForthrightClient(client.config)
    monkeypatch.setattr(auth, "ForthrightClient", lambda config: verifier)
    responses(verifier, 0)
    data = {"credential_id": 18, "tradePassword": "updated-test-only", "saveTradePassword": True}
    with app.test_request_context("/api/forthright/unlock", method="POST", json=data):
        g.user_id = 101
        response = unwrap(routes.forthright_unlock)().get_json()
        assert response["data"]["unlocked"] and "updated-test-only" not in json.dumps(response)
        monkeypatch.setattr(routes._sessions["forthright"], "get", lambda cid: client)
        assert routes._cached_client("forthright", 18, storage["config"]) is None
    assert verifier.session.post.call_count == 1
    saved = storage["config"]
    assert saved["trade_password"] == "updated-test-only"
    worker = forthright.ForthrightClient(replace(client.config, trade_password=saved["trade_password"]))
    auth.bind_authorization_observer(worker, user_id=101, credential_id=18)
    responses(worker, 10005, 0, 0)
    worker._trade("place_order", external_serial_no="same-intent")
    calls = worker.session.post.call_args_list
    assert [call.args[0].split("/")[-1] for call in calls] == ["place_order", "unlock", "place_order"]
    assert calls[0].kwargs["data"] == calls[2].kwargs["data"]
    assert json.loads(calls[1].kwargs["data"])["password"] == "updated-test-only"
    assert saved["trade_authorization"]["state"] == "verified"


@pytest.mark.parametrize("flag,password,sms", [("false", "test", ""), (True, "", ""), (True, "test", "4567")])
def test_update_requires_explicit_boolean_and_password_only(app, flag, password, sms, monkeypatch):
    from inspect import unwrap
    from flask import g
    from app.routes import openapi_brokers as routes

    connect = Mock()
    monkeypatch.setattr(routes, "_connected_client", connect)
    data = {"credential_id": 18, "tradePassword": password, "saveTradePassword": flag, "smsCode": sms}
    with app.test_request_context("/api/forthright/unlock", method="POST", json=data):
        g.user_id = 101
        assert unwrap(routes.forthright_unlock)()[1] == 400
    connect.assert_not_called()


@pytest.mark.parametrize("code", ["passwordRejected", "unlockLimited", "serviceUnavailable", "secondAuthRequired"])
def test_save_password_only_after_broker_verification(client, storage, monkeypatch, code):
    verifier = Mock()
    verifier.unlock.side_effect = BrokerApiError("brokerAccounts.forthright." + code)
    monkeypatch.setattr(auth, "ForthrightClient", lambda config: verifier)
    with pytest.raises(BrokerApiError, match=code):
        auth.unlock_and_save_password(client, "candidate", user_id=101, credential_id=18)
    if code == "secondAuthRequired":
        assert storage["config"]["trade_password"] == "candidate"
        assert auth.authorization_block_reason(user_id=101, credential_id=18).endswith("secondAuthRequired")
    else:
        assert storage["config"]["trade_password"] == "test-only"
    verifier.unlock.assert_called_once_with(trade_password="candidate")


def test_password_change_cannot_overwrite_new_authorization_or_another_account(client, storage, monkeypatch):
    monkeypatch.setattr(auth, "ForthrightClient", Mock())
    storage["config"]["trade_authorization"] = {
        "state": "needs_sms", "checked_at": (datetime.now(timezone.utc) + timedelta(seconds=1)).isoformat(),
    }
    for cid in (18, 19):
        with pytest.raises(ValueError, match="accountUnavailable"):
            auth.unlock_and_save_password(client, "other", user_id=101, credential_id=cid)
    assert storage["writes"] == 0
    assert "ephemeral-test" not in json.dumps(storage)


@pytest.mark.parametrize("account_type", ["securities", "futures"])
def test_broker_rejection_invalidates_saved_verification_without_resubmission(client, storage, account_type):
    client.config = replace(client.config, account_type=account_type)
    storage["config"]["account_type"] = account_type
    storage["config"]["trade_authorization"] = {"state": "verified"}
    responses(client, 10003)
    with pytest.raises(BrokerApiError, match="secondAuthRequired"):
        client._trade("place_order")
    assert storage["config"]["trade_authorization"]["state"] == "needs_sms"
    assert client.session.post.call_count == 1


def test_existing_unlock_retry_records_sms_requirement_and_does_not_repeat_order(client, storage):
    responses(client, 10005, 10003)
    with pytest.raises(BrokerApiError, match="secondAuthRequired"):
        client._trade("place_order")
    assert storage["config"]["trade_authorization"]["state"] == "needs_sms"
    assert [call.args[0].rsplit("/", 1)[-1] for call in client.session.post.call_args_list] == ["place_order", "unlock"]


def test_account_reads_never_restore_failed_authorization_and_sms_success_does(client, storage):
    storage["config"]["trade_authorization"] = {"state": "needs_sms"}
    responses(client, 0, 0)
    client._post("/stock/trade/fund_total", {})
    assert storage["writes"] == 0
    client.unlock("123456")
    assert storage["config"]["trade_authorization"]["state"] == "verified"
    assert "123456" not in json.dumps(storage)


@pytest.mark.parametrize("owner,credential", [(202, 18), (101, 19), (None, 18)])
def test_other_users_or_credentials_are_not_updated(client, storage, owner, credential):
    with pytest.raises(ValueError, match="accountUnavailable"):
        auth.record_authorization(client, "needs_sms", user_id=owner, credential_id=credential)
    assert storage["writes"] == 0


@pytest.mark.parametrize("field,value", [("account_id", "other"), ("account_type", "futures"),
                                         ("trade_password", "rotated"), ("private_key", "rotated"),
                                         ("gateway_environment", "live")])
def test_stale_client_cannot_update_replaced_credentials(client, storage, field, value):
    storage["config"][field] = value
    with pytest.raises(ValueError, match="accountUnavailable"):
        auth.record_authorization(client, "needs_sms", user_id=101, credential_id=18)
    assert storage["writes"] == 0


@pytest.mark.parametrize("previous,state", [("verified", "needs_sms"), ("needs_sms", "verified")])
def test_late_response_preserves_newer_observation(client, storage, previous, state):
    now = datetime.now(timezone.utc)
    storage["config"]["trade_authorization"] = {"state": previous, "checked_at": now.isoformat()}
    result = auth.record_authorization(client, state, user_id=101, credential_id=18,
                                       started_at=now - timedelta(seconds=1))
    assert result["state"] == previous
    assert storage["writes"] == 0


def test_persistence_failure_does_not_mask_broker_error_or_retry(client):
    client.authorization_observer = Mock(side_effect=RuntimeError("database unavailable"))
    responses(client, 10003)
    with pytest.raises(BrokerApiError, match="secondAuthRequired"):
        client._trade("place_order")
    assert client.session.post.call_count == 1


@pytest.mark.parametrize("id_key", ["credential_id", "credentials_id"])
def test_worker_factory_binds_saved_owner_and_credential(client, monkeypatch, id_key):
    from app.services.live_trading import factory
    monkeypatch.setattr(factory, "is_trading_venue_enabled", lambda _: True)
    monkeypatch.setattr(forthright.ForthrightClient, "connect", lambda self: True)
    record = Mock()
    monkeypatch.setattr(auth, "record_authorization", record)
    worker = factory.create_client({**asdict(client.config), "exchange_id": "forthright", id_key: 18},
                                   market_type="spot", user_id=101)
    worker._observe_authorization("needs_sms", datetime.now(timezone.utc))
    assert record.call_args.kwargs["user_id"] == 101
    assert record.call_args.kwargs["credential_id"] == 18


def test_quick_trade_preserves_resolved_credential_identity(monkeypatch):
    from app.services.quick_trade import credentials
    monkeypatch.setattr(credentials, "load_credential", lambda *args: {"exchange_id": "forthright"})
    config = credentials.build_exchange_config(18, 101, {"credential_id": 99})
    assert config["credential_id"] == 18


@pytest.mark.parametrize("account_type", ["securities", "futures"])
@pytest.mark.parametrize("rejection", [10003, 10005])
def test_authorization_failure_blocks_fresh_workers_until_manual_recovery(client, storage, account_type, rejection):
    client.config = replace(client.config, account_type=account_type)
    storage["config"]["account_type"] = account_type
    responses(client, rejection, rejection)
    with pytest.raises(BrokerApiError):
        client._trade("place_order")
    original_calls = client.session.post.call_count
    # Each new worker reloads the same durable gate; reads do not clear it.
    for _ in range(20):
        worker = forthright.ForthrightClient(client.config)
        auth.bind_authorization_observer(worker, user_id=101, credential_id=18)
        worker._query = Mock(return_value={})
        worker.unlock = Mock()
        with pytest.raises(BrokerApiError):
            worker._trade("place_order")
        worker._query.assert_not_called()
        worker.unlock.assert_not_called()
    assert client.session.post.call_count == original_calls
    responses(client, 0, 0, 0)
    client._query("fund_total")
    assert auth.authorization_block_reason(user_id=101, credential_id=18)
    client.unlock("123456")
    assert auth.authorization_block_reason(user_id=101, credential_id=18) == ""
    client._trade("place_order")
    assert client.session.post.call_count == 3


@pytest.mark.parametrize("field,value", [("account_id", "other"), ("gateway_environment", "live"),
                                         ("private_key", "rotated"), ("account_type", "futures")])
def test_replaced_credentials_cannot_be_used_by_stale_worker(client, storage, field, value):
    storage["config"][field] = value
    client._query = Mock()
    with pytest.raises(ValueError, match="accountUnavailable"):
        client._trade("place_order")
    client._query.assert_not_called()


@pytest.mark.parametrize("owner,credential", [(202, 18), (101, 19)])
def test_authorization_gate_cannot_read_another_account(client, storage, owner, credential):
    with pytest.raises(ValueError, match="accountUnavailable"):
        auth.authorization_block_reason(user_id=owner, credential_id=credential)


def test_no_saved_observation_preserves_initial_unlock_flow(client, storage):
    storage["config"]["trade_authorization"] = {"state": "unknown"}
    responses(client, 10005, 0, 0)
    client._trade("place_order")
    assert storage["config"]["trade_authorization"]["state"] == "verified"
    assert client.session.post.call_count == 3


def test_unavailable_authorization_store_never_sends_a_trade(client, storage, monkeypatch):
    monkeypatch.setattr(auth, "get_db_connection", Mock(side_effect=RuntimeError("database unavailable")))
    client._query = Mock()
    with pytest.raises(RuntimeError, match="database unavailable"):
        client._trade("place_order")
    client._query.assert_not_called()


@pytest.mark.parametrize("state", ["needs_sms", "unknown"])
def test_gate_stops_repeated_intents_across_symbols_actions_and_restarts(client, storage, monkeypatch, state):
    from app.services.strategy_v2 import live_execution
    monkeypatch.setattr(live_execution.StrategyV2OrderGateway, "_failure_circuit_open", lambda *_: False)
    storage["config"]["trade_authorization"] = {"state": state, "checked_at": datetime.now(timezone.utc).isoformat()}
    intents = Mock(side_effect=AssertionError("must not queue while authorization is blocked"))
    monkeypatch.setattr(live_execution, "OrderIntentService", intents)
    for tick in range(100):
        request = live_execution.LiveOrderRequest(
            strategy_id=7 + tick % 2, strategy_run_id=42 + tick, user_id=101,
            symbol=["ROST", "CPRT", "DXCM", "GEHC"][tick % 4],
            action=["close_long", "reduce_long", "add_long", "open_long"][tick % 4],
            quantity=7.804 + tick, reference_price=100 + tick, signal_timestamp=tick,
            market_type="spot", execution_mode="live", exchange_id="forthright", credential_id=18,
        )
        assert live_execution.StrategyV2OrderGateway().submit(request) is None
    intents.assert_not_called()
    responses(client, 0)
    client.unlock("123456")
    monkeypatch.setattr(live_execution.StrategyV2OrderGateway, "_exit_size_retry_deferred", lambda *_: False)
    with pytest.raises(AssertionError, match="must not queue"):
        live_execution.StrategyV2OrderGateway().submit(request)
    intents.assert_called_once()

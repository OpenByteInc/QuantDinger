"""Trading starts use the saved tenant deployment and the ordinary worker lifecycle."""
from unittest.mock import Mock

import pytest

from app.routes.agent_v1 import runtime
from app.utils import agent_auth


URL = "/api/agent/v1/strategies/17/"
HEADERS = {"Authorization": "Bearer qd_agent_TESTTOKEN12345", "Idempotency-Key": "start-1"}
LIVE = {"mode": "live", "confirm_live_trading": True}


@pytest.fixture
def deployment(monkeypatch):
    token = {"id": 17, "user_id": 23, "name": "test", "owner_role": "user", "scopes": "R,T",
             "markets": "USStock", "instruments": "AAPL", "paper_only": False, "status": "active",
             "rate_limit_per_min": 60, "expires_at": None}
    row = {"strategy_type": "StrategyV2", "execution_mode": "live", "status": "stopped",
           "market_category": "USStock", "updated_at": "2026-01-01",
           "trading_config": {"strategy_manifest": {
               "markets": ["USStock"], "universe": {"instruments": [{"market": "USStock", "symbol": "AAPL"}]},
           }}}
    monkeypatch.delenv("AGENT_LIVE_TRADING_ENABLED", raising=False)
    monkeypatch.setenv("LIVE_TRADING_ENABLED", "true")
    monkeypatch.setattr(agent_auth, "_schema_ready", True)
    monkeypatch.setattr(agent_auth, "_lookup_token", lambda _: token)
    monkeypatch.setattr(agent_auth, "_touch_token_last_used", lambda *_: None)
    monkeypatch.setattr(agent_auth, "_audit", lambda *args, **kwargs: None)
    monkeypatch.setattr(agent_auth, "_reserve_idempotency", lambda *_: ("reserved", None))
    monkeypatch.setattr(agent_auth, "_complete_idempotency", lambda *_: None)
    service, executor = Mock(), Mock()
    service.get_strategy.return_value = row
    service.update_strategy_status.return_value = True
    executor.start_strategy.return_value = True
    executor.wait_strategy_running.return_value = True, ""
    monkeypatch.setattr(runtime, "_strategy_service", service)
    monkeypatch.setattr("app.get_trading_executor", lambda: executor)
    return token, row, service, executor


def test_live_start_dispatches_through_worker_by_default(client, deployment):
    _, row, service, executor = deployment
    response = client.post(URL + "start", headers=HEADERS, json=LIVE)
    assert response.status_code == 200
    assert response.get_json()["data"]["status"] == "running"
    service.get_strategy.assert_called_once_with(17, user_id=23)
    service.update_strategy_status.assert_called_once_with(17, "running", user_id=23, expected_deployment=row)
    executor.start_strategy.assert_called_once_with(17)


@pytest.mark.parametrize("switch", ["AGENT_LIVE_TRADING_ENABLED", "LIVE_TRADING_ENABLED"])
def test_off_blocks_live_but_keeps_simulation(client, deployment, monkeypatch, switch):
    token, row, service, executor = deployment
    monkeypatch.setenv(switch, "false")
    assert client.post(URL + "start", headers=HEADERS, json=LIVE).status_code == 403
    service.update_strategy_status.assert_not_called()
    token["paper_only"] = True
    row["execution_mode"] = "signal"
    executor.wait_strategy_running.return_value = True, "strategyV2.startQueued"
    response = client.post(URL + "start", headers=HEADERS, json={"mode": "signal"})
    assert response.status_code == 202
    assert response.get_json()["data"]["status"] == "starting"


@pytest.mark.parametrize("payload,code", [
    ({}, 400), ({"mode": "signal"}, 409), ({"mode": "live"}, 403),
    (dict(LIVE, confirm_live_trading="false"), 403), (dict(LIVE, credentialId=3), 400),
])
def test_start_rejects_mismatches_and_overrides(client, deployment, payload, code):
    _, _, service, executor = deployment
    assert client.post(URL + "start", headers=HEADERS, json=payload).status_code == code
    service.update_strategy_status.assert_not_called()
    executor.start_strategy.assert_not_called()


@pytest.mark.parametrize("restrictions", [
    {"paper_only": True}, {"markets": "Crypto"}, {"instruments": "TSLA"}, {"scopes": "R,W"},
])
def test_start_honors_token_restrictions(client, deployment, restrictions):
    token, _, service, executor = deployment
    token.update(restrictions)
    assert client.post(URL + "start", headers=HEADERS, json=LIVE).status_code == 403
    service.update_strategy_status.assert_not_called()
    executor.start_strategy.assert_not_called()


def test_start_checks_owner_revision_and_worker_failure(client, deployment):
    _, row, service, executor = deployment
    service.get_strategy.return_value = None
    for method, endpoint in ((client.post, "start"), (client.get, "logs")):
        assert method(URL + endpoint, headers=HEADERS, json=LIVE).status_code == 404
    service.get_strategy.return_value = row
    service.update_strategy_status.return_value = False
    assert client.post(URL + "start", headers=HEADERS, json=LIVE).status_code == 409
    executor.start_strategy.assert_not_called()
    service.update_strategy_status.return_value = True
    executor.wait_strategy_running.return_value = False, "internal failure"
    response = client.post(URL + "start", headers=HEADERS, json=LIVE)
    assert response.status_code == 409
    assert "internal failure" not in response.get_json()["message"]
    service.update_strategy_status.assert_called_with(17, "stopped", user_id=23)


def test_strategy_log_redaction():
    assert runtime._log_message("strategyV2.instrumentVenueRequired") == "strategyV2.instrumentVenueRequired"
    for message in ("apiKey: privatevalue", "token=privatevalue", "Bearer privatevalue",
                    "qd_agent_privatevalue", "https://example.org/?id=privatevalue"):
        assert "privatevalue" not in runtime._log_message(message)

"""Regression coverage for Strategy V2 compilation in HTTP request handlers."""

import subprocess
import sys
from unittest.mock import Mock, patch

from flask import Flask
import pytest

from app.routes import script_source_routes as routes
from app.services.script_source import ReservedTemplateError
from app.services.strategy_v2 import contract
from app.utils import auth


SOURCE = """
def initialize(context):
    context.set_universe(["USStock:MSFT"])
    context.subscribe(frequency="1d")
    context.set_warmup(37)

def handle_data(context, data):
    pass
"""


@pytest.fixture
def api(monkeypatch):
    def forbid_parent_exec(*args, **kwargs):
        pytest.fail("Strategy code must not execute in the API process")

    monkeypatch.setattr(contract, "safe_exec_with_validation", forbid_parent_exec)
    monkeypatch.setenv("API_ONLY_TEST_VALUE", "not-for-discovery")
    sources = Mock()
    sources.get_source.return_value = {"id": 8, "code": SOURCE}
    sources.create_source.return_value = 8
    sources.update_source.return_value = True
    monkeypatch.setattr(routes, "get_script_source_service", lambda: sources)
    monkeypatch.setattr(auth, "verify_token", lambda token: {"user_id": 17, "_verified_user_role": "user"})
    app = Flask(__name__)
    app.add_url_rule("/compile", view_func=routes.compile_script_source_v2, methods=["POST"])
    app.add_url_rule("/create", view_func=routes.create_script_source, methods=["POST"])
    app.add_url_rule("/update", view_func=routes.update_script_source, methods=["PUT"])
    client = app.test_client()
    client.environ_base["HTTP_AUTHORIZATION"] = "Bearer test"
    contract._discover_strategy_isolated_cached.cache_clear()
    yield client, sources
    contract._discover_strategy_isolated_cached.cache_clear()


@pytest.mark.parametrize(("method", "url", "operation"), [
    ("POST", "/create", "create_source"),
    ("PUT", "/update?id=8", "update_source"),
])
@pytest.mark.parametrize(("error", "status", "message"), [
    (ReservedTemplateError("private template details"), 400, "strategyV2.runtimeConfigInvalid"),
    (RuntimeError("private database details"), 500, "internal_server_error"),
    (ValueError("strategy.invalidAssetType"), 500, "strategy.invalidAssetType"),
])
def test_source_save_only_returns_public_errors(
    api, monkeypatch, method, url, operation, error, status, message,
):
    client, sources = api
    monkeypatch.setattr(routes, "_attach_v2_manifest", lambda payload: payload)
    save = getattr(sources, operation)
    save.side_effect = error

    response = client.open(url, method=method, json={"code": SOURCE})

    save.assert_called_once()
    assert response.status_code == status
    assert response.get_json() == {"code": 0, "msg": message, "data": None}


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="kernel sandbox requires Linux")
@pytest.mark.parametrize("worker_flag", [None, "1"])
def test_compile_and_save_only_inspect_in_api(api, monkeypatch, worker_flag):
    client, sources = api
    if worker_flag is None:
        monkeypatch.delenv("QD_STRATEGY_RUNTIME_WORKER", raising=False)
    else:
        monkeypatch.setenv("QD_STRATEGY_RUNTIME_WORKER", worker_flag)

    with patch("subprocess.Popen", wraps=subprocess.Popen) as spawn:
        result = client.post("/compile", json={"code": SOURCE}).get_json()
        assert result["code"] == 1, result
        manifest = result["data"]["manifest"]
        assert manifest["warmupBars"] == 37
        spawn.assert_called_once()
        command = spawn.call_args.args[0]
        options = spawn.call_args.kwargs
        assert "-I" in command and command[-1].endswith("safe_exec_worker.py")
        assert options["close_fds"] and options["start_new_session"]
        assert "API_ONLY_TEST_VALUE" not in options["env"]
        assert "QD_STRATEGY_RUNTIME_WORKER" not in options["env"]

        assert client.post("/compile", json={"sourceId": 8}).get_json() == result
        sources.get_source.assert_called_once_with(8, user_id=17)

        assert client.post("/create", json={"code": SOURCE}).get_json()["code"] == 1
        assert client.put("/update?id=8", json={"code": SOURCE}).get_json()["code"] == 1
        for save in (sources.create_source, sources.update_source):
            assert save.call_args.args[-1]["metadata"]["strategy_manifest"] == manifest
        spawn.assert_called_once()


@pytest.mark.parametrize("failure", ["start", "timeout"])
def test_discovery_failure_never_falls_back_to_api_or_saves(api, failure):
    client, sources = api
    child = Mock()
    child.communicate.side_effect = [subprocess.TimeoutExpired("worker", 1), (b"", b"")]
    # The mock process has no native Windows handle.
    with (
        patch("subprocess.Popen", return_value=child) as spawn,
        patch("app.utils.safe_exec._assign_windows_process_memory_job", return_value=None),
    ):
        if failure == "start":
            spawn.side_effect = OSError("worker unavailable")
        response = client.post("/compile", json={"code": SOURCE})
        assert response.status_code == 400 and response.get_json()["code"] == 0
        if failure == "timeout":
            child.kill.assert_called_once()
            assert child.communicate.call_count == 2
        spawn.side_effect = OSError("worker unavailable")
        response = client.post("/create", json={"code": SOURCE})
        assert response.status_code >= 400 and response.get_json()["code"] == 0
        assert spawn.call_count == 2
        sources.create_source.assert_not_called()

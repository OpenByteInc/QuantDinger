import json
from contextlib import nullcontext
from unittest.mock import Mock

import pytest
from flask import Flask

from app.routes import openapi_brokers, settings
from app.services.market import entitlements, forthright_feed, forthright_stream
from app.services.openapi_brokers import forthright_authorization
from app.services.openapi_brokers.forthright import gateway_environment, gateway_url
from app.services.openapi_brokers.forthright_authorization import authorization_status
from app.services.settings import env_file, forthright_gateways as fd
from app.utils import auth, credential_crypto


@pytest.fixture
def shared(tmp_path, monkeypatch):
    path = tmp_path / "gateway.env"
    path.write_text("ENABLED_TRADING_VENUES=forthright\n", encoding="utf-8")
    for key in (*fd.KEYS, "FORTHRIGHT_GATEWAY_URL", "FORTHRIGHT_QUOTE_HOST", "FORTHRIGHT_QUOTE_PORT",
                "FORTHRIGHT_SANDBOX_QUOTE_HOST", "FORTHRIGHT_SANDBOX_QUOTE_PORT"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(env_file, "ENV_FILE_PATH", str(path))
    monkeypatch.setattr(settings, "read_env_file", lambda: env_file.read_env_file(path))
    monkeypatch.setattr(settings, "write_env_file", lambda values: env_file.write_env_file(values, path))
    monkeypatch.setattr(settings, "reload_runtime_env", Mock())
    monkeypatch.setattr(settings, "refresh_runtime_services", Mock())
    monkeypatch.setattr(settings, "clear_config_cache", Mock())
    monkeypatch.setattr(fd.socket, "getaddrinfo", Mock(return_value=[(0, 0, 0, "", ("1.1.1.1", 443))]))
    return path


@pytest.fixture
def admin(monkeypatch, shared):
    app = Flask(__name__)
    app.register_blueprint(settings.settings_blp, url_prefix="/api/settings")
    monkeypatch.setattr(auth, "verify_token", lambda role: {
        "user_id": 1, "role": role, "_verified_user_role": role, "_verified_username": "admin",
    })
    client = app.test_client()
    client.environ_base["HTTP_AUTHORIZATION"] = "Bearer admin"
    return client


def save(client, values):
    return client.post("/api/settings/save", json={"market_modules": values})


def test_defaults_update_and_reset_from_a_separate_worker(admin, shared, monkeypatch):
    group = admin.get("/api/settings/schema").json["data"]["market_modules"]
    fields = {item["key"]: item["placeholder"] for item in group["items"] if item["key"] in fd.KEYS}
    assert fields == {fd.LIVE_API: fd.GATEWAYS["live"], fd.TEST_API: fd.GATEWAYS["sandbox"],
                      fd.LIVE_QUOTE: "", fd.TEST_QUOTE: "test-hqsys-tcp-fd2b.9fh5.com:30966"}
    assert fd.current().live.quote is None
    changes = {fd.LIVE_API: "https://TRADE.example:443/", fd.TEST_API: "https://paper.example:8443",
               fd.LIVE_QUOTE: "quote.example:32123", fd.TEST_QUOTE: "paper-feed.example:30966"}
    result = save(admin, changes)
    assert result.status_code == 200
    assert not result.json["data"]["requires_restart"]
    assert set(result.json["data"]["hot_reloaded_keys"]) == set(fd.KEYS)
    assert fd.current().live == fd.Gateway("live", "https://trade.example", ("quote.example", 32123))
    assert fd.current().sandbox == fd.Gateway("sandbox", "https://paper.example:8443", ("paper-feed.example", 30966))
    assert gateway_environment({"gateway_environment": "live"}) == "live"
    assert gateway_url({"environment": "live"}) == "https://paper.example:8443"
    values = admin.get("/api/settings/values").json["data"]["market_modules"]
    assert values[fd.LIVE_API] == "https://trade.example"
    assert values["ENABLED_TRADING_VENUES"] == "forthright"
    before = shared.read_bytes()
    shared.write_bytes(b"")
    assert fd.current().live.url == "https://trade.example"
    shared.write_bytes(before)
    monkeypatch.setenv(fd.LIVE_API, changes[fd.LIVE_API])
    monkeypatch.setenv(fd.LIVE_QUOTE, changes[fd.LIVE_QUOTE])
    assert save(admin, dict.fromkeys(fd.KEYS, "")).json["code"] == 1
    assert fd.current().live == fd.Gateway("live", fd.GATEWAYS["live"], None)
    assert fd.current().sandbox.quote == fd.SANDBOX_QUOTE


def test_partial_or_interrupted_write_keeps_the_last_complete_routes(admin, shared, monkeypatch):
    assert save(admin, {fd.LIVE_API: "https://first.example", fd.TEST_QUOTE: "test.example:3001"}).status_code == 200
    original = fd.current()
    complete = shared.read_text(encoding="utf-8").replace("first.example", "second.example")
    shared.write_text("ENABLED_TRADING_VENUES=forthright\n", encoding="utf-8")
    assert fd.current() == original
    shared.write_text(complete, encoding="utf-8")
    read = env_file.read_env_file

    def rewrite(path):
        values = read(path)
        shared.write_text(complete.replace("second.example", "third.example:8443"), encoding="utf-8")
        return values

    with monkeypatch.context() as patch:
        patch.setattr(env_file, "read_env_file", rewrite)
        assert fd.current() == original
    assert fd.current().live.url == "https://third.example:8443"
    shared.unlink()
    assert fd.current().live.url == "https://third.example:8443"


@pytest.mark.parametrize("bad,good,key", [("sandbox", "live", fd.TEST_API), ("live", "sandbox", fd.LIVE_API)])
def test_invalid_manual_override_only_blocks_its_own_environment(shared, bad, good, key):
    shared.write_text(f"{key}=https://invalid.example/path\n", encoding="utf-8")
    assert gateway_url({"gateway_environment": good}) == fd.GATEWAYS[good]
    with pytest.raises(ValueError, match="gatewayRequired"):
        gateway_url({"gateway_environment": bad})


def test_changed_endpoint_invalidates_even_undated_verification(admin, monkeypatch):
    cfg = {"gateway_environment": "live", "trade_authorization": {"state": "verified"}}
    db = Mock()
    db.cursor.return_value.fetchone.return_value = {"encrypted_config": json.dumps(cfg)}
    monkeypatch.setattr(forthright_authorization, "get_db_connection", lambda: nullcontext(db))
    monkeypatch.setattr(forthright_authorization, "decrypt_credential_blob", lambda value: value)
    args = {"user_id": 1, "credential_id": 42}
    assert not forthright_authorization.authorization_block_reason(**args)
    assert save(admin, {fd.LIVE_API: "https://new.example"}).status_code == 200
    assert forthright_authorization.authorization_block_reason(**args) == "brokerAccounts.forthright.unlockRequired"


def test_discovery_cannot_bind_accounts_to_a_different_gateway(monkeypatch):
    discovery = Mock(base_url=fd.GATEWAYS["live"])
    discovery.discover_accounts.return_value = [{"account_id": "a"}]
    store = Mock()
    monkeypatch.setattr(openapi_brokers, "_client", Mock(side_effect=[discovery, Mock(base_url="https://new.example")]))
    monkeypatch.setattr(openapi_brokers, "get_db_connection", lambda: nullcontext(Mock()))
    monkeypatch.setattr(openapi_brokers, "_save", store)
    with pytest.raises(ValueError, match="gatewayRequired"):
        openapi_brokers._connect_forthright_accounts({"gateway_environment": "live"}, "")
    store.assert_not_called()


def test_admin_only_and_private_resolution(admin, shared):
    original = shared.read_bytes()
    admin.environ_base["HTTP_AUTHORIZATION"] = "Bearer user"
    assert save(admin, {fd.LIVE_API: "https://other.example"}).status_code == 403
    assert admin.get("/api/settings/schema").status_code == 403
    admin.environ_base["HTTP_AUTHORIZATION"] = "Bearer admin"
    fd.socket.getaddrinfo.return_value += [(0, 0, 0, "", ("127.0.0.1", 443))]
    assert save(admin, {fd.LIVE_QUOTE: "feed.example:3030"}).status_code == 400
    fd.socket.getaddrinfo.side_effect = OSError()
    assert save(admin, {fd.TEST_API: "https://paper.example"}).status_code == 400
    assert shared.read_bytes() == original


@pytest.mark.parametrize("changes", [
    {fd.LIVE_QUOTE: "https://quote.example:443"}, {fd.TEST_QUOTE: "quote.example"},
    {fd.LIVE_QUOTE: "private.example:0"}, {fd.TEST_QUOTE: "quote.example:65536"},
    {fd.LIVE_QUOTE: "test-hqsys-tcp-fd2b.9fh5.com.:31000"},
    {fd.LIVE_API: "http://live.example"}, {fd.TEST_API: "https://paper.example/path"},
    {fd.LIVE_API: "https://user:secret@live.example"}, {fd.LIVE_API: "https://live.example?a=b"},
    {fd.LIVE_API: "https://localhost"}, {fd.LIVE_API: "https://127.0.0.1"},
    {fd.LIVE_API: "https://live.example\nSOME_KEY=value"}, {fd.TEST_QUOTE: "10.0.0.1:8888"},
    {fd.LIVE_API: fd.GATEWAYS["sandbox"] + ":443/"}, {fd.TEST_API: fd.GATEWAYS["live"]},
    {fd.LIVE_API: "https://same.example", fd.TEST_API: "https://SAME.example:443/"},
    {fd.LIVE_QUOTE: "same.example:1234", fd.TEST_QUOTE: "SAME.example:1234"},
])
def test_bad_address_or_shared_environment_rejects_entire_edit(admin, shared, changes):
    before = shared.read_bytes()
    response = save(admin, {"ENABLED_TRADING_VENUES": "", **changes})
    assert response.status_code == 400 and response.json["msg"] == "settings.invalidForthrightGateway"
    assert shared.read_bytes() == before
    settings.reload_runtime_env.assert_not_called()


def test_legacy_pinned_url_and_host_port_remain_independent(shared, admin, monkeypatch):
    monkeypatch.setenv("FORTHRIGHT_QUOTE_HOST", "legacy.example")
    monkeypatch.setenv("FORTHRIGHT_QUOTE_PORT", "31000")
    monkeypatch.setenv("FORTHRIGHT_GATEWAY_URL", "https://assigned.example/")
    assert fd.current().legacy == fd.Gateway("sandbox", "https://assigned.example", None)
    assert fd.current().live.quote == ("legacy.example", 31000)
    assert save(admin, {fd.LIVE_QUOTE: "new.example:3456"}).status_code == 200
    assert fd.current().live.quote == ("new.example", 3456)
    assert save(admin, {fd.LIVE_QUOTE: ""}).status_code == 200
    assert fd.current().live.quote == ("legacy.example", 31000)
    monkeypatch.setenv("FORTHRIGHT_QUOTE_HOST", fd.SANDBOX_QUOTE[0].upper())
    assert fd.current().live.quote is None
    assert gateway_url({"gateway_environment": "live", "base_url": "https://other.example"}) == fd.GATEWAYS["live"]


def test_live_feed_does_not_borrow_sandbox_and_changes_revoke_cached_stream(admin, monkeypatch):
    db = Mock()
    db.cursor.return_value.fetchall.return_value = [
        {"id": i, "encrypted_config": json.dumps({"app_id": "a", "account_id": "s", "gateway_environment": env})}
        for i, env in [(1, "live"), (2, "sandbox")]
    ]
    monkeypatch.setattr(entitlements, "get_db_connection", lambda: nullcontext(db))
    monkeypatch.setattr(credential_crypto, "decrypt_credential_blob", lambda blob: blob)
    redis = Mock()
    redis.getex.return_value = redis.get.return_value = b"fixed-version"
    monkeypatch.setattr(entitlements, "_versions", lambda: redis)
    monkeypatch.setattr(forthright_stream, "_redis", lambda: redis)
    bindings = entitlements._bindings(17)
    assert ("securities", 1) not in bindings
    paper = bindings["securities", 2]
    assert paper.endpoint == fd.SANDBOX_QUOTE
    assert save(admin, {fd.LIVE_QUOTE: "quotes.example:32000"}).status_code == 200
    live = entitlements._bindings(17)["securities", 1]
    assert live.endpoint == ("quotes.example", 32000)
    stream = forthright_stream.AccountStream(f"17|1|{live.prefix}")
    assert stream._authorized() == live
    assert save(admin, {fd.LIVE_QUOTE: "new.example:32000"}).status_code == 200
    assert stream._authorized() is None
    replaced = entitlements._bindings(17)
    assert replaced["securities", 1].prefix != live.prefix
    assert replaced["securities", 2] == paper and paper.is_current()
    connect = Mock()
    monkeypatch.setattr(forthright_feed.socket, "create_connection", connect)
    conn = forthright_feed.Session()
    conn.until = float("inf")
    with pytest.raises(forthright_feed.QuoteError), conn.connect(live):
        pytest.fail("Retired gateway was used")
    connect.assert_not_called()


def test_saved_session_is_replaced_only_for_the_changed_environment(admin, monkeypatch):
    registry = Mock()
    monkeypatch.setitem(openapi_brokers._sessions, "forthright", registry)
    registry.get.return_value.base_url = fd.GATEWAYS["live"]
    cfg = {"gateway_environment": "live"}
    assert save(admin, {fd.TEST_API: "https://changed.example"}).status_code == 200
    assert openapi_brokers._session_client("forthright", 42, cfg) is registry.get.return_value
    assert save(admin, {fd.LIVE_API: "https://real.example"}).status_code == 200
    assert openapi_brokers._session_client("forthright", 42, cfg) is None


def test_only_the_changed_trade_gateway_retires_verification(admin, monkeypatch):
    cfg = {"gateway_environment": "live", "trade_authorization": {"state": "verified", "checked_at": "prior"}}
    monkeypatch.setenv("FORTHRIGHT_GATEWAY_URL", fd.GATEWAYS["live"])
    assert save(admin, {fd.LIVE_QUOTE: "quote.example:31101"}).status_code == 200
    assert authorization_status(cfg)["state"] == "verified"
    assert save(admin, {fd.LIVE_API: "https://new.example"}).status_code == 200
    assert gateway_url({}) == "https://new.example"
    assert authorization_status(cfg)["state"] == "unknown"
    cfg["trade_authorization_gateway"] = "https://new.example"
    assert authorization_status(cfg)["state"] == "verified"
    assert save(admin, {fd.LIVE_API: ""}).status_code == 200
    assert authorization_status(cfg)["state"] == "unknown"
    cfg["trade_authorization"]["state"] = "needs_sms"
    assert authorization_status(cfg)["state"] == "needs_sms"

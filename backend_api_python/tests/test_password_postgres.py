"""Opt-in HTTP/password persistence checks in a disposable PostgreSQL schema."""

import json
import os
import re
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import psycopg2
import pytest
from psycopg2 import sql
from psycopg2.pool import ThreadedConnectionPool

from app.services import user_preferences, user_service as users
from app.utils import auth, db as database, db_postgres


PASSWORD = "OriginalPass1!"
REPLACEMENT = "ChangedPass2!"


@pytest.fixture
def password_db(monkeypatch):
    dsn = os.getenv("QD_TEST_POSTGRES_DSN")
    if not dsn:
        pytest.skip("QD_TEST_POSTGRES_DSN required for isolated password persistence tests")
    schema = "qd_password_test_" + uuid4().hex
    admin = psycopg2.connect(dsn, connect_timeout=5)
    admin.autocommit = True
    with admin.cursor() as cur:
        cur.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))

    pool = ThreadedConnectionPool(1, 4, dsn, connect_timeout=5, options=f"-c search_path={schema}")
    monkeypatch.setattr(db_postgres, "_get_connection_pool", lambda: pool)
    connect = db_postgres.get_pg_connection

    def query(statement, args=()):
        with connect() as connection:
            cur = connection.cursor()
            cur.execute(statement, args)
            rows = cur.fetchall() if cur._cursor.description else []
            connection.commit()
            cur.close()
            return rows

    try:
        migration = (Path(__file__).parents[1] / "migrations/init.sql").read_text(encoding="utf-8")
        for table in ("qd_users", "qd_user_client_sessions", "qd_security_logs"):
            statement = re.search(rf"CREATE TABLE IF NOT EXISTS {table} \([\s\S]+?\n\);", migration)
            assert statement is not None
            query(statement.group())
        for module in (users, user_preferences, database):
            monkeypatch.setattr(module, "get_db_connection", connect)
        service = users.UserService()
        monkeypatch.setattr(users, "get_user_service", lambda: service)
        monkeypatch.setattr(user_preferences, "get_user_service", lambda: service)
        monkeypatch.setattr(users, "_seed_default_watchlist", lambda *_: None)
        from app.services import builtin_indicators
        monkeypatch.setattr(builtin_indicators, "seed_builtin_indicators_for_new_user", lambda *_: None)
        yield SimpleNamespace(query=query, connect=connect, service=service)
    finally:
        pool.closeall()
        assert re.fullmatch(r"qd_password_test_[0-9a-f]{32}", schema)
        with admin.cursor() as cur:
            cur.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema)))
        admin.close()


@pytest.fixture
def password_api(password_db, client, monkeypatch):
    from app.services import email_service, security_service, mfa_service, login_notify

    security = Mock(spec=security_service.SecurityService)
    security.validate_password_strength.side_effect = lambda value: security_service.SecurityService.validate_password_strength(None, value)
    security.verify_turnstile_or_clearance.return_value = (True, "")
    security.check_login_allowed.return_value = (True, "")
    security.reserve_registration_slot.return_value = (True, "")
    email = Mock()
    email.verify_code.side_effect = lambda _email, code, _purpose: (code == "123456", "Invalid verification code")
    mfa = Mock()
    mfa.needs_login_mfa.return_value = (False, "")
    monkeypatch.setattr(security_service, "get_security_service", lambda: security)
    monkeypatch.setattr(email_service, "get_email_service", lambda: email)
    monkeypatch.setattr(mfa_service, "get_mfa_service", lambda: mfa)
    monkeypatch.setattr(login_notify, "notify_successful_login", Mock())
    monkeypatch.setenv("ENABLE_REGISTRATION", "true")
    monkeypatch.setenv("SINGLE_USER_MODE", "false")
    monkeypatch.setenv("CREDITS_REGISTER_BONUS", "0")
    monkeypatch.setenv("CREDITS_REFERRAL_BONUS", "0")
    return SimpleNamespace(client=client, db=password_db, email=email)


def register(api, password=PASSWORD, username="passworduser"):
    return api.client.post("/api/auth/register", json={
        "username": username, "email": f"{username}@example.com", "code": "123456", "password": password,
    })


def login(api, password=PASSWORD, username="passworduser", client_type="pc"):
    return api.client.post("/api/auth/login", json={"username": username, "password": password, "client_type": client_type})


def stored(api, username="passworduser"):
    return api.db.query("SELECT * FROM qd_users WHERE username = ?", (username,))[0]


def headers(response):
    assert response.status_code == 200, response.get_json()
    assert response.json["code"] == 1, response.get_json()
    return {"Authorization": "Bearer " + response.json["data"]["token"]}


@pytest.mark.parametrize("bcrypt_enabled,password", [
    (True, PASSWORD), (False, PASSWORD), (True, "Aa1" + "\u5bc6\u7801" * 24), (True, "Aa1" + "x" * 1021),
])
def test_register_persists_full_hash_and_login_reads_it(password_api, monkeypatch, bcrypt_enabled, password):
    api = password_api
    monkeypatch.setattr(users, "HAS_BCRYPT", bcrypt_enabled)
    response = register(api, password)
    token = headers(response)["Authorization"].split()[1]
    row = stored(api)
    assert row["password_hash"] != password
    assert api.db.service.verify_password(password, row["password_hash"])
    assert row["password_changed_at"] is not None
    assert row["token_version"] == 1
    assert password not in response.get_data(as_text=True)
    assert "password_hash" not in response.get_data(as_text=True)
    assert row["password_hash"] not in response.get_data(as_text=True)
    assert auth.verify_token(token)
    assert login(api, "WrongPass1!").status_code == 401
    headers(login(api, password, username="passworduser@example.com"))
    duplicate = register(api, password)
    assert duplicate.status_code == 400
    assert stored(api)["password_hash"] == row["password_hash"]
    assert len(api.db.query("SELECT id FROM qd_users")) == 1


@pytest.mark.parametrize("replacement", [REPLACEMENT, REPLACEMENT + "\u5bc6\u7801" * 24])
@pytest.mark.parametrize("path", ["/api/users/change-password", "/api/auth/change-password", "/api/auth/reset-password", "/api/users/reset-password"])
def test_all_password_changes_persist_and_revoke_both_client_sessions(password_api, path, replacement):
    api = password_api
    pc_headers = headers(register(api))
    mobile_headers = headers(login(api, client_type="mobile"))
    before = stored(api)
    if path == "/api/users/reset-password":
        api.db.query("UPDATE qd_users SET role = 'admin' WHERE id = ?", (before["id"],))
    payload = {"new_password": replacement}
    if path.startswith("/api/auth/"):
        payload["code"] = "123456"
        if path.endswith("reset-password"):
            payload["email"] = "passworduser@example.com"
    elif path == "/api/users/reset-password":
        payload["user_id"] = before["id"]
    else:
        payload["old_password"] = PASSWORD
    response = api.client.post(path, headers=pc_headers, json=payload)
    assert response.status_code == 200, response.json
    assert response.json["code"] == 1
    after = stored(api)
    assert after["token_version"] == before["token_version"] + 1
    assert after["password_changed_at"] > before["password_changed_at"]
    expected = "pbkdf2_sha256$" if len(replacement.encode("utf-8")) > 72 else "$2b$"
    assert after["password_hash"].startswith(expected)
    for session in (pc_headers, mobile_headers):
        assert auth.verify_token(session["Authorization"].split()[1]) is None
    assert login(api).status_code == 401
    headers(login(api, replacement))


@pytest.mark.parametrize("path", ["/api/users/change-password", "/api/auth/change-password", "/api/auth/reset-password"])
def test_wrong_proof_does_not_change_password_or_sessions(password_api, path):
    api = password_api
    session = headers(register(api))
    before = stored(api)
    payload = {"new_password": REPLACEMENT}
    if path == "/api/users/change-password":
        payload["old_password"] = "WrongPass1!"
    else:
        payload["code"] = "wrong"
        if path.endswith("reset-password"):
            payload["email"] = "passworduser@example.com"
    response = api.client.post(path, headers=session, json=payload)
    assert response.status_code == 400
    assert stored(api) == before
    assert auth.verify_token(session["Authorization"].split()[1])


@pytest.mark.parametrize("password", [None, 123, ["ChangedPass2!"], "short", "Aa1" + "x" * 1022, "Aa1\ud800xyz"])
def test_profile_rejects_invalid_password_without_writing(password_api, password):
    api = password_api
    session = headers(register(api))
    before = stored(api)
    response = api.client.post("/api/users/change-password", headers=session, json={"old_password": PASSWORD, "new_password": password})
    assert response.status_code == 400, response.json
    assert stored(api) == before


def test_legacy_hash_requires_reset_then_new_login_succeeds(password_api):
    api = password_api
    headers(register(api))
    api.db.query("UPDATE qd_users SET password_hash = ?", ("f" * 64,))
    assert login(api).status_code == 401
    response = api.client.post("/api/auth/reset-password", json={"email": "passworduser@example.com", "code": "123456", "new_password": REPLACEMENT})
    assert response.status_code == 200
    headers(login(api, REPLACEMENT))


def test_code_login_user_can_set_initial_password(password_api):
    api = password_api
    session = headers(register(api))
    api.db.query("UPDATE qd_users SET password_hash = ''")
    assert login(api).status_code == 401
    response = api.client.post("/api/users/change-password", headers=session, json={"new_password": REPLACEMENT})
    assert response.status_code == 200, response.json
    headers(login(api, REPLACEMENT))


def test_reset_missing_user_does_not_report_success(password_db):
    assert password_db.service.reset_password(999999, REPLACEMENT) is False


@pytest.mark.parametrize("failure_stage", ["statement", "commit"])
@pytest.mark.parametrize("path", ["/api/users/change-password", "/api/auth/reset-password"])
def test_storage_failure_rolls_back_password_and_session_version(password_api, path, failure_stage, caplog):
    api = password_api
    session = headers(register(api))
    before = stored(api)
    if failure_stage == "statement":
        api.db.query("ALTER TABLE qd_users ADD CONSTRAINT reject_password_update CHECK (token_version = 1)")
    else:
        api.db.query("""CREATE FUNCTION reject_password_commit() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN RAISE EXCEPTION 'reject_password_commit'; END $$;
            CREATE CONSTRAINT TRIGGER reject_password_commit AFTER UPDATE ON qd_users
            DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION reject_password_commit()""")
    payload = {"new_password": REPLACEMENT}
    if path == "/api/users/change-password":
        payload["old_password"] = PASSWORD
    else:
        payload.update(email="passworduser@example.com", code="123456")
    response = api.client.post(path, headers=session, json=payload)
    assert response.status_code == 500, response.json
    assert response.json["code"] == 0
    assert "reject_password_update" not in response.get_data(as_text=True)
    assert "pbkdf2" not in response.get_data(as_text=True)
    assert "$2b$" not in caplog.text
    assert PASSWORD not in caplog.text and REPLACEMENT not in caplog.text
    assert stored(api) == before
    assert auth.verify_token(session["Authorization"].split()[1])


def test_registration_insert_failure_leaves_no_account(password_api, caplog):
    api = password_api
    api.db.query("ALTER TABLE qd_users ADD CONSTRAINT reject_test_registration CHECK (username <> 'passworduser')")
    response = register(api)
    assert response.status_code == 500, response.json
    assert response.json["msg"] == "Registration failed"
    assert "$2b$" not in caplog.text and PASSWORD not in caplog.text
    assert api.db.query("SELECT * FROM qd_users") == []


def test_regular_user_cannot_reset_another_account(password_api):
    api = password_api
    session = headers(register(api))
    victim_id = api.db.service.create_user(username="victim", password=PASSWORD)
    before = stored(api, "victim")
    response = api.client.post("/api/users/reset-password", headers=session, json={"user_id": victim_id, "new_password": REPLACEMENT})
    assert response.status_code == 403
    assert stored(api, "victim") == before


@pytest.mark.parametrize("password", [None, 123, [PASSWORD], "short", "passwordonly", "Aa1" + "x" * 1022, "Aa1\ud800xyz"])
def test_registration_rejects_invalid_password_without_creating_account(password_api, password):
    response = register(password_api, password)
    assert response.status_code in (400, 422), response.json
    assert password_api.db.query("SELECT id FROM qd_users") == []


def test_wrong_registration_code_creates_no_account(password_api):
    api = password_api
    response = api.client.post("/api/auth/register", json={
        "username": "passworduser", "email": "passworduser@example.com", "password": PASSWORD, "code": "wrong",
    })
    assert response.status_code == 400
    assert api.db.query("SELECT id FROM qd_users") == []


def test_concurrent_reset_is_not_overwritten_by_a_stale_old_password(password_api, monkeypatch):
    api = password_api
    headers(register(api))
    before = stored(api)
    verify = api.db.service.verify_password
    concurrent_password = "ConcurrentPass3!"

    def reset_between_verification_and_write(password, password_hash):
        valid = verify(password, password_hash)
        assert api.db.service.reset_password(before["id"], concurrent_password)
        return valid

    monkeypatch.setattr(api.db.service, "verify_password", reset_between_verification_and_write)
    assert not api.db.service.change_password(before["id"], PASSWORD, REPLACEMENT)
    after = stored(api)
    assert after["token_version"] == before["token_version"] + 1
    assert verify(concurrent_password, after["password_hash"])
    assert not verify(REPLACEMENT, after["password_hash"])


@pytest.mark.parametrize("path", ["/api/auth/register", "/api/users/change-password", "/api/auth/reset-password"])
def test_hashing_failure_does_not_write_or_expose_secrets(password_api, monkeypatch, path, caplog):
    api = password_api
    session = headers(register(api)) if path != "/api/auth/register" else {}
    before = api.db.query("SELECT * FROM qd_users")

    def fail_hash(_password):
        raise RuntimeError("Private hash engine detail: " + REPLACEMENT)

    monkeypatch.setattr(api.db.service, "hash_password", fail_hash)
    if path == "/api/auth/register":
        response = register(api, REPLACEMENT)
    else:
        payload = {"new_password": REPLACEMENT}
        if path == "/api/users/change-password":
            payload["old_password"] = PASSWORD
        else:
            payload.update(email="passworduser@example.com", code="123456")
        response = api.client.post(path, headers=session, json=payload)
    assert response.status_code == 500, response.json
    assert REPLACEMENT not in response.get_data(as_text=True)
    assert REPLACEMENT not in caplog.text
    assert api.db.query("SELECT * FROM qd_users") == before


@pytest.fixture(params=["legacy", "dedicated"])
def credential_encryption_mode(request, monkeypatch):
    if request.param == "dedicated":
        monkeypatch.setenv("CREDENTIAL_ENCRYPTION_KEY", "isolated-credential-test-key")
    else:
        monkeypatch.delenv("CREDENTIAL_ENCRYPTION_KEY", raising=False)


def change_trading_user_password(api, session, operation):
    if operation == "change":
        password = REPLACEMENT
        response = api.client.post("/api/users/change-password", headers=session, json={
            "old_password": PASSWORD, "new_password": password,
        })
    else:
        password = REPLACEMENT + "\u5bc6\u7801" * 24
        response = api.client.post("/api/auth/reset-password", json={
            "email": "passworduser@example.com", "code": "123456", "new_password": password,
        })
    assert response.status_code == 200, response.json
    assert response.json["code"] == 1, response.json
    assert not auth.verify_token(session["Authorization"].split()[1])
    assert login(api, PASSWORD).status_code == 401
    return password


@pytest.mark.usefixtures("credential_encryption_mode")
@pytest.mark.parametrize("operation", ["change", "reset"])
def test_password_change_preserves_saved_credentials_and_broker_requests(password_api, monkeypatch, operation):
    import requests
    from urllib.parse import urlsplit
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    from app.services import exchange_execution
    from app.services.live_trading.factory import create_client
    from app.services.openapi_brokers import forthright
    from app.utils.credential_crypto import encrypt_credential_blob

    api = password_api
    session = headers(register(api))
    user_id = stored(api)["id"]
    migration = (Path(__file__).parents[1] / "migrations/init.sql").read_text(encoding="utf-8")
    for table in ("qd_exchange_credentials", "qd_strategies_trading"):
        statement = re.search(rf"CREATE TABLE IF NOT EXISTS {table} \([\s\S]+?\n\);", migration)
        assert statement is not None
        api.db.query(statement.group())
    monkeypatch.setattr(exchange_execution, "get_db_connection", api.db.connect)
    key = Ed25519PrivateKey.from_private_bytes(bytes(range(32)))
    pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                            serialization.NoEncryption()).decode()
    configurations = [
        {"exchange_id": "forthright", "app_id": "OPA_password_test", "account_id": "test-account",
         "private_key": pem, "trade_password": "BrokerPassword1!", "account_type": "securities",
         "environment": "sandbox", "gateway_environment": "sandbox"},
        {"exchange_id": "okx", "api_key": "test-api-key", "secret_key": "test-api-secret",
         "passphrase": "test-passphrase", "environment": "demo"},
        {"exchange_id": "webull", "app_key": "test-app-key", "app_secret": "test-app-secret",
         "account_id": "test-webull-account", "environment": "sandbox"},
    ]
    credential_ids = []
    for config in configurations:
        api.db.query(
            "INSERT INTO qd_exchange_credentials (user_id, exchange_id, encrypted_config) VALUES (?, ?, ?)",
            (user_id, config["exchange_id"], encrypt_credential_blob(json.dumps(config))),
        )
        row = api.db.query("SELECT id FROM qd_exchange_credentials WHERE user_id = ? AND exchange_id = ?",
                           (user_id, config["exchange_id"]))[0]
        credential_ids.append(row["id"])
    before = api.db.query("SELECT * FROM qd_exchange_credentials ORDER BY id")
    for row, config in zip(before, configurations):
        for field in ("api_key", "secret_key", "passphrase", "private_key", "trade_password", "app_secret"):
            if field in config:
                assert config[field] not in row["encrypted_config"]

    # Only replace the broker transport; resolution, decryption and signing remain real.
    requests_sent = []

    def broker_request(_session, method, url, **kwargs):
        assert method.upper() == "POST"
        assert urlsplit(url).netloc == "test-openapi-gw.techfx88.com"
        path = urlsplit(url).path
        responses = {
            "/account/list": {"securities_accounts": ["test-account"]},
            "/account/unlock": {},
            "/account/second_auth": {},
            "/stock/trade/account_status": {
                "trade_account": "test-account", "client_status": "A", "en_exchange_code": "US",
                "not_allow_buy": 0, "not_allow_sell": 0,
            },
            "/stock/trade/place_order": {"order_id": "synthetic-order"},
        }
        assert path in responses
        assert kwargs["allow_redirects"] is False
        assert kwargs["headers"]["Signature"].startswith("sig1=:")
        requests_sent.append((path, json.loads(kwargs["data"])))
        return SimpleNamespace(ok=True, status_code=200, json=lambda: {"status": 0, "data": responses[path]})

    monkeypatch.setattr(requests.Session, "request", broker_request)
    monkeypatch.setattr(forthright, "time", SimpleNamespace(time=lambda: 1_800_000_000, monotonic=lambda: 0, sleep=lambda _: None))
    reference = {"credential_id": credential_ids[0]}
    api.db.query(
        """INSERT INTO qd_strategies_trading
           (user_id, strategy_name, status, symbol, market_type, market_category, execution_mode, exchange_config)
           VALUES (?, 'Password compatibility test', 'running', 'AAPL', 'spot', 'USStock', 'live', ?::jsonb)""",
        (user_id, json.dumps(reference)),
    )
    strategy_before = api.db.query("SELECT * FROM qd_strategies_trading")[0]
    original = create_client(exchange_execution.resolve_exchange_config(reference, user_id), market_type="spot", user_id=user_id)
    expected_signature = original._headers("/account/unlock", b"{}", created=1_800_000_000, nonce="test-nonce")

    password = change_trading_user_password(api, session, operation)
    headers(login(api, password))
    assert api.db.query("SELECT * FROM qd_exchange_credentials ORDER BY id") == before
    assert api.db.query("SELECT * FROM qd_strategies_trading")[0] == strategy_before
    for credential_id, config in zip(credential_ids, configurations):
        assert exchange_execution.resolve_exchange_config({"credential_id": credential_id}, user_id) == {
            **config, "credential_id": credential_id,
        }
        assert exchange_execution._load_credential_config(credential_id, user_id + 1) == {}

    strategy = exchange_execution.load_strategy_configs(strategy_before["id"])
    assert strategy["status"] == "running" and strategy["execution_mode"] == "live"
    assert strategy["user_id"] == user_id
    reopened = create_client(
        exchange_execution.resolve_exchange_config(strategy["exchange_config"], strategy["user_id"]),
        market_type=strategy["market_type"], user_id=strategy["user_id"],
    )
    assert reopened._headers("/account/unlock", b"{}", created=1_800_000_000, nonce="test-nonce") == expected_signature
    for broker in (original, reopened):
        assert broker.unlock()
        assert broker.unlock(sms_code="012345")
        order = broker.place_limit_order(symbol="AAPL", side="buy", quantity=2, price=100, client_order_id="test-order")
        assert order.success and order.order_id == "synthetic-order"
    assert requests_sent[-4:] == requests_sent[-8:-4]
    assert [path for path, _ in requests_sent[-4:]] == [
        "/account/unlock", "/account/second_auth", "/stock/trade/account_status", "/stock/trade/place_order",
    ]
    assert requests_sent[-4][1]["password"] == configurations[0]["trade_password"]
    assert requests_sent[-3][1]["sms_code"] == "012345"
    assert requests_sent[-2][1] == {"trade_account": "test-account"}
    assert requests_sent[-1][1] == {
        "trade_account": "test-account", "product_code": "AAPL", "side": "B", "order_qty": 2,
        "order_price": 100, "exchange_code": "US", "order_type": "LO", "order_valid_type": "0",
        "external_serial_no": "test-order",
    }


@pytest.mark.usefixtures("credential_encryption_mode")
@pytest.mark.parametrize("operation", ["change", "reset"])
def test_password_change_preserves_totp_and_single_use_recovery_codes(password_api, monkeypatch, operation):
    import pyotp
    from app.services import mfa_service

    api = password_api
    session = headers(register(api))
    user_id = stored(api)["id"]
    monkeypatch.setattr(mfa_service, "get_db_connection", api.db.connect)
    monkeypatch.setenv("MFA_ENABLED", "true")
    monkeypatch.setenv("MFA_RISK_LOGIN_ONLY", "false")
    now = [1_800_000_000]
    monkeypatch.setattr(mfa_service, "time", SimpleNamespace(time=lambda: now[0]))
    mfa = mfa_service.MfaService()
    monkeypatch.setattr(mfa_service, "get_mfa_service", lambda: mfa)
    setup = mfa.start_setup(user_id, "passworduser@example.com")
    totp = pyotp.TOTP(setup["secret"])
    recovery_codes = mfa.confirm_setup(user_id, totp.at(now[0]))["recovery_codes"]
    before = api.db.query("SELECT * FROM qd_user_mfa WHERE user_id = ?", (user_id,))[0]
    assert setup["secret"] not in before["secret_encrypted"]
    assert all(code not in before["recovery_codes_hash"] for code in recovery_codes)

    password = change_trading_user_password(api, session, operation)
    assert api.db.query("SELECT * FROM qd_user_mfa WHERE user_id = ?", (user_id,))[0] == before
    response = login(api, password)
    assert response.status_code == 200, response.json
    assert response.json["data"]["mfa_required"] is True
    assert "token" not in response.json["data"]
    challenge = response.json["data"]["challenge_id"]

    def verify(challenge_id, code):
        return api.client.post("/api/auth/mfa/verify-login", json={"challenge_id": challenge_id, "code": code})

    assert verify(challenge, "invalid").status_code == 401
    now[0] += 30
    code = totp.at(now[0])
    result = verify(challenge, code)
    assert auth.verify_token(headers(result)["Authorization"].split()[1])
    assert verify(challenge, code).status_code == 401
    second_challenge = login(api, password).json["data"]["challenge_id"]
    assert verify(second_challenge, code).status_code == 401
    headers(verify(second_challenge, recovery_codes[0]))
    third_challenge = login(api, password).json["data"]["challenge_id"]
    assert verify(third_challenge, recovery_codes[0]).status_code == 401
    headers(verify(third_challenge, recovery_codes[1]))

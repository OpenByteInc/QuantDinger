"""Futu workbench routes save credentials and reconnect by credential_id."""

from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from app.utils import auth


class _FakeClient:
    def __init__(self):
        self.connected = True
        self.cancelled = []

    def get_connection_status(self):
        return {
            "connected": True,
            "host": "127.0.0.1",
            "port": 11111,
            "trade_env": "demo",
            "trade_market": "HK",
            "acc_id": 1,
        }

    def get_account_summary(self):
        return {"cash": 1000, "currency": "HKD"}

    def get_positions(self):
        return [{"symbol": "00700", "qty": 100}]

    def get_open_orders(self):
        return [{"order_id": "ord-1", "symbol": "00700"}]

    def cancel_order(self, order_id):
        self.cancelled.append(order_id)
        return True

    def probe_permissions(self):
        return {"trade": True, "quote": True}

    def get_quote(self, symbol, market_type):
        return {"success": True, "data": {"symbol": symbol, "marketType": market_type}}

    def disconnect(self):
        self.connected = False


class _Cursor:
    def __init__(self, store):
        self.store = store
        self._result = []

    def execute(self, sql, params=None):
        sql_norm = " ".join(str(sql).split()).upper()
        params = params or ()
        if sql_norm.startswith("SELECT ID, NAME, API_KEY_HINT"):
            self._result = [
                {
                    "id": row["id"],
                    "name": row["name"],
                    "api_key_hint": row["api_key_hint"],
                    "encrypted_config": row["encrypted_config"],
                }
                for row in self.store
                if row["user_id"] == params[0]
            ]
        elif sql_norm.startswith("SELECT ID, ENCRYPTED_CONFIG"):
            self._result = [
                {"id": row["id"], "encrypted_config": row["encrypted_config"]}
                for row in self.store
                if row["user_id"] == params[0]
            ]
        elif sql_norm.startswith("UPDATE"):
            for row in self.store:
                if row["id"] == params[3] and row["user_id"] == params[4]:
                    if params[0]:
                        row["name"] = params[0]
                    row["api_key_hint"] = params[1]
                    row["encrypted_config"] = params[2]
            self._result = []
        elif "RETURNING ID" in sql_norm:
            new_id = max((row["id"] for row in self.store), default=0) + 1
            self.store.append({
                "id": new_id,
                "user_id": params[0],
                "name": params[1],
                "api_key_hint": params[2],
                "encrypted_config": params[3],
            })
            self._result = [{"id": new_id}]
        else:
            self._result = []

    def fetchall(self):
        return list(self._result)

    def fetchone(self):
        return self._result[0] if self._result else None

    def close(self):
        return None


class _Db:
    def __init__(self, store):
        self.store = store

    def cursor(self):
        return _Cursor(self.store)

    def commit(self):
        return None

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


@pytest.fixture
def futu_http(app, monkeypatch):
    from app.routes import futu
    from app.utils import credential_crypto

    store = []
    fake = _FakeClient()

    monkeypatch.setattr(futu, "is_trading_venue_enabled", lambda venue: True)
    monkeypatch.setattr(futu, "futu_local_broker_allowed", lambda: True)
    monkeypatch.setattr(futu, "get_db_connection", lambda: _Db(store))
    monkeypatch.setattr(futu, "encrypt_credential_blob", lambda value: f"enc:{value}")
    monkeypatch.setattr(futu, "decrypt_credential_blob", lambda value: str(value).removeprefix("enc:"))
    monkeypatch.setattr(futu, "_acquire_client", lambda config: fake)
    monkeypatch.setattr(auth, "verify_token", lambda token: {
        "user_id": 7,
        "_verified_user_role": "user",
    })
    monkeypatch.setattr(credential_crypto, "encrypt_credential_blob", lambda value: f"enc:{value}")
    monkeypatch.setattr(credential_crypto, "decrypt_credential_blob", lambda value: str(value).removeprefix("enc:"))

    futu._sessions = futu.BrokerSessionRegistry("futu")
    return SimpleNamespace(
        client=app.test_client(),
        headers={"Authorization": "Bearer test"},
        fake=fake,
        store=store,
        module=futu,
    )


def test_connect_saves_credential_and_returns_id(futu_http):
    response = futu_http.client.post(
        "/api/futu/connect",
        headers=futu_http.headers,
        json={
            "name": "Futu HK demo",
            "host": "127.0.0.1",
            "port": 11111,
            "trade_env": "demo",
            "trade_market": "HK",
        },
    )
    assert response.status_code == 200
    payload = response.get_json()
    assert payload["success"] is True
    assert payload["data"]["saved"] is True
    assert payload["data"]["credential_id"] == 1
    assert len(futu_http.store) == 1
    assert "unlock_password" not in str(payload)


def test_accounts_lists_saved_rows(futu_http):
    futu_http.client.post(
        "/api/futu/connect",
        headers=futu_http.headers,
        json={"host": "127.0.0.1", "trade_market": "US"},
    )
    response = futu_http.client.get("/api/futu/accounts", headers=futu_http.headers)
    assert response.status_code == 200
    rows = response.get_json()["data"]
    assert rows[0]["id"] == 1
    assert "US" in rows[0]["api_key_hint"]


def test_status_and_account_reconnect_by_credential_id(futu_http):
    futu_http.client.post(
        "/api/futu/connect",
        headers=futu_http.headers,
        json={"host": "127.0.0.1", "trade_market": "HK"},
    )
    futu_http.module._sessions = futu_http.module.BrokerSessionRegistry("futu")
    status = futu_http.client.get(
        "/api/futu/status?credential_id=1",
        headers=futu_http.headers,
    )
    assert status.status_code == 200
    assert status.get_json()["data"]["credential_id"] == 1
    assert status.get_json()["data"]["connected"] is True

    account = futu_http.client.get(
        "/api/futu/account?credential_id=1",
        headers=futu_http.headers,
    )
    assert account.status_code == 200
    assert account.get_json()["data"]["cash"] == 1000


def test_cancel_order_uses_connected_client(futu_http):
    futu_http.client.post(
        "/api/futu/connect",
        headers=futu_http.headers,
        json={"host": "127.0.0.1"},
    )
    response = futu_http.client.delete(
        "/api/futu/order/ord-9?credential_id=1",
        headers=futu_http.headers,
    )
    assert response.status_code == 200
    assert response.get_json()["success"] is True
    assert futu_http.fake.cancelled == ["ord-9"]


def test_connect_blocked_when_local_broker_disabled(app, monkeypatch):
    from app.routes import futu

    monkeypatch.setattr(futu, "is_trading_venue_enabled", lambda venue: True)
    monkeypatch.setattr(futu, "futu_local_broker_allowed", lambda: False)
    monkeypatch.setattr(auth, "verify_token", lambda token: {
        "user_id": 7,
        "_verified_user_role": "user",
    })
    response = app.test_client().post(
        "/api/futu/connect",
        headers={"Authorization": "Bearer test"},
        json={"host": "127.0.0.1"},
    )
    assert response.status_code == 403

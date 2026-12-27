import base64

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from app.routes.openapi_brokers import _request_config
from app.services.openapi_brokers.tiger import TigerClient, TigerConfig, normalize_tiger_private_key


def _generate_rsa_key():
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


def _pem(key, fmt):
    return key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=fmt,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode()


def _body(pem: str) -> str:
    lines = [line.strip() for line in pem.splitlines() if line and not line.startswith("-----")]
    return "".join(lines)


def _pem_armor(label: str, body: str) -> str:
    fence = "-" * 5
    return f"{fence}BEGIN {label}{fence}\n{body}\n{fence}END {label}{fence}"


def _sdk_load_private_key(private_key: str):
    """Reproduce tigeropen 3.7.2 load_private_key()."""
    der_data = base64.b64decode(private_key)
    try:
        return serialization.load_der_private_key(der_data, password=None)
    except (ValueError, TypeError):
        pem = _pem_armor("RSA PRIVATE KEY", private_key)
        return serialization.load_pem_private_key(pem.encode(), password=None)


@pytest.fixture(scope="module")
def rsa_key():
    return _generate_rsa_key()


@pytest.mark.parametrize(
    "builder",
    [
        lambda key: _pem(key, serialization.PrivateFormat.PKCS8),
        lambda key: _pem(key, serialization.PrivateFormat.TraditionalOpenSSL),
        lambda key: _body(_pem(key, serialization.PrivateFormat.PKCS8)),
        lambda key: _body(_pem(key, serialization.PrivateFormat.TraditionalOpenSSL)),
        lambda key: _pem(key, serialization.PrivateFormat.PKCS8).replace("\n", "\\n"),
    ],
)
def test_normalize_tiger_private_key_accepts_pem_and_raw_bodies(rsa_key, builder):
    normalized = normalize_tiger_private_key(builder(rsa_key))
    loaded = _sdk_load_private_key(normalized)
    assert loaded.private_numbers() == rsa_key.private_numbers()
    assert "BEGIN" not in normalized
    assert normalize_tiger_private_key(normalized) == normalized


@pytest.mark.parametrize("value", ["", "pem", "not-a-key", _pem_armor("PUBLIC KEY", "AAAA")])
def test_normalize_tiger_private_key_rejects_invalid_material(value):
    with pytest.raises(ValueError, match="brokerAccounts.tiger.invalidPrivateKey"):
        normalize_tiger_private_key(value)


def test_request_config_accepts_raw_pkcs8_body(rsa_key):
    body = _body(_pem(rsa_key, serialization.PrivateFormat.PKCS8))
    config = _request_config("tiger", {
        "tigerId": "tiger-1",
        "accountId": "account-1",
        "privateKey": body,
        "environment": "paper",
    })
    loaded = _sdk_load_private_key(config["private_key"])
    assert loaded.private_numbers() == rsa_key.private_numbers()
    assert config["environment"] == "paper"


def test_tiger_client_passes_normalized_key_to_sdk(monkeypatch, rsa_key):
    captured = {}

    class FakeConfig:
        def __init__(self, **kwargs):
            self.__dict__.update(kwargs)

    class FakeTradeClient:
        def __init__(self, config):
            captured["private_key"] = config.private_key

        def get_assets(self, **kwargs):
            return [object()]

    client = TigerClient(TigerConfig(
        tiger_id="tiger-1",
        account_id="paper-1",
        private_key=_pem(rsa_key, serialization.PrivateFormat.TraditionalOpenSSL),
        environment="paper",
    ))
    monkeypatch.setattr(client, "_sdk", lambda: {
        "TigerOpenClientConfig": FakeConfig,
        "TradeClient": FakeTradeClient,
    })
    assert client.connect() is True
    loaded = _sdk_load_private_key(captured["private_key"])
    assert loaded.private_numbers() == rsa_key.private_numbers()

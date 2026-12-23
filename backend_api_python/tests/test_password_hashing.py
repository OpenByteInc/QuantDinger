"""Password format, length and malformed-storage regression checks."""

import pytest

from app.services import user_service as users
from app.openapi.schemas.high_risk import (
    ChangePasswordRequestSchema,
    LoginRequestSchema,
    RegisterRequestSchema,
    ResetPasswordRequestSchema,
)


@pytest.mark.parametrize("bcrypt_enabled", [True, False])
@pytest.mark.parametrize("password", ["SecurePass1!", "Aa1" + "x" * 69, "Aa1" + "x" * 70, "Aa1" + "\u5bc6\u7801" * 24])
def test_password_round_trip_and_unique_salts(monkeypatch, bcrypt_enabled, password):
    monkeypatch.setattr(users, "HAS_BCRYPT", bcrypt_enabled)
    service = users.UserService()
    first = service.hash_password(password)
    second = service.hash_password(password)
    assert first != second
    assert password not in first
    assert len(first) <= 255
    expected = "$2b$12$" if bcrypt_enabled and len(password.encode("utf-8")) <= 72 else "pbkdf2_sha256$600000$"
    assert first.startswith(expected)
    assert service.verify_password(password, first)
    assert not service.verify_password(password + "different", first)


@pytest.mark.parametrize("stored", [
    None, 123, {}, "", "0" * 64, "$2b$broken", "pbkdf2_sha256$bad",
    "pbkdf2_sha256$1$" + "a" * 32 + "$" + "b" * 64,
    "pbkdf2_sha256$2000001$" + "a" * 32 + "$" + "b" * 64,
    "pbkdf2_sha256$600000$" + "a" * 32 + "$" + "\u5bc6" * 64,
])
def test_invalid_stored_password_fails_closed(stored):
    assert users.UserService().verify_password("SecurePass1!", stored) is False


@pytest.mark.parametrize("password", [None, 123, ["SecurePass1!"], "\ud800", "A" * 1025])
def test_invalid_new_password_is_rejected_before_hashing(password):
    with pytest.raises(ValueError):
        users.UserService().hash_password(password)


def test_pbkdf2_is_readable_when_bcrypt_availability_changes(monkeypatch):
    service = users.UserService()
    monkeypatch.setattr(users, "HAS_BCRYPT", False)
    hashed = service.hash_password("SecurePass1!")
    monkeypatch.setattr(users, "HAS_BCRYPT", True)
    assert service.verify_password("SecurePass1!", hashed)


def test_bcrypt_unavailable_never_accepts_existing_bcrypt_hash(monkeypatch):
    service = users.UserService()
    hashed = service.hash_password("SecurePass1!")
    monkeypatch.setattr(users, "HAS_BCRYPT", False)
    assert not service.verify_password("SecurePass1!", hashed)


def test_existing_bcrypt_variants_remain_valid():
    service = users.UserService()
    hashed = service.hash_password("SecurePass1!")
    assert service.verify_password("SecurePass1!", hashed.replace("$2b$", "$2a$", 1))


@pytest.mark.parametrize("schema,field", [
    (LoginRequestSchema, "password"), (RegisterRequestSchema, "password"),
    (ResetPasswordRequestSchema, "new_password"), (ChangePasswordRequestSchema, "new_password"),
])
@pytest.mark.parametrize("value", [None, 123, ["SecurePass1!"], "Aa1\ud800xyz", "x" * 1025])
def test_all_typed_password_endpoints_reject_invalid_input(schema, field, value):
    errors = schema().validate({field: value})
    assert field in errors

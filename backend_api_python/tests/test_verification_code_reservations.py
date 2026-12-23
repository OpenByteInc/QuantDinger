"""Code creation reserves email and IP quotas before delivery."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from threading import Barrier, Lock
from unittest.mock import Mock

import pytest
from flask import Flask

from app.services import email_service, security_service
from app.services.email_service import EmailService
from app.services.security_service import SecurityService, VerificationCodeRateLimitError


class TransactionStore:
    """Small READ COMMITTED model with transaction-scoped advisory locks."""
    def __init__(self):
        self.rows = []
        self.locks = {}
        self.mutex = Lock()

    @contextmanager
    def connect(self):
        transaction = Transaction(self)
        try:
            yield transaction
        finally:
            transaction.rollback()


class Transaction:
    def __init__(self, store):
        self.store = store
        self.held = []
        self.pending = []
        self.result = None

    def cursor(self):
        return self

    def execute(self, query, params=()):
        if "pg_advisory_xact_lock" in query:
            with self.store.mutex:
                lock = self.store.locks.setdefault(tuple(params), Lock())
            lock.acquire(timeout=5) or pytest.fail("advisory lock deadlock")
            self.held.append(lock)
        elif "SELECT COUNT" in query:
            field = "email" if "LOWER(email)" in query else "ip"
            with self.store.mutex:
                self.result = {"count": sum(row[field].lower() == params[0] for row in self.store.rows)}
        elif "INSERT INTO qd_verification_codes" in query:
            self.pending.append({"email": params[0], "ip": params[4], "code": params[1]})
        elif "UPDATE qd_verification_codes" not in query:
            raise AssertionError(query)

    def fetchone(self):
        return self.result

    def commit(self):
        with self.store.mutex:
            self.store.rows.extend(self.pending)
        self.rollback()

    def rollback(self):
        self.pending.clear()
        for lock in reversed(self.held):
            lock.release()
        self.held.clear()

    def close(self):
        pass


@pytest.fixture
def reservation_store(monkeypatch):
    store = TransactionStore()
    security = SecurityService()
    security.code_ip_hourly_limit = 1
    monkeypatch.setattr(email_service, "get_db_connection", store.connect)
    monkeypatch.setattr(security_service, "get_db_connection", store.connect)
    monkeypatch.setattr(security_service, "get_security_service", lambda: security)
    return store, security


@pytest.mark.parametrize("same_email", [True, False])
def test_concurrent_requests_cannot_bypass_email_or_ip_quota(reservation_store, same_email):
    store, security = reservation_store
    barrier = Barrier(4)

    def send(index):
        email = " Shared@Example.com " if same_email else f"user{index}@example.com"
        ip = f"203.0.113.{index + 1}" if same_email else "203.0.113.20"
        assert security.can_send_verification_code(email, ip)[0]
        barrier.wait(timeout=5)
        try:
            return EmailService().create_verification_code(email, "login" if index % 2 else "register", ip)[0]
        except VerificationCodeRateLimitError:
            return False

    with ThreadPoolExecutor(max_workers=4) as pool:
        allowed = list(pool.map(send, range(4)))
    assert sum(allowed) == 1
    assert len(store.rows) == 1
    if same_email:
        assert store.rows[0]["email"] == "shared@example.com"


def test_unrelated_emails_and_ips_can_each_reserve(reservation_store):
    store, _ = reservation_store
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(lambda index: EmailService().create_verification_code(
            f"user{index}@example.com", "login", f"203.0.113.{index + 1}",
        )[0], range(4)))
    assert all(results) and len(store.rows) == 4


def test_failed_delivery_keeps_reservation_and_does_not_hold_database_lock(reservation_store, monkeypatch):
    store, _ = reservation_store
    service = EmailService()

    def fail_delivery(*args, **kwargs):
        assert len(store.rows) == 1
        assert all(not lock.locked() for lock in store.locks.values())
        return False, "delivery failed"

    monkeypatch.setattr(service, "send_email", fail_delivery)
    assert service.send_verification_code("user@example.com", "login", "203.0.113.20")[0] is False
    with pytest.raises(VerificationCodeRateLimitError):
        service.send_verification_code("USER@example.com", "reset_password", "203.0.113.21")


def test_database_failure_blocks_code_delivery(monkeypatch):
    @contextmanager
    def unavailable():
        raise RuntimeError("database unavailable")
        yield

    monkeypatch.setattr(email_service, "get_db_connection", unavailable)
    monkeypatch.setattr(security_service, "get_db_connection", unavailable)
    service = EmailService()
    sender = Mock()
    monkeypatch.setattr(service, "send_email", sender)
    assert SecurityService().can_send_verification_code("user@example.com", "203.0.113.20")[0] is False
    assert service.send_verification_code("user@example.com", "login", "203.0.113.20")[0] is False
    sender.assert_not_called()


def test_route_returns_429_when_atomic_reservation_loses_race(monkeypatch):
    from app.routes.auth import send_verification_code

    security = Mock()
    security.verify_turnstile_or_clearance.return_value = (True, "ok")
    security.can_send_verification_code.return_value = (True, "allowed")
    service = Mock()
    service.is_valid_email.return_value = True
    service.send_verification_code.side_effect = VerificationCodeRateLimitError("quota reached")
    monkeypatch.setattr(security_service, "get_security_service", lambda: security)
    monkeypatch.setattr(email_service, "get_email_service", lambda: service)
    app = Flask(__name__)
    with app.test_request_context("/api/auth/send-code", method="POST", json={
        "email": "user@example.com", "type": "login",
    }):
        response = app.make_response(send_verification_code())
    assert response.status_code == 429

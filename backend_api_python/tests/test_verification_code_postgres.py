"""Opt-in verification quota races against independent PostgreSQL connections."""
import os
import re
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier
from uuid import uuid4

import psycopg2
import pytest
from psycopg2 import sql
from psycopg2.pool import ThreadedConnectionPool

from app.services import email_service, security_service
from app.services.email_service import EmailService
from app.services.security_service import SecurityService, VerificationCodeRateLimitError
from app.utils import db_postgres


@pytest.fixture
def quota_db(monkeypatch):
    dsn = os.getenv("QD_TEST_POSTGRES_DSN")
    if not dsn:
        pytest.skip("QD_TEST_POSTGRES_DSN required for isolated verification quota tests")
    schema = "qd_verification_test_" + uuid4().hex
    admin = psycopg2.connect(dsn, connect_timeout=5)
    admin.autocommit = True
    with admin.cursor() as cur:
        cur.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
    pool = ThreadedConnectionPool(1, 8, dsn, connect_timeout=5, options=f"-c search_path={schema}")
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
        table = re.search(r"CREATE TABLE IF NOT EXISTS qd_verification_codes \([\s\S]+?\n\);", migration)
        assert table is not None
        query(table.group())
        monkeypatch.setattr(email_service, "get_db_connection", connect)
        monkeypatch.setattr(security_service, "get_db_connection", connect)
        security = SecurityService()
        security.code_ip_hourly_limit = 1
        monkeypatch.setattr(security_service, "get_security_service", lambda: security)
        yield security, query
    finally:
        pool.closeall()
        with admin.cursor() as cur:
            cur.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema)))
        admin.close()


@pytest.mark.parametrize("same_email", [True, False])
def test_concurrent_code_creation_is_limited_across_database_connections(quota_db, same_email):
    security, query = quota_db
    barrier = Barrier(4)

    def create(index):
        email = " Shared@Example.com " if same_email else f"user{index}@example.com"
        ip = f"203.0.113.{index + 1}" if same_email else "203.0.113.20"
        assert security.can_send_verification_code(email, ip)[0]
        barrier.wait(timeout=10)
        try:
            return EmailService().create_verification_code(email, "login", ip)[0]
        except VerificationCodeRateLimitError:
            return False

    with ThreadPoolExecutor(max_workers=4) as pool:
        decisions = list(pool.map(create, range(4)))
    assert sum(decisions) == 1
    assert query("SELECT COUNT(*) AS count FROM qd_verification_codes")[0]["count"] == 1


def test_expired_quota_allows_a_new_code(quota_db):
    _, query = quota_db
    query(
        """INSERT INTO qd_verification_codes (email, code, type, expires_at, ip_address, created_at)
           VALUES (?, ?, 'login', NOW() - INTERVAL '2 hours', ?, NOW() - INTERVAL '2 hours')""",
        ("USER@example.com", "123456", "203.0.113.20"),
    )
    assert EmailService().create_verification_code("user@example.com", "login", "203.0.113.20")[0]


def test_legacy_mixed_case_email_consumes_cooldown(quota_db):
    _, query = quota_db
    query(
        """INSERT INTO qd_verification_codes (email, code, type, expires_at, ip_address)
           VALUES (?, ?, 'login', NOW() + INTERVAL '10 minutes', ?)""",
        ("USER@example.com", "123456", "203.0.113.20"),
    )
    with pytest.raises(VerificationCodeRateLimitError):
        EmailService().create_verification_code("user@example.com", "reset_password", "203.0.113.21")

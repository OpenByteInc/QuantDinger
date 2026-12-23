from contextlib import contextmanager
from decimal import Decimal
import sqlite3
import json
import time
import hashlib
import hmac
from types import SimpleNamespace

import pytest

from app.services.billing_purchase import quote_purchase, topup_config
from app.services.billing_service import BillingService
import app.services.billing_service as billing_module


@pytest.fixture(autouse=True)
def topup_defaults(monkeypatch):
    for key, value in {"ENABLED": "true", "PER_USD": "500", "MIN_USD": "10", "MAX_USD": "1000"}.items():
        monkeypatch.setenv(f"CREDITS_TOPUP_{key}", value)


@pytest.mark.parametrize("amount,credits", [("10", 5000), (20, 10000), (Decimal("21"), 10500), ("1000", 500000)])
def test_server_quote_boundaries(amount, credits):
    quote = quote_purchase(None, "credits_custom", amount)
    assert quote["credits_once"] == credits
    assert quote["product_type"] == "credits"
    assert quote["duration_days"] == quote["strategy_limit"] == 0
    assert not quote["is_lifetime"]


@pytest.mark.parametrize("amount", [None, "", "NaN", "Infinity", "-Infinity", -1, 0, "9", "1001", "9.99", "1000.01", "10.001", "20.5", 10.01, Decimal("999.99"), True])
def test_invalid_amounts_are_rejected(amount):
    with pytest.raises(ValueError):
        quote_purchase(None, "credits_custom", amount)


def test_config_and_price_are_server_owned(monkeypatch):
    monkeypatch.setenv("CREDITS_TOPUP_PER_USD", "250.25")
    assert quote_purchase(None, "credits_custom", "10")["credits_once"] == 2502.5
    monkeypatch.setenv("CREDITS_TOPUP_MIN_USD", "2000")
    assert not topup_config()["enabled"]
    with pytest.raises(ValueError):
        quote_purchase(None, "credits_custom", "20")


def test_membership_does_not_accept_browser_price():
    with pytest.raises(ValueError, match="custom_amount_not_allowed"):
        quote_purchase(None, "yearly", "10")


@pytest.mark.parametrize("key,value", [("MIN_USD", "10.5"), ("MAX_USD", "999.99"), ("MIN_USD", "0"), ("MAX_USD", "-1")])
def test_topup_limits_must_be_positive_whole_dollars(monkeypatch, key, value):
    monkeypatch.setenv(f"CREDITS_TOPUP_{key}", value)
    assert topup_config() == {"enabled": False}


@pytest.fixture
def ledger(monkeypatch):
    connection = sqlite3.connect(":memory:")
    connection.row_factory = sqlite3.Row
    connection.create_function("NOW", 0, lambda: "2026-12-08T00:00:00")
    # SQLite covers receipt guards and transactions; PostgreSQL owns lock semantics.
    connection.create_function("hashtextextended", 2, lambda *_: 0)
    connection.create_function("pg_advisory_xact_lock", 1, lambda *_: None)
    connection.executescript("""
      CREATE TABLE qd_users (id INTEGER PRIMARY KEY, credits NUMERIC, vip_plan TEXT,
        vip_expires_at TEXT, vip_is_lifetime BOOLEAN, updated_at TEXT);
      CREATE TABLE qd_membership_fulfillments (provider_ref TEXT PRIMARY KEY, user_id INTEGER, plan TEXT, created_at TEXT);
      CREATE TABLE qd_credits_log (user_id INTEGER, action TEXT, amount NUMERIC, balance_after NUMERIC,
        remark TEXT, operator_id INTEGER, reference_id TEXT, created_at TEXT);
      INSERT INTO qd_users VALUES (1, 25, '', NULL, 0, NULL);
      INSERT INTO qd_users VALUES (2, 50, 'yearly', '2027-12-01', 0, NULL);
      INSERT INTO qd_users VALUES (3, 75, 'lifetime', '2126-12-01', 1, NULL);
    """)

    class Cursor:
        def __init__(self):
            self.cur = connection.cursor()

        def execute(self, sql, params=()):
            if sql.startswith("LOCK TABLE qd_billing_plans "):
                return
            self.cur.execute(sql.replace(" FOR UPDATE", ""), tuple(str(p) if isinstance(p, Decimal) else p for p in params))

        def fetchone(self):
            row = self.cur.fetchone()
            return dict(row) if row else None

        def fetchall(self):
            return [dict(row) for row in self.cur.fetchall()]

        def close(self):
            self.cur.close()

    class Database:
        def cursor(self):
            return Cursor()

        def commit(self):
            connection.commit()

        def rollback(self):
            connection.rollback()

    @contextmanager
    def database():
        try:
            yield Database()
        except Exception:
            connection.rollback()
            raise

    monkeypatch.setattr(billing_module, "get_db_connection", database)
    yield connection
    connection.close()


@pytest.mark.parametrize("user_id", [1, 2, 3])
def test_topup_preserves_all_membership_fields_and_is_idempotent(ledger, monkeypatch, user_id):
    before = dict(ledger.execute("SELECT * FROM qd_users WHERE id=?", (user_id,)).fetchone())
    service = BillingService()
    snapshot = quote_purchase(None, "credits_custom", "20")
    monkeypatch.setenv("CREDITS_TOPUP_PER_USD", "1")
    monkeypatch.setattr(service, "get_membership_plans", lambda: pytest.fail("must fulfill the purchased snapshot"))
    for _ in range(2):
        assert service.purchase_membership(user_id, "credits_custom", record_membership_order=False,
            fulfillment_ref=f"test:{user_id}", plan_snapshot=snapshot)[0]
    after = dict(ledger.execute("SELECT * FROM qd_users WHERE id=?", (user_id,)).fetchone())
    assert after["credits"] == before["credits"] + 10000
    for key in ("vip_plan", "vip_expires_at", "vip_is_lifetime"):
        assert after[key] == before[key]
    assert ledger.execute("SELECT COUNT(*) FROM qd_credits_log").fetchone()[0] == 1


def test_credit_ledger_failure_rolls_back_balance_and_fulfillment(ledger):
    ledger.execute("DROP TABLE qd_credits_log")
    service = BillingService()
    ok, _, _ = service.purchase_membership(1, "credits_custom", record_membership_order=False,
        fulfillment_ref="test:failure", plan_snapshot=quote_purchase(None, "credits_custom", "10"))
    assert not ok
    assert ledger.execute("SELECT credits FROM qd_users WHERE id=1").fetchone()[0] == 25
    assert ledger.execute("SELECT COUNT(*) FROM qd_membership_fulfillments").fetchone()[0] == 0


def test_fixed_credit_plan_validation(monkeypatch):
    service = BillingService()
    # Invalid products are rejected before opening a database connection.
    monkeypatch.setattr(billing_module, "get_db_connection", lambda: pytest.fail("unexpected database access"))
    assert service.save_membership_plans([{"code": "test", "price_usd": 20, "product_type": "bad"}])[1] == "invalid_product_type"
    assert service.save_membership_plans([{"code": "test", "price_usd": 20, "product_type": "credits", "credits_once": 0}])[1] == "credits_required_for_topup"
    assert service.save_membership_plans([{"code": "test", "price_usd": 20, "duration_days": 0}])[1] == "duration_required_for_fixed_term_plan"


def test_fixed_credit_pack_uses_purchased_credits_only(ledger):
    snapshot = {"code": "pack", "product_type": "credits", "credits_once": 120000, "price_usd": 200}
    assert BillingService().purchase_membership(2, "pack", fulfillment_ref="test:pack", plan_snapshot=snapshot)[0]
    row = dict(ledger.execute("SELECT * FROM qd_users WHERE id=2").fetchone())
    assert row["credits"] == 120050
    assert row["vip_plan"] == "yearly"
    assert row["vip_expires_at"] == "2027-12-01"


def test_vip_purchase_still_extends_membership_and_awards_bonus(ledger):
    from datetime import datetime, timedelta
    snapshot = {"code": "yearly", "product_type": "membership", "credits_once": 60000,
                "price_usd": 200, "duration_days": 365, "is_lifetime": False, "referral_eligible": False}
    assert BillingService().purchase_membership(2, "yearly", record_membership_order=False,
        fulfillment_ref="test:vip", plan_snapshot=snapshot)[0]
    row = dict(ledger.execute("SELECT * FROM qd_users WHERE id=2").fetchone())
    assert row["credits"] == 60050
    assert row["vip_plan"] == "yearly"
    assert datetime.fromisoformat(row["vip_expires_at"]).date() == (datetime(2027, 12, 1) + timedelta(days=365)).date()


def test_missing_user_does_not_consume_fulfillment_reference(ledger):
    assert not BillingService().purchase_membership(999, "credits_custom", fulfillment_ref="test:missing",
        plan_snapshot=quote_purchase(None, "credits_custom", "10"))[0]
    assert ledger.execute("SELECT COUNT(*) FROM qd_membership_fulfillments").fetchone()[0] == 0


@pytest.fixture
def payment_orders(ledger, monkeypatch):
    import app.services.stripe_payment_service as stripe
    import app.services.usdt_payment.service as crypto

    ledger.executescript("""
      CREATE TABLE qd_stripe_orders (id INTEGER PRIMARY KEY, user_id INTEGER, plan TEXT,
        stripe_session_id TEXT UNIQUE, amount_usd NUMERIC, currency TEXT DEFAULT 'usd',
        status TEXT, paid_at TEXT, expires_at TEXT, purchase_snapshot TEXT, created_at TEXT, updated_at TEXT);
      CREATE TABLE qd_usdt_orders (id INTEGER PRIMARY KEY, user_id INTEGER, plan TEXT, chain TEXT,
        currency TEXT, amount_usdt NUMERIC, amount_suffix NUMERIC, address TEXT, payment_uri TEXT,
        matched_via TEXT, status TEXT, tx_hash TEXT, paid_at TEXT, confirmed_at TEXT, expires_at TEXT,
        purchase_snapshot TEXT, created_at TEXT, updated_at TEXT);
      CREATE UNIQUE INDEX active_amount ON qd_usdt_orders(currency, chain, amount_usdt)
        WHERE status IN ('pending', 'paid');
    """)
    for module in (stripe, crypto):
        monkeypatch.setattr(module, "get_db_connection", billing_module.get_db_connection)
    monkeypatch.setattr(stripe.StripePaymentService, "_ensure_schema", lambda *_: None)
    monkeypatch.setattr(crypto.UsdtPaymentService, "_ensure_schema_best_effort", lambda *_: None)
    return ledger


@pytest.mark.parametrize("currency", ["USDT", "USDC"])
def test_crypto_topup_payment_snapshot_and_transfer_replay(payment_orders, monkeypatch, currency):
    import app.services.usdt_payment.service as crypto

    db = payment_orders
    monkeypatch.setenv(f"{currency}_PAY_ENABLED", "true")
    monkeypatch.setenv(f"{currency}_PAY_ENABLED_CHAINS", "ERC20")
    monkeypatch.setenv(f"{currency}_ERC20_ADDRESS", "0xTestRecipient")
    monkeypatch.setenv(f"{currency}_PAY_CONFIRM_SECONDS", "1")
    monkeypatch.setattr(crypto, "build_amount_with_suffix", lambda amount, **_: (amount + Decimal("0.004321"), Decimal("0.004321")))
    transfer = SimpleNamespace(tx_hash="0xTestTransfer", block_timestamp_ms=int((time.time() - 60) * 1000))
    def watcher(address, amount, created_at, metadata):
        assert amount == Decimal("20.004321")
        assert address == "0xTestRecipient"
        return transfer, "matched"
    monkeypatch.setattr(crypto, "get_watcher", lambda chain: watcher)
    service = crypto.UsdtPaymentService()
    service.billing = BillingService()
    assert service.create_order(2, "credits_custom", "ERC20", currency, "20.5")[1] == "invalid_topup_amount"
    assert db.execute("SELECT COUNT(*) FROM qd_usdt_orders").fetchone()[0] == 0
    ok, _, order = service.create_order(2, "credits_custom", "ERC20", currency, "20")
    assert ok
    assert Decimal(order["amount_usdt"]) == Decimal("20.004321")
    row = dict(db.execute("SELECT * FROM qd_usdt_orders WHERE id=?", (order["order_id"],)).fetchone())
    service._confirm_and_activate(row["id"], 2, "credits_custom", "")
    assert db.execute("SELECT credits FROM qd_users WHERE id=2").fetchone()[0] == 50
    monkeypatch.setenv("CREDITS_TOPUP_PER_USD", "1000")
    service._refresh_one_order(row)
    service._refresh_one_order(row)
    user = dict(db.execute("SELECT * FROM qd_users WHERE id=2").fetchone())
    assert user["credits"] == 10050
    assert user["vip_plan"] == "yearly" and user["vip_expires_at"] == "2027-12-01"
    assert db.execute("SELECT status FROM qd_usdt_orders WHERE id=?", (row["id"],)).fetchone()[0] == "confirmed"
    assert db.execute("SELECT COUNT(*) FROM qd_credits_log").fetchone()[0] == 1
    assert db.execute("SELECT provider_ref FROM qd_membership_fulfillments").fetchone()[0] == f"{currency.lower()}_order:{row['id']}"

    # A completed order releases its amount suffix; its transfer must not pay a new order.
    ok, _, second = service.create_order(2, "credits_custom", "ERC20", currency, "20")
    assert ok and second["order_id"] != row["id"]
    replay = dict(db.execute("SELECT * FROM qd_usdt_orders WHERE id=?", (second["order_id"],)).fetchone())
    service._refresh_one_order(replay)
    assert db.execute("SELECT status FROM qd_usdt_orders WHERE id=?", (replay["id"],)).fetchone()[0] == "pending"
    assert db.execute("SELECT credits FROM qd_users WHERE id=2").fetchone()[0] == 10050


def test_stripe_topup_signed_payment_recovers_after_order_write_failure(payment_orders, monkeypatch):
    import app.services.stripe_payment_service as stripe

    db = payment_orders
    service = stripe.StripePaymentService()
    service.billing = BillingService()
    monkeypatch.setattr(service, "enabled", lambda: True)
    secret = "test-webhook-secret"
    monkeypatch.setenv("STRIPE_WEBHOOK_SECRET", secret)
    response = SimpleNamespace(status_code=200, content=b"{}", json=lambda: {"id": "cs_topup", "url": "https://checkout.test/session"})
    monkeypatch.setattr(stripe.requests, "post", lambda *args, **kwargs: response)
    assert service.create_checkout(2, "credits_custom", amount_usd="20.5")[1] == "invalid_topup_amount"
    assert db.execute("SELECT COUNT(*) FROM qd_stripe_orders").fetchone()[0] == 0
    ok, _, order = service.create_checkout(2, "credits_custom", amount_usd="20")
    assert ok
    session = {"id": "cs_topup", "payment_status": "unpaid", "currency": "usd", "amount_total": 2000,
               "metadata": {"order_id": str(order["order_id"])}}
    def send(event_type="checkout.session.completed"):
        payload = json.dumps({"type": event_type, "data": {"object": session}}).encode()
        timestamp = int(time.time())
        digest = hmac.new(secret.encode(), f"{timestamp}.".encode() + payload, hashlib.sha256).hexdigest()
        return service.handle_webhook(payload, f"t={timestamp},v1={digest}")
    assert send() == (True, "not_paid")
    assert db.execute("SELECT credits FROM qd_users WHERE id=2").fetchone()[0] == 50
    session["payment_status"] = "paid"
    monkeypatch.setenv("CREDITS_TOPUP_PER_USD", "1")
    db.execute("""CREATE TRIGGER fail_order_write BEFORE UPDATE OF status ON qd_stripe_orders
      WHEN NEW.status='paid' BEGIN SELECT RAISE(ABORT, 'simulated order write failure'); END""")
    with pytest.raises(sqlite3.IntegrityError, match="simulated order write failure"):
        send()
    assert db.execute("SELECT credits FROM qd_users WHERE id=2").fetchone()[0] == 10050
    db.execute("DROP TRIGGER fail_order_write")
    db.commit()
    assert send("checkout.session.async_payment_succeeded")[0]
    assert send() == (True, "already_paid")
    user = dict(db.execute("SELECT * FROM qd_users WHERE id=2").fetchone())
    assert user["credits"] == 10050
    assert user["vip_plan"] == "yearly" and user["vip_expires_at"] == "2027-12-01"
    assert db.execute("SELECT COUNT(*) FROM qd_credits_log").fetchone()[0] == 1
    assert db.execute("SELECT status FROM qd_stripe_orders").fetchone()[0] == "paid"


@pytest.fixture
def catalogue(ledger):
    ledger.executescript("""
      CREATE TABLE qd_billing_plans (code TEXT PRIMARY KEY, name TEXT, description TEXT,
        price_usd NUMERIC, duration_days INTEGER, product_type TEXT DEFAULT 'membership',
        credits_once INTEGER, credits_monthly INTEGER, strategy_limit INTEGER,
        referral_eligible BOOLEAN, is_lifetime BOOLEAN, is_active BOOLEAN,
        is_popular BOOLEAN, sort_order INTEGER, stripe_price_id TEXT, updated_at TEXT);
      CREATE TABLE qd_stripe_orders (id INTEGER PRIMARY KEY, plan TEXT, purchase_snapshot TEXT, status TEXT);
      CREATE TABLE qd_usdt_orders (id INTEGER PRIMARY KEY, plan TEXT, purchase_snapshot TEXT, status TEXT);
    """)
    return ledger


@pytest.mark.parametrize("value", ["0.001", "Infinity", "NaN", "9999999999.995", "1e99999999"])
def test_invalid_active_catalogue_price_never_reaches_storage(catalogue, value):
    plan = {"code": "basic", "price_usd": value, "duration_days": 30}
    ok, reason, _ = BillingService().save_membership_plans([plan])
    assert not ok
    assert reason == ("active_plan_price_must_be_positive" if value == "0.001" else "invalid_plan_values")
    assert catalogue.execute("SELECT COUNT(*) FROM qd_billing_plans").fetchone()[0] == 0


def test_catalogue_rounds_consistently_and_rejects_numeric_overflow(catalogue):
    plan = {"code": "basic", "price_usd": "1.005", "duration_days": 30}
    service = BillingService()
    assert service.save_membership_plans([plan])[2]["basic"]["price_usd"] == 1.01
    for value in (float("inf"), 2**31):
        assert service.save_membership_plans([{**plan, "credits_once": value}])[:2] == (False, "invalid_plan_values")


def test_catalogue_persists_distinct_credit_and_vip_products(catalogue):
    ok, _, plans = BillingService().save_membership_plans([
        {"code": "yearly", "product_type": "membership", "price_usd": 200, "duration_days": 365},
        {"code": "pack", "product_type": "credits", "price_usd": 20, "credits_once": 10000,
         "duration_days": 30, "is_lifetime": True, "credits_monthly": 5000, "strategy_limit": 5},
    ])
    assert ok
    assert plans["yearly"]["product_type"] == "membership"
    pack = plans["pack"]
    assert pack["product_type"] == "credits"
    assert pack["duration_days"] == pack["credits_monthly"] == pack["strategy_limit"] == 0
    assert not pack["is_lifetime"]
    assert pack["credits_once"] == 10000


@pytest.mark.parametrize("usage", ["vip", "pending_stripe", "paid_crypto"])
def test_existing_entitlements_prevent_changing_plan_type(catalogue, usage):
    catalogue.execute("INSERT INTO qd_billing_plans (code, product_type, is_active) VALUES ('used', 'membership', 1)")
    if usage == "vip":
        catalogue.execute("UPDATE qd_users SET vip_plan='used' WHERE id=2")
    elif usage == "pending_stripe":
        catalogue.execute("INSERT INTO qd_stripe_orders VALUES (1, 'used', NULL, 'pending')")
    else:
        catalogue.execute("INSERT INTO qd_usdt_orders VALUES (1, 'used', NULL, 'paid')")
    catalogue.commit()
    ok, message, _ = BillingService().save_membership_plans([
        {"code": "used", "product_type": "credits", "price_usd": 20, "credits_once": 10000}
    ])
    assert not ok
    assert message == "plan_type_in_use"
    assert catalogue.execute("SELECT product_type FROM qd_billing_plans WHERE code='used'").fetchone()[0] == "membership"

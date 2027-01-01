from contextlib import contextmanager
from datetime import datetime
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
            self.cur.execute(sql.replace(" FOR UPDATE", ""),
                             tuple(str(p) if isinstance(p, (Decimal, datetime)) else p for p in params))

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
    from datetime import timedelta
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


@pytest.fixture
def manual_orders(payment_orders, monkeypatch):
    from flask import Flask

    from app.routes import user
    from app.utils import auth, db_postgres
    from app.utils.db import get_db_connection

    db = payment_orders
    db.executescript("""
        ALTER TABLE qd_usdt_orders ADD COLUMN admin_note TEXT;
        ALTER TABLE qd_usdt_orders ADD COLUMN manual_confirmed_by INTEGER;
        ALTER TABLE qd_users ADD COLUMN username TEXT;
        ALTER TABLE qd_users ADD COLUMN nickname TEXT;
        ALTER TABLE qd_users ADD COLUMN email TEXT;
        CREATE TABLE qd_billing_plans (code TEXT, name TEXT, product_type TEXT);
    """)
    # Use the real transaction context and nested billing connection on the SQLite ledger.
    database = billing_module.get_db_connection
    monkeypatch.setattr(db_postgres, "get_pg_connection", database)
    monkeypatch.setattr(billing_module, "get_db_connection", get_db_connection)
    monkeypatch.setattr(user, "get_db_connection", database)
    monkeypatch.setattr(user, "_ensure_usdt_admin_columns", lambda: None)
    cte = user._ADMIN_ORDERS_CTE
    for cast in ("::TEXT", "::INTEGER", "::TIMESTAMP"):
        cte = cte.replace(cast, "")
    monkeypatch.setattr(user, "_ADMIN_ORDERS_CTE", cte)
    billing = BillingService()
    monkeypatch.setattr(billing, "is_billing_enabled", lambda: True)
    monkeypatch.setattr(billing_module, "get_billing_service", lambda: billing)
    monkeypatch.setattr(auth, "verify_token", lambda token: {
        "_verified_user_role": "admin" if token != "1" else "user", "user_id": int(token),
    })
    app = Flask(__name__)
    app.add_url_rule("/orders", view_func=user.get_admin_orders)
    app.add_url_rule("/orders/<int:order_id>", view_func=user.manual_confirm_order, methods=["POST"])
    client = app.test_client()

    def create(order_id=1, *, currency="USDT", plan="credits_custom", status="pending", snapshot="default",
               matched_via="amount_suffix", tx_hash="", chain="ERC20"):
        if snapshot == "default":
            snapshot = quote_purchase(None, "credits_custom", "20")
        db.execute("""INSERT INTO qd_usdt_orders
                   (id, user_id, plan, chain, currency, amount_usdt, status, purchase_snapshot, matched_via, tx_hash)
                   VALUES (?, 2, ?, ?, ?, ?, ?, ?, ?, ?)""",
                   (order_id, plan, chain, currency, 20 + order_id / 10000, status,
                    json.dumps(snapshot) if snapshot is not None else None, matched_via, tx_hash))
        db.commit()

    def confirm(order_id=1, tx_hash="0xReceipt", admin=7, **extra):
        return client.post(f"/orders/{order_id}", headers={"Authorization": f"Bearer {admin}"},
                           json={"tx_hash": tx_hash, "note": "verified", **extra})

    def orders():
        response = client.get("/orders", headers={"Authorization": "Bearer 7"})
        assert response.status_code == 200, response.json
        return {row["order_no"]: row for row in response.json["data"]["items"]}

    return SimpleNamespace(db=db, create=create, confirm=confirm, orders=orders, billing=billing)


@pytest.mark.parametrize("currency,status", [("USDT", "pending"), ("USDC", "paid"), ("USDT", "expired")])
def test_manual_topup_uses_snapshot_and_one_receipt_across_admins(manual_orders, monkeypatch, currency, status):
    m = manual_orders
    m.create(currency=currency, status=status)
    monkeypatch.setenv("CREDITS_TOPUP_PER_USD", "1")
    monkeypatch.setattr(m.billing, "get_membership_plans", lambda: pytest.fail("must use checkout snapshot"))
    row = m.orders()[f"{currency}-1"]
    assert row["product_type"] == "credits" and row["credits_once"] == 10000
    assert "purchase_snapshot" not in row and not row["can_retry_fulfillment"]
    first = m.confirm(credits_once=999999, user_id=3, plan="yearly", purchase_snapshot={"credits_once": 1})
    assert first.status_code == 200 and first.json["code"] == 1, first.json
    assert m.confirm(admin=8).json["data"]["already_confirmed"]
    assert not m.orders()[f"{currency}-1"]["can_retry_fulfillment"]
    assert tuple(m.db.execute("SELECT credits, vip_plan, vip_expires_at, vip_is_lifetime FROM qd_users WHERE id=2")
                 .fetchone()) == (10050, "yearly", "2027-12-01", 0)
    assert tuple(m.db.execute("SELECT status, admin_note, manual_confirmed_by, matched_via FROM qd_usdt_orders")
                 .fetchone()) == ("confirmed", "verified", 7, "manual_admin")
    assert [tuple(r) for r in m.db.execute("SELECT action, amount, reference_id FROM qd_credits_log")] == [
        ("credits_topup", 10000, f"{currency.lower()}_order:1")]


@pytest.mark.parametrize("source", ["ledger", "audit"])
def test_manual_confirm_is_atomic_and_retryable(manual_orders, source):
    m = manual_orders
    m.create()
    target = "UPDATE ON qd_usdt_orders" if source == "audit" else "INSERT ON qd_credits_log"
    m.db.executescript(f"""CREATE TRIGGER fail BEFORE {target}
                           BEGIN SELECT RAISE(ABORT, 'private database failure'); END;""")
    response = m.confirm()
    assert response.status_code == 500 and response.json["msg"] == "order_fulfillment_failed"
    assert tuple(m.db.execute("SELECT status, tx_hash, manual_confirmed_by FROM qd_usdt_orders").fetchone()) == (
        "pending", "", None)
    assert m.db.execute("SELECT credits FROM qd_users WHERE id=2").fetchone()[0] == 50
    assert m.db.execute("SELECT COUNT(*) FROM qd_credits_log").fetchone()[0] == 0
    assert m.db.execute("SELECT COUNT(*) FROM qd_membership_fulfillments").fetchone()[0] == 0
    m.db.execute("DROP TRIGGER fail")
    assert m.confirm().json["code"] == 1
    assert m.db.execute("SELECT credits FROM qd_users WHERE id=2").fetchone()[0] == 10050


@pytest.mark.parametrize("receipt", [None, "manual_usdt:1:by_4", "usdc_order:1"])
def test_recover_only_unfulfilled_manual_credit_purchases(manual_orders, receipt):
    m = manual_orders
    m.create(currency="USDC", status="confirmed", matched_via="manual_admin", tx_hash="0xReceipt",
             plan="pack", snapshot={"code": "pack", "product_type": "credits", "credits_once": 2500.5})
    if receipt:
        m.db.execute("INSERT INTO qd_membership_fulfillments VALUES (?, 2, 'pack', NOW())", (receipt,))
        m.db.commit()
    assert m.orders()["USDC-1"]["can_retry_fulfillment"] is (receipt is None)
    assert m.confirm(tx_hash="0xWrong").status_code == 409
    assert m.confirm().json["code"] == m.confirm(admin=8).json["code"] == 1
    assert not m.orders()["USDC-1"]["can_retry_fulfillment"]
    assert m.db.execute("SELECT credits FROM qd_users WHERE id=2").fetchone()[0] == (50 if receipt else 2550.5)


@pytest.mark.parametrize("snapshot", [None, {}, {"product_type": "membership"},
                                     {"product_type": "credits", "credits_once": "NaN"},
                                     {"code": "other", "product_type": "credits", "credits_once": 1}])
def test_invalid_custom_topup_snapshot_fails_closed(manual_orders, snapshot):
    m = manual_orders
    m.create(snapshot=snapshot)
    assert not m.orders()["USDT-1"]["can_retry_fulfillment"]
    assert m.confirm().json["msg"] == "invalid_purchase_snapshot"
    assert m.db.execute("SELECT status FROM qd_usdt_orders").fetchone()[0] == "pending"
    assert m.db.execute("SELECT COUNT(*) FROM qd_membership_fulfillments").fetchone()[0] == 0


def test_manual_admin_guards_and_duplicate_transaction(manual_orders):
    m = manual_orders
    m.create()
    m.create(2, status="cancelled")
    m.create(3)
    assert m.confirm(admin=1).status_code == 403
    assert m.confirm(tx_hash="   ").status_code == 400
    assert m.confirm(2).json["msg"] == "order_cancelled"
    assert m.confirm(4).status_code == 404
    assert m.confirm().json["code"] == 1
    assert m.confirm(3, tx_hash="0xRECEIPT").json["msg"] == "tx_hash_already_used"
    assert m.db.execute("SELECT COUNT(*) FROM qd_credits_log").fetchone()[0] == 1


def test_manual_receipt_blocks_watcher_reuse_even_with_a_different_suffix(manual_orders):
    from app.services.usdt_payment.fulfillment import transfer_claimed

    m = manual_orders
    m.create()
    m.create(2)
    assert m.confirm().json["code"] == 1
    assert transfer_claimed(m.db.cursor(), 2, "ERC20", "USDT", "0xRECEIPT", 20.0002)


def test_solana_receipts_are_case_sensitive(manual_orders):
    m = manual_orders
    m.create(chain="SOL")
    m.create(2, chain="SOL")
    assert m.confirm(tx_hash="Abc").json["code"] == 1
    assert m.confirm(2, tx_hash="Abc").json["msg"] == "tx_hash_already_used"
    assert m.confirm(2, tx_hash="abc").json["code"] == 1


def test_confirmed_membership_and_automatic_topup_are_not_reopened(manual_orders):
    m = manual_orders
    m.create(status="confirmed", tx_hash="0xAuto")
    m.create(2, plan="yearly", status="confirmed", matched_via="manual_admin", tx_hash="0xVIP",
             snapshot={"product_type": "membership", "credits_once": 500, "duration_days": 365})
    assert not any(row["can_retry_fulfillment"] for row in m.orders().values())
    assert m.confirm(tx_hash="0xAuto").json["data"]["already_confirmed"]
    assert m.confirm(2, tx_hash="0xVIP").json["data"]["already_confirmed"]
    assert m.db.execute("SELECT COUNT(*) FROM qd_membership_fulfillments").fetchone()[0] == 0


def test_manual_confirm_after_watcher_grant_updates_status_only(manual_orders):
    m = manual_orders
    m.create(status="paid", tx_hash="0xReceipt")
    m.db.execute("INSERT INTO qd_membership_fulfillments VALUES ('usdt_order:1', 2, 'credits_custom', NOW())")
    m.db.commit()
    assert m.confirm().json["code"] == 1
    assert m.db.execute("SELECT status FROM qd_usdt_orders").fetchone()[0] == "confirmed"
    assert m.db.execute("SELECT COUNT(*) FROM qd_credits_log").fetchone()[0] == 0


@pytest.mark.parametrize("legacy", [False, True])
def test_manual_membership_fulfillment_still_works(manual_orders, monkeypatch, legacy):
    m = manual_orders
    product = {"code": "yearly", "product_type": "membership", "duration_days": 365,
               "credits_once": 500, "referral_eligible": False}
    monkeypatch.setattr(m.billing, "get_membership_plans", lambda: {"yearly": product})
    m.create(plan="yearly", snapshot=None if legacy else product)
    assert m.confirm().json["code"] == 1
    assert m.confirm(admin=8).json["code"] == 1
    row = m.db.execute("SELECT credits, vip_expires_at FROM qd_users WHERE id=2").fetchone()
    assert row["credits"] == 550 and row["vip_expires_at"] != "2027-12-01"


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

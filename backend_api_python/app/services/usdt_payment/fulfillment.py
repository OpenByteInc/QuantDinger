"""Order-scoped fulfillment for automatic and manual stablecoin payments."""
from decimal import Decimal, InvalidOperation

from app.services.billing_purchase import CUSTOM_CREDITS_CODE, decode_snapshot
from app.services.billing_service import BillingError
from app.utils.db import get_db_transaction


# Earlier manual confirmations committed the status before billing and keyed
# receipts by admin. A different admin may have amended the audit fields since.
MISSING_MANUAL_FULFILLMENT_SQL = """
    CASE WHEN o.status = 'confirmed' AND o.matched_via = 'manual_admin'
              AND UPPER(o.currency) IN ('USDT', 'USDC') AND COALESCE(o.tx_hash, '') <> ''
         THEN NOT EXISTS (
             SELECT 1 FROM qd_membership_fulfillments f
             WHERE f.provider_ref = LOWER(o.currency) || '_order:' || CAST(o.id AS TEXT)
                OR substr(f.provider_ref, 1, length('manual_usdt:' || CAST(o.id AS TEXT) || ':by_'))
                    = 'manual_usdt:' || CAST(o.id AS TEXT) || ':by_'
         ) ELSE FALSE END
"""


def purchased_product(plan, raw):
    """Keep legacy subscriptions readable, but never reprice a custom top-up."""
    try:
        product = decode_snapshot(raw)
        if product is None:
            if plan != CUSTOM_CREDITS_CODE and raw in (None, ""):
                return None
            raise ValueError()
        if any(product.get(key, plan) != plan for key in ("code", "plan")):
            raise ValueError()
        if product["product_type"] == "credits":
            credits = Decimal(str(product.get("credits_once")))
            if not credits.is_finite() or credits <= 0:
                raise ValueError()
        elif plan == CUSTOM_CREDITS_CODE:
            raise ValueError()
        return product
    except (ValueError, TypeError, InvalidOperation) as exc:
        raise BillingError("invalid_purchase_snapshot", status=409) from exc


def admin_product_fields(row):
    """Expose only the purchased quantity and actionable recovery state."""
    try:
        product = purchased_product(row["plan"], row.get("purchase_snapshot")) or {}
    except BillingError:
        product = {}
    kind = product.get("product_type") or (
        "credits" if row["plan"] == CUSTOM_CREDITS_CODE else row.get("catalog_product_type") or "membership"
    )
    credits = product.get("credits_once") if kind == "credits" else None
    return {
        "product_type": kind,
        "credits_once": float(credits) if credits is not None else None,
        "can_retry_fulfillment": bool(credits and row.get("missing_manual_fulfillment")),
    }


def fulfill_order(billing, order_id, user_id, plan, currency, product):
    options = {"plan_snapshot": product} if product else {}
    return billing.purchase_membership(
        int(user_id), str(plan), record_membership_order=False,
        fulfillment_ref=f"{currency.lower()}_order:{order_id}", **options,
    )


def receipt_key(chain, tx_hash):
    return tx_hash if chain == "SOL" else tx_hash.lower()


def transfer_claimed(cur, order_id, chain, currency, tx_hash, amount=None):
    """Serialize claims with the watcher. Manual payments can differ from the suffix amount."""
    receipt = receipt_key(chain, tx_hash)
    cur.execute("SELECT pg_advisory_xact_lock(hashtextextended(?, 0))",
                (f"crypto-receipt:{chain}:{currency}:{receipt}",))
    column = "tx_hash" if chain == "SOL" else "LOWER(tx_hash)"
    sql = f"SELECT id FROM qd_usdt_orders WHERE currency=? AND chain=? AND {column}=? AND id<>?"
    params = [currency, chain, receipt, order_id]
    if amount is not None:
        sql += " AND (amount_usdt=? OR matched_via='manual_admin')"
        params.append(amount)
    cur.execute(sql + " LIMIT 1", tuple(params))
    return bool(cur.fetchone())


def confirm_manually(billing, order_id, admin_id, tx_hash, note):
    """Lock in the same order as the watcher, then commit the grant and audit together."""
    with get_db_transaction() as db:
        cur = db.cursor()
        try:
            cur.execute("SELECT chain, currency FROM qd_usdt_orders WHERE id=?", (order_id,))
            payment = cur.fetchone()
            if not payment:
                raise BillingError("order_not_found", status=404)
            chain, currency = payment["chain"].upper(), payment["currency"].upper()
            if currency not in ("USDT", "USDC"):
                raise BillingError("invalid_payment_method", status=400)
            if transfer_claimed(cur, order_id, chain, currency, tx_hash):
                raise BillingError("tx_hash_already_used", status=409)

            cur.execute(
                f"""SELECT o.id, o.plan, o.user_id, o.status, o.purchase_snapshot, o.tx_hash,
                           o.manual_confirmed_by, o.admin_note,
                           {MISSING_MANUAL_FULFILLMENT_SQL} AS missing_manual_fulfillment
                    FROM qd_usdt_orders o WHERE o.id=? AND o.chain=? AND o.currency=? FOR UPDATE""",
                (order_id, chain, currency),
            )
            order = cur.fetchone()
            if not order:
                raise BillingError("order_not_found", status=404)
            status = order["status"]
            if status == "cancelled":
                raise BillingError("order_cancelled", status=400, details={"order_id": order_id, "status": status})
            if status not in ("pending", "paid", "expired", "confirmed"):
                raise BillingError("invalid_order_status", status=409)
            if order["tx_hash"] and receipt_key(chain, order["tx_hash"]) != receipt_key(chain, tx_hash):
                raise BillingError("tx_hash_mismatch", status=409)

            confirmed = status == "confirmed"
            result = {
                "order_id": order_id, "user_id": order["user_id"], "plan": order["plan"],
                "status": "confirmed", "already_confirmed": confirmed,
                "tx_hash": order["tx_hash"] or tx_hash, "admin_note": order["admin_note"] or "",
                "manual_confirmed_by": order["manual_confirmed_by"],
            }
            if confirmed and not order["missing_manual_fulfillment"]:
                return result
            product = purchased_product(order["plan"], order["purchase_snapshot"])
            if confirmed and (product or {}).get("product_type") != "credits":
                return result

            ok, message, _ = fulfill_order(billing, order_id, order["user_id"], order["plan"], currency, product)
            if not ok:
                if message == "invalid_plan":
                    raise BillingError("invalid_plan", status=409)
                raise BillingError("order_fulfillment_failed", status=500)

            cur.execute(
                """UPDATE qd_usdt_orders
                   SET status='confirmed', tx_hash=?, paid_at=COALESCE(paid_at, NOW()),
                       confirmed_at=COALESCE(confirmed_at, NOW()), admin_note=?,
                       manual_confirmed_by=?, matched_via='manual_admin', updated_at=NOW()
                   WHERE id=?""",
                (result["tx_hash"], note or None, admin_id, order_id),
            )
            return {**result, "admin_note": note, "manual_confirmed_by": admin_id}
        finally:
            cur.close()

"""
Billing APIs — membership plans and USDT on-chain payments.

Plan amounts and credits are read from system settings (.env).
Membership activation is triggered only after USDT payment confirmation
(see usdt_payment_service).
"""

from flask import g, jsonify, request
from app.openapi.blueprint import HumanBlueprint as Blueprint
from app.openapi.schemas.high_risk import BillingOrderRequestSchema

from app.utils.auth import login_required, admin_required
from app.utils.logger import get_logger
from app.services.billing_service import get_billing_service
from app.services.billing_purchase import topup_config
from app.services.usdt_payment_service import get_usdt_payment_service
from app.services.stripe_payment_service import get_stripe_payment_service
from app.services.referral_reward_service import get_referral_reward_service

logger = get_logger(__name__)

billing_blp = Blueprint("billing", __name__)


@billing_blp.route('/ai-models', methods=['GET'])
@login_required
def personal_ai_models():
    from app.services.ai_model_selection import available_models
    from app.services.ai_reasoning import normalize_reasoning
    config, channel = available_models()
    return jsonify({'code': 1, 'msg': 'success', 'data': {
        'default_model': channel.get('default_model', ''),
        'billing_enabled': get_billing_service().is_billing_enabled(),
        'revision': config['revision'],
        'models': [{'id': m['id'], 'rates': m['rates'],
                    'reasoning': normalize_reasoning(m.get('reasoning'), channel.get('provider'))}
                   for m in channel.get('models', [])
                   if m.get('enabled') and m.get('usage_verified')],
    }})


@billing_blp.route('/ai-usage', methods=['GET'])
@billing_blp.doc(parameters=[
    {'in': 'query', 'name': 'page', 'schema': {'type': 'integer', 'minimum': 1, 'default': 1},
     'description': 'Page number. Supplying either pagination parameter returns items, total, page and page_size; omitting both preserves the legacy latest-50 array.'},
    {'in': 'query', 'name': 'page_size', 'schema': {'type': 'integer', 'minimum': 1, 'maximum': 100, 'default': 10},
     'description': 'Records per page, capped at 100. Out-of-range pages resolve to the last available page.'},
])
@login_required
def personal_ai_usage():
    """List the signed-in user's AI calls; page/page_size opt into full-history pagination."""
    from app.services.ai_token_admin import usage_statement, usage_pagination_options
    return jsonify({'code': 1, 'msg': 'success', 'data': usage_statement(int(g.user_id), **usage_pagination_options(request.args))})


@billing_blp.route("/plans", methods=["GET"])
@login_required
def get_membership_plans():
    """Get membership plan configuration + current user's billing snapshot."""
    try:
        user_id = getattr(g, "user_id", None)
        svc = get_billing_service()
        plans = svc.get_membership_plans()
        billing_info = svc.get_user_billing_info(user_id) if user_id else {}
        crypto = get_usdt_payment_service()
        methods = []
        if crypto.list_chains("USDT"):
            methods.append({"code": "USDT", "kind": "crypto"})
        if crypto.list_chains("USDC"):
            methods.append({"code": "USDC", "kind": "crypto"})
        topup = topup_config()
        stripe_enabled = get_stripe_payment_service().enabled()
        topup["stripe_enabled"] = stripe_enabled
        if stripe_enabled and (topup["enabled"] or any(float(plan.get("price_usd") or 0) > 0 for plan in plans.values())):
            methods.append({"code": "STRIPE", "kind": "card"})
        safe_plans = {}
        for code, plan in plans.items():
            public_plan = {k: v for k, v in plan.items() if k != "stripe_price_id"}
            public_plan["stripe_enabled"] = bool(stripe_enabled and float(plan.get("price_usd") or 0) > 0)
            safe_plans[code] = public_plan
        return jsonify({"code": 1, "msg": "success", "data": {"plans": safe_plans, "topup": topup, "billing": billing_info, "payment_methods": methods}})
    except Exception as e:
        logger.error(f"get_membership_plans failed: {e}", exc_info=True)
        return jsonify({"code": 0, "msg": str(e), "data": None}), 500


# =========================
# Stablecoin Pay
# =========================


@billing_blp.route("/crypto/chains", methods=["GET"])
@login_required
def crypto_list_chains():
    try:
        currency = str(request.args.get("currency") or "USDT").strip().upper()
        if currency not in ("USDT", "USDC"):
            return jsonify({"code": 0, "msg": "unsupported_currency", "data": None}), 400
        if not get_billing_service().is_billing_enabled():
            return jsonify({"code": 1, "msg": "success", "data": {"chains": [], "billing_enabled": False}})
        chains = get_usdt_payment_service().list_chains(currency)
        return jsonify({"code": 1, "msg": "success", "data": {"chains": chains, "currency": currency, "billing_enabled": True}})
    except Exception as e:
        logger.error("crypto_list_chains failed: %s", e, exc_info=True)
        return jsonify({"code": 0, "msg": str(e), "data": None}), 500


@billing_blp.route("/crypto/create", methods=["POST"])
@login_required
@billing_blp.arguments(BillingOrderRequestSchema, location="json")
def crypto_create_order(data):
    try:
        if not get_billing_service().is_billing_enabled():
            return jsonify({"code": 0, "msg": "billing_disabled", "data": None}), 403
        user_id = getattr(g, "user_id", None)
        ok, msg, out = get_usdt_payment_service().create_order(
            user_id,
            (data.get("plan") or "").strip().lower(),
            chain=(data.get("chain") or "").strip().upper() or None,
            currency=(data.get("currency") or "USDT").strip().upper(),
            amount_usd=data.get("amount_usd"),
        )
        return (jsonify({"code": 1, "msg": "success", "data": out}) if ok else
                (jsonify({"code": 0, "msg": msg, "data": out}), 400))
    except Exception as e:
        logger.error("crypto_create_order failed: %s", e, exc_info=True)
        return jsonify({"code": 0, "msg": str(e), "data": None}), 500


@billing_blp.route("/crypto/order/<int:order_id>", methods=["GET"])
@login_required
def crypto_get_order(order_id: int):
    try:
        user_id = getattr(g, "user_id", None)
        refresh = str(request.args.get("refresh", "1")).lower() in ("1", "true", "yes")
        ok, msg, out = get_usdt_payment_service().get_order(user_id, order_id, refresh=refresh)
        return (jsonify({"code": 1, "msg": "success", "data": out}) if ok else
                (jsonify({"code": 0, "msg": msg, "data": out}), 404))
    except Exception as e:
        logger.error("crypto_get_order failed: %s", e, exc_info=True)
        return jsonify({"code": 0, "msg": str(e), "data": None}), 500


@billing_blp.route("/usdt/chains", methods=["GET"])
@login_required
def usdt_list_chains():
    """List USDT chains that are enabled AND have a receiving address
    configured. Chains without an address are auto-hidden by the backend
    so the frontend chain picker can render the response verbatim.
    """
    try:
        if not get_billing_service().is_billing_enabled():
            return jsonify({"code": 1, "msg": "success", "data": {"chains": [], "billing_enabled": False}})
        chains = get_usdt_payment_service().list_chains("USDT")
        return jsonify({"code": 1, "msg": "success", "data": {"chains": chains, "billing_enabled": True}})
    except Exception as e:
        logger.error(f"usdt_list_chains failed: {e}", exc_info=True)
        return jsonify({"code": 0, "msg": str(e), "data": None}), 500


@billing_blp.route("/usdt/create", methods=["POST"])
@login_required
@billing_blp.arguments(BillingOrderRequestSchema, location="json")
def usdt_create_order(data):
    """Create a USDT membership order.

    Body:
      {
        plan:  dynamic plan code returned by GET /plans,
        chain: "TRC20" | "BEP20" | "ERC20" | "SOL"   # optional; defaults to
                                                     # the first enabled chain
      }
    """
    try:
        user_id = getattr(g, "user_id", None)
        plan = (data.get("plan") or "").strip().lower()
        chain = (data.get("chain") or "").strip().upper() or None
        if not plan:
            return jsonify({"code": 0, "msg": "missing_plan", "data": None}), 400
        if not get_billing_service().is_billing_enabled():
            return jsonify({"code": 0, "msg": "billing_disabled", "data": None}), 403

        ok, msg, out = get_usdt_payment_service().create_order(user_id, plan, chain=chain, currency="USDT", amount_usd=data.get("amount_usd"))
        if ok:
            return jsonify({"code": 1, "msg": "success", "data": out})
        return jsonify({"code": 0, "msg": msg, "data": out}), 400
    except Exception as e:
        logger.error(f"usdt_create_order failed: {e}", exc_info=True)
        return jsonify({"code": 0, "msg": str(e), "data": None}), 500


@billing_blp.route("/usdt/order/<int:order_id>", methods=["GET"])
@login_required
def usdt_get_order(order_id: int):
    """Get my USDT order; refresh chain status by default."""
    try:
        user_id = getattr(g, "user_id", None)
        refresh = str(request.args.get("refresh", "1")).lower() in ("1", "true", "yes")
        ok, msg, out = get_usdt_payment_service().get_order(user_id, order_id, refresh=refresh)
        if ok:
            return jsonify({"code": 1, "msg": "success", "data": out})
        return jsonify({"code": 0, "msg": msg, "data": out}), 404
    except Exception as e:
        logger.error(f"usdt_get_order failed: {e}", exc_info=True)
        return jsonify({"code": 0, "msg": str(e), "data": None}), 500


# =========================
# Stripe Checkout
# =========================


@billing_blp.route("/stripe/create", methods=["POST"])
@login_required
def stripe_create_checkout():
    data = request.get_json(silent=True) or {}
    plan = str(data.get("plan") or "").strip().lower()
    if not get_billing_service().is_billing_enabled():
        return jsonify({"code": 0, "msg": "billing_disabled", "data": None}), 403
    client = str(data.get("client") or "pc").strip().lower()
    ok, msg, out = get_stripe_payment_service().create_checkout(getattr(g, "user_id", None), plan, client=client, amount_usd=data.get("amount_usd"))
    return (jsonify({"code": 1, "msg": "success", "data": out}) if ok else
            (jsonify({"code": 0, "msg": msg, "data": out}), 400))


@billing_blp.route("/stripe/webhook", methods=["POST"])
def stripe_webhook():
    payload = request.get_data(cache=False)
    signature = request.headers.get("Stripe-Signature", "")
    ok, msg = get_stripe_payment_service().handle_webhook(payload, signature)
    return jsonify({"code": 1 if ok else 0, "msg": msg}), (200 if ok else 400)


# =========================
# Admin plan catalogue
# =========================


@billing_blp.route("/admin/plans", methods=["GET"])
@login_required
@admin_required
def admin_get_plans():
    return jsonify({"code": 1, "msg": "success", "data": get_billing_service().get_membership_plans(include_inactive=True)})


@billing_blp.route("/admin/plans", methods=["PUT"])
@login_required
@admin_required
def admin_save_plans():
    payload = request.get_json(silent=True) or {}
    ok, msg, out = get_billing_service().save_membership_plans(payload.get("plans"))
    return (jsonify({"code": 1, "msg": "success", "data": out}) if ok else
            (jsonify({"code": 0, "msg": msg, "data": out}), 400))


@billing_blp.route("/referral-rewards", methods=["GET"])
@login_required
def referral_reward_summary():
    service = get_referral_reward_service()
    page = request.args.get("page", 1, type=int)
    page_size = request.args.get("page_size", 20, type=int)
    return jsonify({"code": 1, "msg": "success", "data": service.summary(int(g.user_id), page=page, page_size=page_size)})


@billing_blp.route("/referral-rewards/withdrawals", methods=["POST"])
@login_required
def create_referral_reward_withdrawal():
    service = get_referral_reward_service()
    ok, msg, out = service.create_withdrawal(int(g.user_id), request.get_json(silent=True) or {})
    return (jsonify({"code": 1, "msg": "success", "data": out}) if ok else
            (jsonify({"code": 0, "msg": msg, "data": out}), 400))


@billing_blp.route("/admin/plans/<string:plan_code>", methods=["DELETE"])
@login_required
@admin_required
def admin_delete_plan(plan_code: str):
    ok, msg, out = get_billing_service().delete_membership_plan(plan_code)
    return (jsonify({"code": 1, "msg": "success", "data": out}) if ok else
            (jsonify({"code": 0, "msg": msg, "data": out}), 400))


@billing_blp.route("/admin/referral-withdrawals", methods=["GET"])
@login_required
@admin_required
def admin_referral_withdrawals():
    status = str(request.args.get("status") or "").strip().lower()
    page = request.args.get("page", 1, type=int)
    page_size = request.args.get("page_size", 50, type=int)
    out = get_referral_reward_service().list_withdrawals(status=status, page=page, page_size=page_size)
    return jsonify({"code": 1, "msg": "success", "data": out})


@billing_blp.route("/admin/referral-withdrawals/<int:withdrawal_id>/review", methods=["POST"])
@login_required
@admin_required
def admin_review_referral_withdrawal(withdrawal_id: int):
    ok, msg, out = get_referral_reward_service().review_withdrawal(
        withdrawal_id,
        int(g.user_id),
        request.get_json(silent=True) or {},
    )
    return (jsonify({"code": 1, "msg": "success", "data": out}) if ok else
            (jsonify({"code": 0, "msg": msg, "data": out}), 400))


# openapi-compat: legacy import name
billing_bp = billing_blp

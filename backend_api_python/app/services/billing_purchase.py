"""Server-owned product quotes shared by card and stablecoin checkout."""
import json
import os
from decimal import Decimal, InvalidOperation, ROUND_DOWN


CUSTOM_CREDITS_CODE = "credits_custom"


def topup_config(settings=None):
    settings = os.environ if settings is None else settings
    try:
        rate = Decimal(settings.get("CREDITS_TOPUP_PER_USD", "500"))
        minimum = Decimal(settings.get("CREDITS_TOPUP_MIN_USD", "10"))
        maximum = Decimal(settings.get("CREDITS_TOPUP_MAX_USD", "1000"))
        if not all(v.is_finite() for v in (rate, minimum, maximum)):
            raise ValueError()
        if not (0 < rate <= 1000000 and 0 < minimum <= maximum <= 1000000):
            raise ValueError()
        if any(v != v.to_integral_value() for v in (minimum, maximum)):
            raise ValueError()
    except (InvalidOperation, ValueError):
        return {"enabled": False}
    return {
        "enabled": settings.get("CREDITS_TOPUP_ENABLED", "true").lower() in ("true", "1", "yes"),
        "code": CUSTOM_CREDITS_CODE,
        "credits_per_usd": float(rate),
        "min_usd": int(minimum),
        "max_usd": int(maximum),
    }


def quote_purchase(billing, code, amount_usd=None):
    if code != CUSTOM_CREDITS_CODE:
        if amount_usd is not None:
            raise ValueError("custom_amount_not_allowed")
        plan = billing.get_membership_plans().get(code)
        if not plan:
            raise ValueError("invalid_plan")
        price = Decimal(str(plan.get("price_usd") or 0))
        if not price.is_finite() or price <= 0:
            raise ValueError("invalid_plan_price")
        return dict(plan, product_type=plan.get("product_type", "membership"))
    config = topup_config()
    if not config["enabled"]:
        raise ValueError("credits_topup_disabled")
    try:
        amount = Decimal(str(amount_usd))
        if not amount.is_finite() or amount <= 0 or amount != amount.to_integral_value():
            raise ValueError()
    except (InvalidOperation, ValueError):
        raise ValueError("invalid_topup_amount") from None
    if not Decimal(str(config["min_usd"])) <= amount <= Decimal(str(config["max_usd"])):
        raise ValueError("topup_amount_out_of_range")
    credits = (amount * Decimal(str(config["credits_per_usd"]))).quantize(Decimal("0.01"), rounding=ROUND_DOWN)
    if credits <= 0:
        raise ValueError("invalid_topup_amount")
    return {
        "code": code, "plan": code, "product_type": "credits",
        "name": "QuantDinger AI Credits", "price_usd": int(amount),
        "credits_once": float(credits), "credits_per_usd": config["credits_per_usd"],
        "credits_monthly": 0, "duration_days": 0, "strategy_limit": 0,
        "is_lifetime": False, "referral_eligible": False, "stripe_price_id": "",
    }


def encode_snapshot(plan):
    return json.dumps(plan, sort_keys=True, separators=(",", ":"))


def decode_snapshot(value):
    if not value:
        return None
    result = json.loads(value) if isinstance(value, str) else value
    if not isinstance(result, dict) or result.get("product_type") not in ("membership", "credits"):
        raise ValueError("invalid_purchase_snapshot")
    return result

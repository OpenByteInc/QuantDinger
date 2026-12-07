import os
from typing import Any, Dict


BILLING_CONFIG_PREFIX = "BILLING_"

DEFAULT_BILLING_CONFIG = {
    "enabled": False,
    "cost_backtest": 30,
}

FEATURE_NAMES = {
    "backtest": "Strategy Backtest",
    "ai_review": "AI Strategy Review",
    "ai_analysis": "AI Analysis",
    "ai_code_gen": "AI Code Generation",
    "ai_copilot_chat": "AI Copilot Chat",
    "ai_copilot_image": "AI Copilot Image Analysis",
    "ai_decision_filter": "AI Decision Filter",
}


def load_billing_config() -> Dict[str, Any]:
    """Read billing switches and feature costs from environment variables."""
    config: Dict[str, Any] = {}
    for key, default_value in DEFAULT_BILLING_CONFIG.items():
        env_key = f"{BILLING_CONFIG_PREFIX}{key.upper()}"
        value = os.getenv(env_key)

        if value is None or value == "":
            config[key] = default_value
        elif isinstance(default_value, bool):
            config[key] = str(value).lower() in ("true", "1", "yes")
        elif isinstance(default_value, int):
            try:
                config[key] = int(value)
            except (ValueError, TypeError):
                config[key] = default_value
        else:
            config[key] = value
    return config


def _float_env(key: str, default: float) -> float:
    try:
        return float(os.getenv(key, str(default)).strip())
    except Exception:
        return float(default)


def _int_env(key: str, default: int) -> int:
    try:
        return int(float(os.getenv(key, str(default)).strip()))
    except Exception:
        return int(default)


def load_membership_plans() -> Dict[str, Any]:
    """Legacy defaults used to seed the database-backed plan catalogue."""
    return {
        "monthly": {
            "plan": "monthly",
            "name": "Monthly",
            "description": "30 days of VIP access",
            "price_usd": _float_env("MEMBERSHIP_MONTHLY_PRICE_USD", 19.9),
            "credits_once": _int_env("MEMBERSHIP_MONTHLY_CREDITS", 500),
            "credits_monthly": 0,
            "duration_days": 30,
            "is_lifetime": False,
            "is_popular": False,
            "sort_order": 10,
        },
        "yearly": {
            "plan": "yearly",
            "name": "Yearly",
            "description": "365 days of VIP access",
            "price_usd": _float_env("MEMBERSHIP_YEARLY_PRICE_USD", 199.0),
            "credits_once": _int_env("MEMBERSHIP_YEARLY_CREDITS", 8000),
            "credits_monthly": 0,
            "duration_days": 365,
            "is_lifetime": False,
            "is_popular": True,
            "sort_order": 20,
        },
        "lifetime": {
            "plan": "lifetime",
            "name": "Lifetime",
            "description": "Lifetime VIP access",
            "price_usd": _float_env("MEMBERSHIP_LIFETIME_PRICE_USD", 499.0),
            "credits_once": 0,
            "credits_monthly": _int_env("MEMBERSHIP_LIFETIME_MONTHLY_CREDITS", 800),
            "duration_days": 0,
            "is_lifetime": True,
            "is_popular": False,
            "sort_order": 30,
        },
    }

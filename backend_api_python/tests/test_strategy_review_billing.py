from app.routes import strategy_review_routes
from app.services.billing_config import load_billing_config


def test_ai_review_fixed_price_removed(monkeypatch):
    monkeypatch.delenv("BILLING_COST_AI_REVIEW", raising=False)
    assert 'cost_ai_review' not in load_billing_config()

    monkeypatch.setenv("BILLING_COST_AI_REVIEW", "25")
    assert 'cost_ai_review' not in load_billing_config()


def test_old_review_charge_and_refund_paths_removed():
    assert not hasattr(strategy_review_routes, '_consume_ai_review_credits')
    assert not hasattr(strategy_review_routes, '_refund_ai_review_credits')

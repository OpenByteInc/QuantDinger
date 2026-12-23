"""Shared lazy service accessors for strategy route modules."""

from app.services.strategy import StrategyService, get_strategy_service as _get_strategy_service


def get_strategy_service() -> StrategyService:
    return _get_strategy_service()

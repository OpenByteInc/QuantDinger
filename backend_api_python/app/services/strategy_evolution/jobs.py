"""Shared durable evolution runner for browser and Agent submissions."""
from .service import StrategyEvolutionService


def run_evolution_job(payload, on_progress=None, *, service=None):
    if payload.get("researchKey"):
        from app.services.backtest_research import run_experiment
        return run_experiment(payload, on_progress)
    request_payload = dict(payload)
    user_id = int(request_payload.pop("__userId"))
    return (service or StrategyEvolutionService()).run(
        user_id=user_id, payload=request_payload, on_progress=on_progress,
    )

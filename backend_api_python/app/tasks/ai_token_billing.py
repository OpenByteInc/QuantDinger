"""Bounded recovery of abandoned model reservations."""
from app.celery_app import celery_app


@celery_app.task(name='quantdinger.tasks.ai_token_reconcile', soft_time_limit=45, time_limit=60)
def ai_token_reconcile():
    from app.services.ai_token_meter import release_stale_holds
    return release_stale_holds()

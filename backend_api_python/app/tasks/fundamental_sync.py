"""Short, resumable units of fundamental synchronization on the maintenance queue."""
from app.celery_app import celery_app


@celery_app.task(name='quantdinger.tasks.fundamental_sync_tick', soft_time_limit=150, time_limit=180)
def fundamental_sync_tick():
    from app.services import fundamental_sync
    from app.services.market.provider_gate import acquire_batch, admit, release_batch

    fundamental_sync.enqueue_scheduled()
    token = acquire_batch()
    if not token:
        return dict(processed=False)
    try:
        processed = bool(admit() and fundamental_sync.run_one())
    finally:
        release_batch(token)
    if processed:
        fundamental_sync_tick.apply_async(countdown=5)
    return dict(processed=processed)

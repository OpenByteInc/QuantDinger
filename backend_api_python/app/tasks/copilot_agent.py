"""Finite research graph ticks; backtests run on their existing queue."""
from app.celery_app import celery_app


@celery_app.task(name='quantdinger.tasks.copilot_advance', soft_time_limit=300, time_limit=330)
def advance_research(task_id, user_id):
    from app.services.copilot_agent.service import advance
    advance(task_id, user_id)


@celery_app.task(name='quantdinger.tasks.copilot_recover')
def recover_research():
    from app.services.copilot_agent import store
    from app.services.copilot_agent.service import dispatch
    for row in store.pending():
        dispatch(row['id'], row['user_id'])

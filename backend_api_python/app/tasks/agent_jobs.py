"""Celery execution for persistent Agent Gateway jobs."""

from __future__ import annotations

import copy
import json
import time

from app.celery_app import celery_app
from app.utils.timeutil import utc_now_naive


SUPPORTED_KINDS = frozenset(
    {
        "backtest",
        "backtest_batch",
        "factor_benchmark",
        "factor_benchmark_human",
        "factor_research",
        "strategy_evolution",
    }
)


def supports_kind(kind: str) -> bool:
    return str(kind or "") in SUPPORTED_KINDS


def _execute(kind: str, payload: dict, on_progress):
    request_payload = copy.deepcopy(payload)
    if kind == "backtest":
        from app.routes.agent_v1.backtests import _run_backtest

        return _run_backtest(request_payload, on_progress)
    if kind == "backtest_batch":
        from app.services.backtest_batch import run_backtest_batch
        return run_backtest_batch(request_payload, on_progress)
    if kind == "factor_benchmark":
        from app.routes.agent_v1.research import _run_factor_benchmark

        return _run_factor_benchmark(request_payload, on_progress)
    if kind == "factor_research":
        from app.routes.backtest_center import _run_factor_research_job

        return _run_factor_research_job(request_payload, on_progress)
    if kind == "factor_benchmark_human":
        from app.routes.backtest_center import _run_factor_benchmark_job

        return _run_factor_benchmark_job(request_payload, on_progress)
    if kind == "strategy_evolution":
        from app.routes.strategy_evolution import _run_evolution_job

        return _run_evolution_job(request_payload, on_progress)

    raise ValueError(f"Unsupported durable agent job kind: {kind}")


@celery_app.task(name="quantdinger.tasks.agent_job", acks_late=True)
def execute_agent_job(job_id: str) -> None:
    from app.utils import agent_jobs

    row = agent_jobs.get_job_for_worker(job_id)
    if row is None:
        raise ValueError(f"Agent job does not exist: {job_id}")
    if row.get("status") in {"succeeded", "failed", "cancelled"}:
        return

    kind = str(row.get("kind") or "")
    if not supports_kind(kind):
        raise ValueError(f"Unsupported durable agent job kind: {kind}")

    if not agent_jobs._set_status(job_id, "running", started_at=utc_now_naive()):
        return
    agent_jobs._publish_progress(job_id, {"phase": "running", "ts": time.time()})
    try:
        request_payload = row.get("request") or {}
        if isinstance(request_payload, str):
            request_payload = json.loads(request_payload)
        def _progress(event):
            if kind == "backtest_batch":
                agent_jobs._record_batch_completion(job_id, event)
            if agent_jobs.is_job_terminated(job_id):
                raise agent_jobs.JobCancelledError("JOB_CANCELLED")
            agent_jobs._publish_progress(job_id, event)

        result = _execute(kind, dict(request_payload), _progress)
        if agent_jobs._set_result(job_id, result):
            agent_jobs._publish_progress(
                job_id,
                {"phase": "succeeded", "ts": time.time()},
                terminal=True,
            )
        else:
            agent_jobs._publish_terminal_state(job_id)
    except agent_jobs.JobCancelledError:
        agent_jobs._publish_terminal_state(job_id)
    except Exception as exc:
        failure = getattr(exc, "details", None)
        event = {"phase": "failed", "error": str(exc)[:500], "ts": time.time()}
        if isinstance(failure, dict):
            event["failure"] = failure
        if agent_jobs._set_failure(job_id, str(exc)):
            agent_jobs._publish_progress(
                job_id,
                event,
                terminal=True,
            )
        else:
            agent_jobs._publish_terminal_state(job_id)
        raise


@celery_app.task(name="quantdinger.tasks.expire_agent_jobs")
def expire_agent_jobs() -> int:
    from app.utils.agent_jobs import expire_billed_jobs

    return expire_billed_jobs()

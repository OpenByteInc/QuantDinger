"""Shared Agent research job limits and durable idempotent submission."""
import os

from flask import request

from app.utils.agent_auth import current_token, current_user_id, with_idempotency
from app.utils.agent_jobs import _job_receipt, count_active_jobs, submit_job
from ._helpers import envelope, error


def queue_research(kind, payload, runner):
    with with_idempotency(kind) as existing:
        if existing:
            return envelope(_job_receipt(existing, duplicate=True), message="idempotent replay")
    user_id = current_user_id()
    token_id = int(current_token().get("id") or 0)
    for filters, setting, default in (
        ({"user_id": user_id}, "AGENT_MAX_CONCURRENT_JOBS_PER_TENANT", "4"),
        ({"user_id": user_id, "agent_token_id": token_id}, "AGENT_MAX_CONCURRENT_JOBS_PER_TOKEN", "2"),
    ):
        cap = max(1, int(os.getenv(setting, default)))
        if count_active_jobs(**filters) >= cap:
            return error(429, "Concurrent research job limit reached", details={"limit": cap}, retriable=True, http=429)
    job = submit_job(user_id=user_id, agent_token_id=token_id, kind=kind,
                     request_payload=payload, runner=runner,
                     idempotency_key=request.headers.get("Idempotency-Key"))
    if job["status"] == "failed":
        return error(503, "AGENT_JOB_DISPATCH_FAILED", details=job, http=503)
    return envelope(job, message="queued", status=202)

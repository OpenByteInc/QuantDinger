"""Shared lifecycle dispatch for authenticated UI and Agent callers."""
from __future__ import annotations

import os
from dataclasses import dataclass

from app.services.strategy import StrategyLimitExceeded
from app.utils.public_errors import public_strategy_error


@dataclass(frozen=True)
class StartResult:
    status_code: int
    message: str
    status: str = ""
    details: dict | None = None
    command_id: int | None = None


def dispatch_strategy_start(strategy_id, user_id, *, service, executor_factory, expected_deployment=None):
    executor = executor_factory()
    timeout = max(0.0, float(os.getenv("STRATEGY_COMMAND_START_WAIT_SEC", "8")))
    options = {"expected_deployment": expected_deployment} if expected_deployment is not None else {}
    try:
        if not service.update_strategy_status(strategy_id, "running", user_id=user_id, **options):
            if expected_deployment is not None:
                return StartResult(409, "Deployment changed. Check strategy status before starting.")
            return StartResult(404, "strategyV2.strategyNotFound")
    except StrategyLimitExceeded as exc:
        return StartResult(409, "strategyV2.strategyLimitExceeded",
                           details={"limit": exc.limit, "running": exc.running})
    except ValueError as exc:
        if str(exc) == "strategyV2.credentialRequired":
            return StartResult(409, "runTools.rebindAccount")
        raise

    if executor.start_strategy(strategy_id):
        running, detail = executor.wait_strategy_running(strategy_id, timeout=timeout)
        if running and detail == "strategyV2.startQueued":
            lookup = getattr(executor, "start_command_id", None)
            command_id = lookup(strategy_id) if callable(lookup) else None
            return StartResult(202, detail, "starting", command_id=command_id if type(command_id) is int else None)
        if running:
            return StartResult(200, "strategyV2.started", "running")
    else:
        detail = str(getattr(executor, "_last_start_failure", "") or "")
    if detail != "strategyV2.startSkipped":
        service.update_strategy_status(strategy_id, "stopped", user_id=user_id)
    return StartResult(409, public_strategy_error(detail, "strategyV2.startFailed"))

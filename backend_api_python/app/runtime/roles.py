"""Explicit process roles for the backend deployment."""

from __future__ import annotations

import os
from enum import Enum


class ProcessRole(str, Enum):
    LEGACY = "legacy"
    API = "api"
    TRADING = "trading"
    SCHEDULER = "scheduler"
    CELERY = "celery"
    KAFKA_AUDIT = "kafka-audit"
    STRATEGY_DISPATCHER = "strategy-dispatcher"
    STRATEGY_EVALUATOR = "strategy-evaluator"


def current_process_role() -> ProcessRole:
    raw = os.getenv("QD_PROCESS_ROLE", ProcessRole.LEGACY.value).strip().lower()
    try:
        return ProcessRole(raw)
    except ValueError as exc:
        allowed = ", ".join(role.value for role in ProcessRole)
        raise RuntimeError(f"Invalid QD_PROCESS_ROLE={raw!r}; expected one of: {allowed}") from exc


def strategy_commands_enabled() -> bool:
    """API workers must never start an unfenced copy of a trading runtime."""
    return current_process_role() is ProcessRole.API

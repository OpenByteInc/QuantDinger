"""Shared decision-filter policy for deployment and execution."""


def filter_enabled(value):
    return str(value).strip().lower() in {"true", "1", "yes", "on"}


def requires_entry_review(enabled, mode, action):
    if mode != "live" or not filter_enabled(enabled) or action.startswith(("close_", "reduce_")):
        return False
    from app.services.ai_decision_filter import ENTRY_ACTIONS

    return action.strip().lower() in ENTRY_ACTIONS

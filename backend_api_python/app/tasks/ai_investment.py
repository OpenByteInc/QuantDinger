"""Claim fresh observations once, outside the trading worker."""
from app.celery_app import celery_app
from app.services.ai_investment_runtime import ACTIVE
from app.services.ai_token_pricing import MeteringError
from app.utils.db_postgres import get_pg_connection, get_pg_transaction
from app.utils.strategy_runtime_logs import append_strategy_log


_SAFE_FAILURES = frozenset({
    "authorization_required",
    "ambiguous_action", "duplicate_field", "duplicate_target", "incomplete_plan", "invalid_level", "below_board_lot",
    "invalid_number", "invalid_plan", "invalid_queries", "invalid_query", "invalid_watch",
    "invalid_target_pct", "invalid_review_minutes", "invalid_drawdown_pct",
    "invalid_watch_value", "missing_plan", "missing_rationale", "outside_universe",
    "overallocated", "research_budget", "review_expired", "unknown_topic", "unmatched_plan",
})


@celery_app.task(name="quantdinger.tasks.scan_investments", ignore_result=True)
def scan_investments():
    with get_pg_connection() as db:
        cur = db.cursor()
        cur.execute(f"""SELECT strategy_id,cycle_id FROM qd_ai_investment_cycles c WHERE state='queued'
                        AND requested_at>=NOW()-INTERVAL '5 minutes' AND {ACTIVE} ORDER BY requested_at LIMIT 50""")
        rows = cur.fetchall()
    for row in rows:
        allocate.delay(row["strategy_id"], row["cycle_id"])


@celery_app.task(name="quantdinger.tasks.investment_headlines", ignore_result=True)
def refresh_headlines(sid, run, request_id, market, keys, waiting=None):
    """The trading worker has no network route or credentials for the research API."""
    from app.services.ai_manager_research import monitored_headlines
    from app.utils.cache import CacheManager

    if waiting:
        from app.services.ai_manager_research import completed_topics

        ready = completed_topics(waiting["topics"])
        if ready:
            CacheManager().set(f"investment:research:{sid}:{run}:{request_id}",
                               {"cycle": waiting["cycle"], "topics": ready}, ttl=300)
    items = monitored_headlines(market, keys) if keys else None
    if items is not None:
        CacheManager().set(f"investment:headlines:{sid}:{run}:{request_id}", items, ttl=300)


@celery_app.task(name="quantdinger.tasks.allocate_investment", ignore_result=True)
def allocate(sid, cycle):
    import json
    from app.services.ai_allocation import decide

    with get_pg_transaction() as db:
        cur = db.cursor()
        cur.execute(f"""UPDATE qd_ai_investment_cycles c SET state='thinking' FROM qd_strategies_trading t
                        WHERE c.strategy_id=%s AND t.id=c.strategy_id AND cycle_id=%s AND state='queued'
                        AND requested_at>=NOW()-INTERVAL '5 minutes' AND {ACTIVE}
                        RETURNING observation,t.trading_config->'ai_investment' AS cfg,t.user_id,
                                  c.run_id,t.execution_mode,c.requested_at,t.trading_config->>'initial_capital' AS capital,
                                  t.exchange_config::jsonb->>'exchange_id' AS venue,
                                  t.exchange_config::jsonb->>'credential_id' AS credential""", (sid, cycle))
        row = cur.fetchone()
    if not row or not row["cfg"]:
        return
    from app.services.ai_investment_audit import account_kind, cohort, evaluate, names_for, observation_dates

    observation, cfg, names = row["observation"], row["cfg"], {}
    capture = observation["audit_capture"] = {}
    try:
        if row.get("execution_mode") == "live" and row.get("venue") == "forthright" and row.get("credential"):
            from app.services.openapi_brokers.forthright_authorization import authorization_block_reason
            if authorization_block_reason(user_id=row["user_id"], credential_id=row["credential"]):
                raise ValueError("authorization_required")
        if row["cfg"].get("frequency") == "adaptive":
            from functools import partial
            from app.services.ai_investment_journal import recall, snapshot
            from app.services.ai_investment_memory import experience

            observation["account_kind"] = account_kind(row)
            observation["cohort"] = cohort(cfg, observation, observation["account_kind"], row.get("capital"))
            observation["sessions"] = observation_dates(cfg.get("market"), observation.get("features", {}),
                                                          row["requested_at"])
            with get_pg_connection() as db:
                keys = set(observation.get("pool_members") or observation.get("eligible", []))
                names = names_for(db.cursor(), cfg.get("market"), keys | set(observation.get("weights", {})))
                observation["instrument_names"] = names
                row["observation"]["experience"] = experience(
                    db.cursor(), sid, row["user_id"], row["run_id"], row["execution_mode"])
                scope = (row["run_id"], sid, row["user_id"])
                observation["journal"] = snapshot(db.cursor(), scope, row["execution_mode"], observation, row["requested_at"])
            observation["recall"] = partial(recall, scope, row["execution_mode"])
            observation["requested_at"] = row["requested_at"].timestamp()
        # The mailbox overwrites its cycle on each review. Keep attribution in the durable meter key.
        result = decide(row["user_id"], row["cfg"], row["observation"], f"ai-invest-{sid}-{cycle}")
        if result.get("learning"):
            result["learning_mode"] = row["execution_mode"]
        status = "ready"
        notes = result["notes"]
    except Exception as exc:
        from app.services.llm import LLMAPIError

        cause = "insufficient_credits" if "insufficient_credits" in str(exc) else type(exc).__name__
        if isinstance(exc, LLMAPIError):
            cause = "output_limit" if exc.error_type == "max_tokens_exceeded" else "LLMAPIError"
            if cause == "LLMAPIError" and type(exc.status_code) is int and 400 <= exc.status_code < 600:
                cause += "_" + str(exc.status_code)
        if isinstance(exc, MeteringError) and exc.public_code.startswith("meter_"):
            cause = exc.public_code
        if not isinstance(exc, LLMAPIError) and isinstance(exc, (ValueError, TimeoutError)) and str(exc) in _SAFE_FAILURES:
            cause = str(exc)
        result, status = {"failure": cause}, "failed"
        if "failure_streak" in row["observation"]:
            result["failure_streak"] = min(5, 1 + row["observation"]["failure_streak"])
            from app.services.ai_investment_usage import _issue

            if _issue(cause) in {"scope", "budget", "invalidPlan", "outputLimit", "lotSize"}:
                result["invalid_streak"] = min(5, 1 + row["observation"].get("invalid_streak", 0))
        notes = [f"AI review skipped ({cause}). No AI orders. Independent risk checks remain enabled."]
    if cfg.get("frequency") == "adaptive":
        if status == "failed":
            result["research_limits"] = capture.get("research_limits", observation.get("research_limits", []))
            result["queries"] = capture.get("queries", [])
        if capture.get("inputs"):
            result["input_receipts"] = capture["inputs"]
        result["audit"] = evaluate(observation, cfg, result, names, row["requested_at"])
    with get_pg_transaction() as db:
        cur = db.cursor()
        cur.execute(f"""UPDATE qd_ai_investment_cycles c SET state=CASE WHEN requested_at<NOW()-INTERVAL '5 minutes'
                        THEN 'discarded' ELSE %s END,decision=%s WHERE strategy_id=%s AND cycle_id=%s
                        AND state='thinking' AND {ACTIVE} RETURNING state""",
                    (status, json.dumps(result, allow_nan=False), sid, cycle))
        done = cur.fetchone()
        if done:
            from app.services.ai_investment_usage import record_review

            record_review(sid, cycle, row, result, done["state"], cur=cur)
    if done:
        if done["state"] == "ready":
            from app.services.ai_investment_wakeup import notify_ready

            notify_ready(sid, row["run_id"], cycle)
        if done["state"] == "discarded":
            notes = ["AI allocation expired"]
        for note in notes:
            append_strategy_log(sid, "info" if done["state"] == "ready" else "warning",
                                f"[AI · {row['cfg']['model']}] {note}")

"""Private, bounded review history and actual ledger outcomes. No model access here."""
import json
import re
from decimal import Decimal


def remember(cur, row):
    """Run in the transaction consuming a validated plan, including explicit holds."""
    plan = row["decision"]
    observation = row["observation"]
    tracked = dict.fromkeys([*(t["symbol"] for t in plan["targets"]), *plan.get("watch", {}),
                             *plan.get("price_levels", {}),
                             *observation.get("weights", {}),
                             *(key for key, _ in plan.get("rationale", []))])
    delayed = set(observation.get("close_only", ()))
    prices = observation.get("prices", {})
    record = dict(
        holdings_pct={k: round(v, 3) for k, v in observation.get("weights", {}).items()},
        levels=plan.get("price_levels", {}), evidence_status=plan.get("queries", [])[:16],
        source_status=plan.get("source_status", {}),
        cycle=row["cycle_id"], at=row["requested_at"].isoformat(), equity=observation["equity"],
        action=plan["action"], thesis=plan["outlook"][:400],
        review_focus=plan.get("review_focus"), next_test=plan.get("next_test"),
        reference_prices={k: prices[k] for k in list(tracked)[:24] if k in prices and k not in delayed},
        targets=[(t["symbol"], t["pct"]) for t in plan["targets"]][:24],
        rationale=[[s, text[:900]] for s, text in plan.get("rationale", [])[:12]],
    )
    if plan.get("learning"):
        from app.services.ai_investment_journal import persist

        persist(cur, row)
        if plan["learning"].get("test"):
            record["test_due"] = plan["learning"]["test"]["due"]
    if plan.get("deferred"):
        record["deferred"] = plan["deferred"][:24]
    if plan.get("review_of_previous"):
        record["review_of_previous"] = plan["review_of_previous"]
    if plan.get("review_due"):
        record["review_due"] = plan["review_due"]
    month = record["at"][:7]
    checkpoint = {k: record[k] for k in ("at", "equity", "action", "thesis", "review_focus", "next_test")}
    checkpoint["symbols"] = list(tracked)[:12]
    checkpoint["review_of_previous"] = record.get("review_of_previous")
    cur.execute("""
        INSERT INTO strategy_runtime_state (strategy_run_id, strategy_id, state_key, state_json)
        VALUES (%s,%s,'ai_manager_reviews',%s::jsonb)
        ON CONFLICT (strategy_run_id,strategy_id,state_key) DO UPDATE SET
            state_json=jsonb_build_object(
                'plans', EXCLUDED.state_json->'plans' || ((strategy_runtime_state.state_json->'plans') - 15),
                'lessons', CASE WHEN EXCLUDED.state_json->'lessons' <> '[]'::jsonb
                    THEN EXCLUDED.state_json->'lessons' ||
                         (COALESCE(strategy_runtime_state.state_json->'lessons','[]'::jsonb) - 11)
                    ELSE COALESCE(strategy_runtime_state.state_json->'lessons','[]'::jsonb) END,
                'months', COALESCE(strategy_runtime_state.state_json->'months','{}'::jsonb) ||
                          (EXCLUDED.state_json->'months'),
                'first', COALESCE(strategy_runtime_state.state_json->'first', EXCLUDED.state_json->'first')),
            version=strategy_runtime_state.version+1, updated_at=NOW()
    """, (row["run_id"], row["strategy_id"], json.dumps({
        "plans": [record], "first": checkpoint, "months": {month: checkpoint},
        "lessons": [record["review_of_previous"]] if record.get("review_of_previous") else []},
        allow_nan=False)))


def _milestones(records, plans):
    """Recall the origin, earlier decisions on current names and spaced checkpoints."""
    recent = {p.get("at") for p in plans}
    names = {k for p in plans for k in p.get("reference_prices", {})}
    older = {p["at"]: p for r in records for p in [r.get("first"), *(r.get("months") or {}).values()]
             if p and p.get("at") and p["at"] not in recent}
    dates = sorted(older)
    if not dates:
        return []
    related = [d for d in reversed(dates) if names.intersection(older[d].get("symbols", []))]
    wanted = [dates[0], *related[:2], dates[-1], dates[len(dates) // 2], dates[len(dates) // 4]]
    return [older[d] for d in dict.fromkeys(wanted)]


def _lifetime(cur, table, run, sid, uid):
    """Summarize all actual fills without sending the full ledger to the model."""
    cur.execute(f"""
        WITH fills AS (
            SELECT to_char(f.created_at,'YYYY-MM') AS period, f.commission_quote AS fee,
                   CASE WHEN f.type IN ('close_long','reduce_long','sell') THEN f.profit END AS pnl
              FROM {table} f JOIN strategy_runs r ON r.id=f.strategy_run_id
               AND r.strategy_id=f.strategy_id AND r.user_id=f.user_id
              JOIN strategy_runs current_run ON current_run.id=%s AND current_run.strategy_id=r.strategy_id
               AND current_run.user_id=r.user_id AND current_run.credential_id=r.credential_id
               AND current_run.account_id=r.account_id AND current_run.exchange_id=r.exchange_id
               AND current_run.market_type=r.market_type
             WHERE f.strategy_id=%s AND f.user_id=%s AND r.id<=current_run.id
        )
        SELECT period, COUNT(*) AS fills, COUNT(pnl) AS realized_exits,
               COUNT(*) FILTER (WHERE pnl>0) AS positive_exits, COUNT(*) FILTER (WHERE pnl<0) AS negative_exits,
               COALESCE(SUM(pnl),0)::float AS gross_realized, COALESCE(SUM(fee),0)::float AS known_fees,
               COUNT(*)-COUNT(fee) AS unknown_fees
          FROM fills GROUP BY GROUPING SETS ((), (period)) ORDER BY period DESC NULLS FIRST
    """, (run, sid, uid))
    total, *months = [dict(r) for r in cur.fetchall()]
    total.pop("period")
    if not months:
        return {"lifetime": total}
    extrema = [min(months, key=lambda m: m["gross_realized"]), max(months, key=lambda m: m["gross_realized"])]
    selected = {m["period"]: m for m in [*months[:6], *extrema, months[-1]]}
    return {"lifetime": total, "months": list(selected.values())}


def _link_earlier_fills(cur, sid, rows, refs, plans):
    """Recall only archived plans tied to the recent, account-scoped ledger by exact intent."""
    wanted = {(r["strategy_run_id"], r["origin"]) for r in rows[:20]
              if r.get("origin") and (r.get("strategy_run_id"), r["origin"]) not in refs}
    if not wanted:
        return
    cur.execute("""
        SELECT strategy_run_id, payload_json->>'cycle' AS cycle, payload_json->>'at' AS at,
               payload_json->>'action' AS action, left(payload_json->>'outlook', 300) AS thesis,
               payload_json->'targets' AS targets
          FROM strategy_runtime_events
         WHERE strategy_id=%s AND event_type='ai_investment_review'
           AND strategy_run_id=ANY(%s) AND payload_json->>'cycle'=ANY(%s)
           AND payload_json->>'state'='ready'
    """, (sid, sorted({r for r, _ in wanted}), sorted({c for _, c in wanted})))
    archive = {(p["strategy_run_id"], p["cycle"]): p for p in cur.fetchall()}
    for r in rows[:20]:
        key = (r.get("strategy_run_id"), r.get("origin"))
        if key in refs or key not in wanted or key not in archive:
            continue
        p = archive[key]
        refs[key] = len(plans) + 1
        plans.append(dict(plan_number=refs[key], **({"plan_ref": p["cycle"][-12:]} if re.fullmatch("[0-9a-f]{32}", p["cycle"]) else {}), at=p["at"], action=p["action"], thesis=p["thesis"],
                          targets=(p["targets"] or [])[:24], archived=True))


def experience(cur, sid, uid, run, mode):
    """Use only the same owner's strategy and account, even across worker restarts."""
    cur.execute("""
        SELECT s.strategy_run_id, s.state_json->'plans' AS plans, s.state_json->'first' AS first,
               s.state_json->'lessons' AS lessons,
               s.state_json->'months' AS months FROM strategy_runtime_state s
        JOIN strategy_runs r ON r.id=s.strategy_run_id AND r.strategy_id=s.strategy_id
        JOIN strategy_runs current_run ON current_run.id=%s AND current_run.strategy_id=r.strategy_id
          AND current_run.user_id=r.user_id AND current_run.credential_id=r.credential_id
          AND current_run.exchange_id=r.exchange_id AND current_run.market_type=r.market_type
          AND current_run.account_id=r.account_id
        WHERE s.strategy_id=%s AND r.user_id=%s AND r.id<=current_run.id AND s.state_key='ai_manager_reviews'
        ORDER BY r.id DESC
    """, (run, sid, uid))
    records = cur.fetchall()
    recent = [(row.get("strategy_run_id"), p) for row in records for p in row["plans"]][:8]
    plans = [dict(p) for _, p in recent]
    from app.services.ai_investment_feedback import outcomes

    executions = outcomes(cur, uid, sid, [p.get("cycle") for p in plans])
    refs = {}
    for index, plan in enumerate(plans, 1):
        plan["plan_number"] = index
        cycle = plan.pop("cycle", None)
        if re.fullmatch("[0-9a-f]{32}", cycle or ""):
            plan["plan_ref"] = cycle[-12:]
        if cycle in executions:
            plan["execution"] = executions[cycle]
        if cycle:
            refs[recent[index - 1][0], cycle] = index
    table = {"signal": "qd_strategy_virtual_trades", "live": "qd_strategy_trades"}[mode]
    history = _lifetime(cur, table, run, sid, uid)
    cur.execute(f"""
        SELECT f.strategy_run_id,f.symbol,f.type,f.price,f.amount,f.profit,f.commission_quote,f.close_reason,f.created_at,
               substring(i.client_order_id from '^ai-([0-9a-f]{{32}})-[0-9]+$') AS origin
        FROM {table} f LEFT JOIN strategy_order_intents i ON i.id=f.order_intent_id
          AND i.strategy_run_id=f.strategy_run_id AND i.strategy_id=f.strategy_id
        JOIN strategy_runs r ON r.id=f.strategy_run_id
          AND r.user_id=f.user_id AND r.strategy_id=f.strategy_id
        JOIN strategy_runs current_run ON current_run.id=%s AND current_run.strategy_id=r.strategy_id
          AND current_run.user_id=r.user_id AND current_run.credential_id=r.credential_id
          AND current_run.exchange_id=r.exchange_id AND current_run.market_type=r.market_type
          AND current_run.account_id=r.account_id
        WHERE f.strategy_id=%s AND f.user_id=%s AND r.id<=current_run.id
        ORDER BY f.id DESC LIMIT 100
    """, (run, sid, uid))
    rows = [dict(r) for r in cur.fetchall()]
    _link_earlier_fills(cur, sid, rows, refs, plans)
    for r in rows:
        origin = r.pop("origin")
        r["plan_number"] = refs.get((r.get("strategy_run_id"), origin))
        if r["plan_number"] and re.fullmatch("[0-9a-f]{32}", origin or ""):
            r["plan_ref"] = origin[-12:]
    return {"accepted_plans_not_fills": plans, "milestones": _milestones(records, plans),
            "manager_assessments_not_facts": [lesson for r in records for lesson in (r.get("lessons") or [])][:6],
            **history, **summarize(rows)}


def with_outcomes(history, state):
    """Quote moves are comparisons only. Only the ledger can establish a realized result."""
    delayed = set(state["close_only"])
    plans = []
    for original in history.get("accepted_plans_not_fills", []):
        plan = dict(original)
        before = plan.pop("reference_prices", {})
        if plan.get("holdings_pct"):
            plan["held_pct_now"] = {key: round(state.get("weights", {}).get(key, 0), 3)
                                    for key in plan["holdings_pct"]}
        met = [
            [key, side] for key, bounds in plan.get("levels", {}).items()
            if key not in delayed and state["prices"].get(key, 0) > 0
            for side, price in bounds.items()
            if (side == "below" and state["prices"][key] <= price)
            or (side == "above" and state["prices"][key] >= price)
        ]
        if met:
            plan["levels_met_now"] = met
        plan["quote_change_pct_not_pnl"] = {
            k: round(100 * (state["prices"][k] / price - 1), 3)
            for k, price in before.items()
            if price > 0 and k not in delayed and state["prices"].get(k, 0) > 0
        }
        plans.append(plan)
    result = {**history, "accepted_plans_not_fills": plans}
    if plans:
        due = plans[0].get("review_due")
        if not due and not plans[0].get("test_due") and plans[0].get("next_test") and plans[0].get("at"):
            due = dict(test=plans[0]["next_test"], at=plans[0]["at"])
        if due:
            source = next((p for p in plans if p.get("at") == due["at"]), {})
            number = source.get("plan_number")
            fills = [f for f in history.get("latest_fills", []) if number and f.get("plan_number") == number]
            result["review_due"] = dict(due, plan_number=number, matching_recent_fills=fills[:8],
                                        execution=source.get("execution", []),
                                        quote_change_pct_not_pnl=source.get("quote_change_pct_not_pnl", {}))
    return result


def summarize(rows):
    gross, fees = Decimal(0), Decimal(0)
    exits, missing_fees, wins, losses = 0, 0, 0, 0
    by_symbol, fills = {}, []
    for r in rows:
        fee = r["commission_quote"]
        if fee is None:
            missing_fees += 1
        else:
            fees += Decimal(str(fee))
        realized = None
        if r["type"] in ("close_long", "reduce_long", "sell") and r["profit"] is not None:
            pnl = Decimal(str(r["profit"]))
            realized = float(pnl)
            gross += pnl
            exits += 1
            wins += int(pnl > 0)
            losses += int(pnl < 0)
            stats = by_symbol.setdefault(r["symbol"], [0, 0.0])
            stats[0] += 1
            stats[1] = round(stats[1] + realized, 8)
        if len(fills) < 20:
            fills.append(dict(plan_number=r.get("plan_number"), **({"plan_ref": r["plan_ref"]} if r.get("plan_ref") else {}), symbol=r["symbol"], side=r["type"], at=r["created_at"].isoformat(),
                              price=float(r["price"]), amount=float(r["amount"]), gross=realized,
                              fee=None if fee is None else float(fee), exit_reason=(r["close_reason"] or "")[:80]))
    return dict(latest_fills=fills, window=dict(
        fills=len(rows), realized_exits=exits, positive_exits=wins, negative_exits=losses,
        gross_realized=float(gross), known_fees=float(fees), unknown_fees=missing_fees,
        realized_less_window_fees=None if missing_fees else float(gross - fees),
        exits_and_gross_by_symbol=by_symbol,
    ))

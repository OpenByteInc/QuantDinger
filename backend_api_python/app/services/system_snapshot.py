"""Read-only evidence shared by chat and the Agent Gateway. No venue calls."""
from __future__ import annotations

import re
import time
from datetime import datetime, timezone

from app.services.asset_overview.evidence import position_facts, scope_facts, stale_snapshot
from app.services.asset_overview.storage import decode
from app.services.strategy_runtime.health import load_runtime_health
from app.utils.db import get_db_connection

PAGE_SIZE = 20
ACTIVE_STRATEGY = ("pending", "processing", "submitted", "sent", "open", "syncing", "reconciling")
# A dispatched signal may only be a notification. Check its virtual order, never infer a venue order.
STRATEGY_ROWS = """(
    SELECT po.id, po.user_id, po.strategy_id, po.symbol, po.order_type, po.created_at,
           po.execution_mode, po.market_type, po.signal_type, po.amount, po.price, po.updated_at,
           po.status AS queue_status, COALESCE(vo.fill_qty, po.filled) AS filled,
           COALESCE(vo.fill_price, po.avg_price) AS avg_price,
           CASE WHEN vo.id IS NOT NULL THEN vo.status
                WHEN po.execution_mode='signal' AND po.status='sent' THEN 'signal_sent_unverified'
                ELSE po.status END AS status
      FROM pending_orders po LEFT JOIN qd_strategy_virtual_orders vo
        ON po.execution_mode='signal' AND vo.pending_order_id=po.id
        AND vo.user_id=po.user_id AND vo.strategy_id=po.strategy_id
) AS strategy_orders"""
VIEWS = {
    "system": (),
    "assets": ("scope", "page", "symbol", "market"),
    "runtime": ("strategy_id", "page"),
    "orders": ("source", "window", "strategy_id", "page"),
}
CHOICES = {
    "scope": ("live", "paper", "both"),
    "source": ("strategy", "quick", "agent_paper"),
    "window": ("active", "recent"),
}
ARGUMENTS = {
    "view": "required: system (overview), assets, runtime or orders",
    "scope": "assets only: live, paper or both (default both)",
    "symbol": "assets only: optional exact holding symbol, e.g. BTC/USDT. Omits unrelated balances and portfolio totals.",
    "market": "optional market with symbol, e.g. Crypto, USStock or HKStock",
    "strategy_id": "optional deployed strategy ID from runtime, for runtime or strategy orders only",
    "source": "orders only: strategy (default), quick or agent_paper",
    "window": "orders only: active (default) or recent (includes terminal statuses)",
    "page": "optional 1-based detail page, follow next_page",
}


def validate(args):
    view = args.get("view")
    if not isinstance(view, str) or view not in VIEWS or set(args) - {"view", *VIEWS[view]}:
        raise ValueError("invalid_arguments")
    for key, choices in CHOICES.items():
        if key in args and args[key] not in choices:
            raise ValueError("invalid_arguments")
    for key, bound in (("page", 10000), ("strategy_id", 2147483647)):
        if key in args and (type(args[key]) is not int or not 1 <= args[key] <= bound):
            raise ValueError("invalid_arguments")
    if "strategy_id" in args and args.get("source", "strategy") != "strategy":
        raise ValueError("invalid_arguments")
    if "market" in args and "symbol" not in args:
        raise ValueError("invalid_arguments")
    for key, pattern in (("symbol", r"[A-Za-z0-9^][A-Za-z0-9. /_:=+^@-]{0,63}"), ("market", r"[A-Za-z][A-Za-z0-9]{0,31}")):
        if key in args and (not isinstance(args[key], str) or not re.fullmatch(pattern, args[key])):
            raise ValueError("invalid_arguments")
    return args


def _holding_symbol(market, symbol):
    code = symbol.strip().upper()
    if market.lower() == "hkstock":
        hk = re.fullmatch(r"(?:HK\.?)?([0-9]{1,5})(?:\.HK)?", code)
        if hk:
            return hk.group(1).zfill(5)
    return code


def _page(rows, page):
    return {"items": rows[:PAGE_SIZE], "page": page, "next_page": page + 1 if len(rows) > PAGE_SIZE else None}


def _assets(cur, uid, now, args):
    cur.execute("SELECT version, snapshot, config->'accounts' AS accounts FROM qd_asset_books WHERE user_id=%s", (uid,))
    row = cur.fetchone()
    if not row:
        return {"status": "not_initialized"}
    snap = decode(row["snapshot"])
    if not snap or snap.get("version") != row["version"]:
        return {"status": "pending"}
    cur.execute("SELECT id, exchange_id FROM qd_exchange_credentials WHERE user_id=%s", (uid,))
    providers = {r["id"]: r["exchange_id"] for r in cur.fetchall()}
    bindings = {a["id"]: providers.get(a.get("credential")) for a in decode(row["accounts"]) or []}
    stamp = snap.get("at")
    result = {"status": "ok" if snap.get("accounts") else "empty", "as_of": stamp,
              "as_of_utc": datetime.fromtimestamp(stamp, timezone.utc).isoformat() if stamp else None,
              "stale": stale_snapshot(stamp, now), "currency": "USD",
              "valuation": "USD totals and value/pnl/notional. Native cost/mark. Notional is exposure only."}
    positions, accounts = [], []
    symbol = args.get("symbol")
    market = args.get("market", "").lower()
    if symbol:
        result["filter"] = {k: args[k] for k in ("symbol", "market") if k in args}
    for scope in ("live", "paper"):
        if args.get("scope", "both") not in ("both", scope):
            continue
        group = [a for a in snap.get("accounts", []) if a["paper"] == (scope == "paper")]
        if not group:
            result[scope] = {"account_count": 0, "status": "empty"}
            continue
        if symbol:
            totals = snap.get("paper", {}) if scope == "paper" else snap
            summary = {"account_count": len(group), "incomplete": bool(totals.get("missing")) or any(
                a.get("stale") or a.get("partial") or a.get("reason") for a in group)}
        else:
            summary = scope_facts(snap, scope == "paper", group)
            summary["alerts"] = summary["alerts"][:10]
            summary["unknown_pnl_count"] = summary.get("unknown")
        summary["complete_account_count"] = sum(not a.get("stale") and not a.get("partial") for a in group)
        result[scope] = summary
        for index, acc in enumerate(group, 1):
            ref = f"{scope}-{index}"
            rows = acc["rows"]
            if symbol:
                rows = [r for r in rows if (not market or r["market"].lower() == market)
                        and _holding_symbol(r["market"], r["symbol"]) == _holding_symbol(r["market"], symbol)]
                if not rows:
                    continue
            info = {k: acc.get(k) for k in ("kind", "total", "observed", "stale", "partial", "reason", "marginMissing") if k in acc}
            if symbol:
                info.pop("total", None)
            accounts.append(dict(info, ref=ref, scope=scope, provider=bindings.get(acc["id"])))
            if args["view"] == "assets":
                for item in rows:
                    positions.append(dict(position_facts(item), account=ref, scope=scope))
    if args["view"] == "assets":
        page = args.get("page", 1)
        positions.sort(key=lambda p: -abs(p.get("value") or p.get("notional") or 0))
        result.update(_page(positions[(page - 1) * PAGE_SIZE:], page), accounts=accounts, row_count=len(positions))
    else:
        result["issues"] = [a for a in accounts if a.get("stale") or a.get("partial")]
    return result


def _portfolio_scopes(cur, uid):
    cur.execute("SELECT version, snapshot, config->'accounts' AS accounts FROM qd_asset_books WHERE user_id=%s", (uid,))
    book = cur.fetchone()
    snap = decode(book["snapshot"]) if book else None
    if not snap or snap.get("version") != book["version"] or stale_snapshot(snap.get("at"), time.time()):
        return {}
    bindings = {a["id"]: a["credential"] for a in decode(book["accounts"]) if a.get("credential")}
    return {bindings[a["id"]]: "paper" if a["paper"] else "live" for a in snap["accounts"]
            if a["id"] in bindings and not a.get("stale")}


def _leg_totals(cur, uid, args, scopes):
    condition, params = "", (uid,)
    if "strategy_id" in args:
        condition, params = " AND p.strategy_id=%s", (uid, args["strategy_id"])
    cur.execute(f"""SELECT s.status, p.credential_id, 0 AS virtual, COUNT(*) AS count
        FROM qd_strategy_positions p LEFT JOIN qd_strategies_trading s
          ON s.user_id=p.user_id AND s.id=p.strategy_id
        WHERE p.user_id=%s AND p.size<>0 AND p.position_state='open'{condition}
        GROUP BY s.status, p.credential_id
        UNION ALL
        SELECT s.status, NULL, 1 AS virtual, COUNT(*) AS count
        FROM qd_strategy_virtual_positions p LEFT JOIN qd_strategies_trading s
          ON s.user_id=p.user_id AND s.id=p.strategy_id
        WHERE p.user_id=%s AND p.size<>0{condition} GROUP BY s.status""", params + params)
    totals = {}
    for leg in cur.fetchall():
        scope = "virtual" if leg["virtual"] else scopes.get(leg["credential_id"], "unknown")
        counts = totals.setdefault(leg["status"] or "unknown", dict(live=0, paper=0, virtual=0, unknown=0))
        counts[scope] += leg["count"]
    return totals


def _attach_legs(cur, uid, rows, scopes):
    """Resolve strategy legs against the same portfolio grouping used by the dashboard."""
    if not rows:
        return
    strategies = {row["id"]: row for row in rows}
    for row in rows:
        row.update(leg_counts={}, leg_examples=[])
    ids = ",".join(["%s"] * len(rows))
    cur.execute(f"""SELECT strategy_id, credential_id, symbol, side, market_type, size, 0 AS virtual
                    FROM qd_strategy_positions WHERE user_id=%s AND strategy_id IN ({ids})
                      AND position_state='open' AND size<>0
                    UNION ALL
                    SELECT strategy_id, NULL, symbol, side, market_type, size, 1 AS virtual
                    FROM qd_strategy_virtual_positions WHERE user_id=%s AND strategy_id IN ({ids}) AND size<>0
                    ORDER BY strategy_id, symbol, side""", (uid, *strategies, uid, *strategies))
    legs = cur.fetchall()
    for leg in legs:
        row = strategies[leg["strategy_id"]]
        scope = "virtual" if leg["virtual"] else scopes.get(leg["credential_id"], "unknown")
        counts = row["leg_counts"]
        counts[scope] = counts.get(scope, 0) + 1
        if len(row["leg_examples"]) < 3:
            row["leg_examples"].append(dict(portfolio_scope=scope, symbol=leg["symbol"], side=leg["side"],
                                            market_type=leg["market_type"], size=leg["size"]))


def _runtime(cur, uid, args):
    where, params = "user_id=%s", [uid]
    if "strategy_id" in args:
        where += " AND id=%s"
        params.append(args["strategy_id"])
    cur.execute(f"""SELECT status, execution_mode, COUNT(*) AS count FROM qd_strategies_trading
                    WHERE {where} GROUP BY status, execution_mode ORDER BY status, execution_mode""", tuple(params))
    result = {"by_configured_status": [dict(r) for r in cur.fetchall()]}
    scopes = _portfolio_scopes(cur, uid)
    totals = _leg_totals(cur, uid, args, scopes)
    result["legs_by_status"] = totals
    if args["view"] == "system":
        result["open_strategy_legs"] = sum(r["live"] + r["paper"] + r["unknown"] for r in totals.values())
        result["virtual_strategy_legs"] = sum(r["virtual"] for r in totals.values())
        return result
    page = args.get("page", 1)
    cur.execute(f"""SELECT id, strategy_name AS name, execution_mode, status, market_category AS market,
                    symbol, timeframe, market_type, desired_runtime_epoch, runtime_requested_at
                    FROM qd_strategies_trading WHERE {where}
                    ORDER BY (status='running') DESC, id DESC LIMIT %s OFFSET %s""",
                (*params, PAGE_SIZE + 1, (page - 1) * PAGE_SIZE))
    result.update(_page([dict(r) for r in cur.fetchall()], page))
    _attach_legs(cur, uid, result["items"], scopes)
    return result


def _health(runtime):
    rows = runtime["items"]
    if not rows:
        return
    def mapping(field):
        return {row["id"]: row[field] for row in rows}

    details = load_runtime_health([r["id"] for r in rows], strategy_statuses=mapping("status"),
                                  strategy_runtime_epochs=mapping("desired_runtime_epoch"),
                                  strategy_runtime_requested_ats=mapping("runtime_requested_at"),
                                  strategy_execution_modes=mapping("execution_mode"))
    for row in rows:
        row.pop("desired_runtime_epoch")
        row.pop("runtime_requested_at")
        info = details.get(row["id"], {})
        row["health"] = info.get("health", "unknown")
        for key in ("runtime_status", "heartbeat_age_sec", "stop_pending", "runtime_ready",
                    "needs_attention", "position_drift_blocked", "failed_orders", "open_positions"):
            if key in info:
                row[key] = info[key]


def _orders(cur, uid, args):
    from app.services.quick_trade.trade_history import ACTIVE_ORDER_STATUSES

    sources = {
        "strategy": (STRATEGY_ROWS, ACTIVE_STRATEGY,
                     "strategy_id, execution_mode, queue_status, market_type, signal_type, amount, price, filled, avg_price, updated_at"),
        "quick": ("qd_quick_trades", tuple(sorted(ACTIVE_ORDER_STATUSES)),
                  "market_type, side, amount, price, filled_amount, avg_fill_price"),
        "agent_paper": ("qd_agent_paper_orders", ("pending", "open", "submitted", "partially_filled"),
                        "market, side, qty, limit_price, fill_price, fill_value"),
    }
    result = {"source_of_truth": "local records only; venue open orders and fills not verified"}
    for source, (table, active, fields) in sources.items():
        if args["view"] == "orders" and source != args.get("source", "strategy"):
            continue
        where, params = "user_id=%s", [uid]
        if "strategy_id" in args:
            where += " AND strategy_id=%s"
            params.append(args["strategy_id"])
        predicate = "LOWER(status) IN (" + ",".join(["%s"] * len(active)) + ")"
        cur.execute(f"""SELECT COUNT(*) AS total, COUNT(*) FILTER (WHERE {predicate}) AS active,
                        COUNT(*) FILTER (WHERE status='signal_sent_unverified') AS unverified_signals
                        FROM {table} WHERE {where}""", (*active, *params))
        result[source] = dict(cur.fetchone())
        if args["view"] == "system":
            continue
        window, page = args.get("window", "active"), args.get("page", 1)
        if window == "active":
            where += " AND " + predicate
            params.extend(active)
        cur.execute(f"""SELECT id, symbol, order_type, status, created_at, {fields}
                        FROM {table} WHERE {where} ORDER BY id DESC LIMIT %s OFFSET %s""",
                    (*params, PAGE_SIZE + 1, (page - 1) * PAGE_SIZE))
        result.update(_page([dict(r) for r in cur.fetchall()], page), source=source, window=window)
    return result


def read_snapshot(uid, args):
    validate(args)
    view = args["view"]
    now = int(time.time())
    result = {"view": view, "queried_at": now, "read_only": True}
    with get_db_connection() as db:
        cur = db.cursor()
        if view in ("assets", "system"):
            result["assets"] = _assets(cur, uid, now, args)
        if view in ("runtime", "system"):
            result["runtime"] = _runtime(cur, uid, args)
        if view in ("orders", "system"):
            result["orders"] = _orders(cur, uid, args)
    if view == "runtime":
        _health(result["runtime"])
    return result

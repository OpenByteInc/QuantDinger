"""Publish only explicitly allowed fields. Public reads never touch an exchange."""
from __future__ import annotations

import json
import re
import secrets
from datetime import timezone

from app.services.ai_report_share import _token_hash, _TOKEN_PATTERN
from app.services.run_share_details import disclosed_names, position, public_reviews
from app.services.run_share_history import pack_history, unpack_history
from app.services.strategy_daily_pnl import _load_current_equity
from app.utils.credential_crypto import decrypt_credential_blob, encrypt_credential_blob
from app.utils.db_postgres import get_pg_connection, get_pg_transaction

FIELDS = {"author", "name", "returnPct", "curve", "drawdown", "stats", "capital", "pnl",
          "positions", "trades", "tradeDetails", "decisions", "summary", "model", "settings",
          "positionDetails", "decisionDetails"}
POSITION_GRANT = {"positions", "capital", "pnl", "positionDetails"}
REVIEW_GRANT = POSITION_GRANT | {"trades", "tradeDetails", "decisions", "decisionDetails"}


def preferences(body):
    if not isinstance(body, dict):
        raise ValueError
    fields = body.get("fields")
    delay = body.get("delay", 0)
    days = body.get("days", 0)
    if (not isinstance(fields, list) or not fields or not all(isinstance(x, str) and x in FIELDS for x in fields)
            or type(delay) is not int or delay not in (0, 15, 60, 1440)
            or type(days) is not int or days not in (0, 1, 7, 30, 90)
            or (days == 1 and delay == 1440)
            or ("positionDetails" in fields and not POSITION_GRANT.issubset(fields))
            or ("decisionDetails" in fields and not REVIEW_GRANT.issubset(fields))
            or ("tradeDetails" in fields and not {"capital", "pnl", "trades"}.issubset(fields))
            or ("pnl" in fields and "capital" not in fields)):
        raise ValueError
    return {"fields": sorted(set(fields)), "delay": delay, "days": days}


def utc(dt):
    return (dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)).astimezone(timezone.utc).isoformat()


def _curve(cur, sid, uid, capital, current, now):
    cur.execute("""
        SELECT captured_at, equity, initial_capital FROM qd_strategy_equity_snapshots
        WHERE strategy_id=%s AND user_id=%s AND initial_capital>0 AND captured_at<%s
        ORDER BY captured_at, id
    """, (sid, uid, now))
    rows = cur.fetchall()
    rows.append({"captured_at": now, "equity": current, "initial_capital": capital})
    basis, peak, worst = None, 0, 0
    points = []
    for row in rows:
        value = float(row["equity"])
        initial = float(row["initial_capital"])
        if initial != basis:
            # A capital change starts a new drawdown basis, not a trading loss.
            basis = peak = initial
        peak = max(peak, value)
        worst = max(worst, 1 - value / peak)
        points.append([utc(row["captured_at"]), round(100 * (value / basis - 1), 4)])
    return points, round(worst * 100, 3)


def _trade(row, detailed):
    result = {"symbol": row["symbol"], "action": row["type"], "price": float(row["price"] or 0),
              "at": utc(row["created_at"])}
    if detailed:
        for field, column in (("quantity", "amount"), ("notional", "value"), ("fee", "commission_quote")):
            value = row.get(column)
            result[field] = float(value) if value is not None else None
        realized = row["type"] in {"close_long", "close_short", "reduce_long", "reduce_short", "sell"}
        result["grossPnl"] = float(row["profit"]) if realized and row.get("profit") is not None else None
        if "fee_status" in row:
            if row["fee_status"] in ("unknown", "pending", "missing"):
                result["fee"] = None
            gross = result["grossPnl"] if realized else 0
            result["netImpact"] = (round(gross - result["fee"], 10)
                                   if gross is not None and result["fee"] is not None else None)
    return result


def _decision_entry(row):
    plan, observation = row["decision"], row["observation"]
    trigger = str(observation.get("trigger") or "").split(":")[0]
    if trigger not in {"initial", "positions_changed", "price_move", "equity_move", "universe_changed",
                       "retry", "manager_review"}:
        trigger = "review"
    weights = observation.get("weights", {})
    changes = []
    for target in plan.get("targets", []):
        key = target["symbol"]
        if key not in observation.get("prices", {}):
            continue
        changes.append({"symbol": key.split(":", 1)[-1].split("@")[0],
                        "before": round(float(weights.get(key, 0)), 3), "target": float(target["pct"])})
    return {"at": utc(row["requested_at"]), "trigger": trigger,
            "action": plan["action"] if plan.get("action") in {"hold", "rebalance", "exit"} else "hold",
            "factor": plan.get("factor") if plan.get("factor") in {
                "technical", "fundamental", "events", "macro", "options"} else None,
            "count": len(observation.get("eligible", observation.get("prices", {}))), "changes": changes}


def _decision_history(cur, sid):
    # Only carry forward snapshots published under the current grant. A permission change clears them.
    cur.execute("""SELECT payload->'decisions' AS entries FROM qd_run_public_frames
                   WHERE strategy_id=%s ORDER BY captured_at DESC LIMIT 1""", (sid,))
    entries = (cur.fetchone() or {}).get("entries") or []
    cur.execute("""SELECT requested_at, observation, decision FROM qd_ai_investment_cycles
                   WHERE strategy_id=%s AND state='consumed' AND decision IS NOT NULL""", (sid,))
    row = cur.fetchone()
    if row and (not entries or entries[0]["at"] != utc(row["requested_at"])):
        entries = [_decision_entry(row), *entries]
    return entries[:20]


def _public_author(profile):
    # Only public display names and known avatar formats may leave the private profile.
    for field in ("nickname", "username"):
        name = " ".join(str(profile.get(field) or "").split())
        if not name or "@" in name or re.fullmatch(r"[+\d(). -]+", name):
            continue
        author = {"name": name[:50]}
        avatar = str(profile.get("avatar") or "")
        if (avatar == "/avatar2.jpg"
                or re.fullmatch(r"https://avatars\.githubusercontent\.com/u/\d{1,16}(?:\?v=\d+)?", avatar)
                or re.fullmatch(r"https://lh[3-6]\.googleusercontent\.com/(?:a|a-)/[A-Za-z0-9_=-]+", avatar)):
            author["avatar"] = avatar
        return author
    return None


def _owner_byline(cur, uid):
    cur.execute("SELECT nickname, username, avatar FROM qd_users WHERE id=%s", (uid,))
    return _public_author(cur.fetchone() or {})


def snapshot(cur, row, allowed):
    sid, uid = row["strategy_id"], row["owner_id"]
    metrics = _load_current_equity([sid], user_id=uid).get(sid)
    if not metrics:
        raise LookupError
    cap, equity = metrics["initial_capital"], metrics["equity"]
    virtual = metrics["execution_mode"] == "signal"
    cur.execute("""SELECT trading_config->>'quote_currency' AS currency, trading_config->'ai_investment' AS ai,
                          strategy_name, market_category, NOW() AS stamp
                   FROM qd_strategies_trading WHERE id=%s AND user_id=%s""", (sid, uid))
    info = cur.fetchone()
    data = {"asOf": utc(info["stamp"]), "running": metrics["status"] == "running"}
    if "name" in allowed:
        data["name"] = info["strategy_name"]
    if "author" in allowed:
        author = _owner_byline(cur, uid)
        if author:
            data["author"] = author
    ai = info.get("ai")
    if ai:
        if "model" in allowed:
            data["model"] = ai["model"]
        if "settings" in allowed:
            data["settings"] = {k: ai[k] for k in ("frequency", "drawdown")}
            if not ai["drawdown"] and ai["frequency"] == "adaptive":
                data["settings"].update(managed=True, drawdown=ai.get("manager_drawdown"))
        if "decisions" in allowed:
            data["decisions"] = _decision_history(cur, sid)
            if REVIEW_GRANT.issubset(allowed):
                data["decisions"] = public_reviews(cur, sid, uid, data["decisions"])
        if "summary" in allowed:
            cur.execute("""SELECT decision->>'action' AS action, decision->>'factor' AS factor
                           FROM qd_ai_investment_cycles WHERE strategy_id=%s AND state='consumed'""", (sid,))
            summary = cur.fetchone()
            if summary and summary["factor"]:
                data["summary"] = dict(summary)
    if "capital" in allowed:
        data["capital"] = cap
        currency = info["currency"] or {"USStock": "USD", "HKStock": "HKD", "CNStock": "CNY"}.get(info["market_category"])
        if currency and re.fullmatch(r"[A-Z]{3,6}", currency):
            data["currency"] = currency
        if "pnl" in allowed:
            data["pnl"] = round(equity - cap, 8)
    if cap > 0:
        if "returnPct" in allowed:
            data["returnPct"] = round(100 * (equity / cap - 1), 4)
        if {"curve", "drawdown"}.intersection(allowed):
            curve, dd = _curve(cur, sid, uid, cap, equity, info["stamp"])
            if "curve" in allowed:
                data["curve"] = curve
            if "drawdown" in allowed:
                data["drawdown"] = dd
    if "stats" in allowed:
        data["stats"] = {"closed": metrics["completed_trades"], "wins": metrics["wins"]}
    if "positions" in allowed:
        sql = ("SELECT symbol, side, size, entry_price, current_price, updated_at FROM qd_strategy_virtual_positions WHERE "
               if virtual else "SELECT symbol, side, size, entry_price, current_price, updated_at FROM qd_strategy_positions WHERE position_state='open' AND ")
        cur.execute(sql + "strategy_id=%s AND user_id=%s AND size<>0 ORDER BY symbol, side, id", (sid, uid))
        detailed = POSITION_GRANT.issubset(allowed)
        data["positions"] = []
        for r in cur.fetchall():
            item = position(r, equity, info["market_category"], detailed)
            if detailed and r.get("updated_at"):
                item["updatedAt"] = utc(r["updated_at"])
            data["positions"].append(item)
    if "trades" in allowed:
        detailed = {"tradeDetails", "capital", "pnl"}.issubset(allowed)
        columns = "symbol, type, price, created_at"
        if detailed:
            columns += ", amount, value, commission_quote, profit"
            columns += ", 'virtual' AS fee_status" if virtual else ", fee_status"
        table = "qd_strategy_virtual_trades" if virtual else "qd_strategy_trades"
        cur.execute(f"""SELECT {columns} FROM {table} WHERE strategy_id=%s AND user_id=%s
                        ORDER BY created_at DESC, id DESC""", (sid, uid))
        data["trades"] = [_trade(r, detailed) for r in cur.fetchall()]
    names = disclosed_names(cur, info.get("market_category"), data)
    if names:
        data["symbolNames"] = names
    return data


def _capture(cur, row):
    sid = row["strategy_id"]
    prefs = row["preferences"]
    data = snapshot(cur, row, prefs["fields"])
    data["referralCode"] = row["referral_code"]
    pack_history(cur, sid, data)
    cur.execute("INSERT INTO qd_run_public_frames (strategy_id, payload) VALUES (%s, %s)",
                (sid, json.dumps(data, allow_nan=False)))
    cur.execute("UPDATE qd_run_shares SET captured_at=NOW() WHERE strategy_id=%s", (sid,))
    cur.execute("""DELETE FROM qd_run_public_frames WHERE strategy_id=%s AND captured_at < (
                   SELECT MAX(captured_at) FROM qd_run_public_frames
                   WHERE strategy_id=%s AND captured_at<=NOW()-%s*INTERVAL '1 minute')""",
                (sid, sid, prefs["delay"]))
    if cur.rowcount:
        cur.execute("""DELETE FROM qd_run_public_blocks WHERE strategy_id=%s AND digest NOT IN (
                       SELECT jsonb_array_elements_text(payload->'_blocks') FROM qd_run_public_frames
                       WHERE strategy_id=%s)""", (sid, sid))


def refresh_one(sid):
    with get_pg_transaction() as db:
        cur = db.cursor()
        cur.execute("""SELECT * FROM qd_run_shares WHERE strategy_id=%s AND (expires_at IS NULL OR expires_at>NOW())
                       AND (captured_at IS NULL OR captured_at<NOW()-INTERVAL '25 seconds')
                       FOR UPDATE SKIP LOCKED""", (sid,))
        row = cur.fetchone()
        if not row:
            return False
        _capture(cur, row)
        return True


def _owner_token(cur, row):
    if row["encrypted_token"]:
        try:
            token = decrypt_credential_blob(row["encrypted_token"])
        except ValueError:
            return None
        if _TOKEN_PATTERN.fullmatch(token) and _token_hash(token) == (row["alias_hash"] or row["token_hash"]):
            return token
        return None
    # Legacy grants only stored a digest. Keep it valid alongside one owner-retrievable alias.
    token = secrets.token_urlsafe(32)
    cur.execute("""UPDATE qd_run_shares SET encrypted_token=%s, alias_hash=%s
                   WHERE strategy_id=%s AND owner_id=%s AND token_hash=%s""",
                (encrypt_credential_blob(token), _token_hash(token), row["strategy_id"], row["owner_id"], row["token_hash"]))
    return token


def resolve_referrer_id(code):
    if not re.fullmatch(r"rs_[a-f0-9]{32}", code):
        return int(code)
    with get_pg_connection() as db:
        cur = db.cursor()
        cur.execute("""SELECT s.owner_id FROM qd_run_shares s
                       JOIN qd_strategies_trading t ON t.id=s.strategy_id AND t.user_id=s.owner_id
                       WHERE s.referral_code=%s AND (s.expires_at IS NULL OR s.expires_at>NOW())""", (code,))
        row = cur.fetchone()
        if not row:
            raise ValueError("Inactive referral")
        return row["owner_id"]


def manage(uid, sid, method, body):
    with get_pg_transaction() as db:
        cur = db.cursor()
        cur.execute("SELECT id FROM qd_strategies_trading WHERE id=%s AND user_id=%s", (sid, uid))
        if not cur.fetchone():
            raise LookupError
        if method == "DELETE":
            cur.execute("DELETE FROM qd_run_shares WHERE strategy_id=%s AND owner_id=%s", (sid, uid))
            return {"active": False}
        if method == "GET":
            cur.execute("""SELECT * FROM qd_run_shares WHERE strategy_id=%s AND owner_id=%s
                           AND (expires_at IS NULL OR expires_at>NOW()) FOR UPDATE""", (sid, uid))
            row = cur.fetchone()
            settings = _settings(row) if row else {"active": False}
            if row:
                token = _owner_token(cur, row)
                if token:
                    settings["token"] = token
            settings["byline"] = _owner_byline(cur, uid)
            return settings
        prefs = preferences(body)
        encoded = json.dumps(prefs)
        token = None
        if method == "POST":
            token = secrets.token_urlsafe(32)
            cur.execute("""INSERT INTO qd_run_shares (strategy_id, owner_id, token_hash, encrypted_token, preferences, expires_at)
                           VALUES (%s,%s,%s,%s,%s,NOW()+NULLIF(%s,0)*INTERVAL '1 day')
                           ON CONFLICT(strategy_id) DO UPDATE SET token_hash=EXCLUDED.token_hash,
                           encrypted_token=EXCLUDED.encrypted_token,alias_hash=NULL,referral_code=EXCLUDED.referral_code,
                           preferences=EXCLUDED.preferences,expires_at=EXCLUDED.expires_at,updated_at=NOW()
                           WHERE qd_run_shares.owner_id=EXCLUDED.owner_id RETURNING *""",
                        (sid, uid, _token_hash(token), encrypt_credential_blob(token), encoded, prefs["days"]))
        else:
            cur.execute("""UPDATE qd_run_shares SET preferences=%s, updated_at=NOW(),
                           expires_at=CASE WHEN (preferences->>'days')::int=%s THEN expires_at
                           ELSE NOW()+NULLIF(%s,0)*INTERVAL '1 day' END
                           WHERE strategy_id=%s AND owner_id=%s AND (expires_at IS NULL OR expires_at>NOW())
                           RETURNING *""", (encoded, prefs["days"], prefs["days"], sid, uid))
        row = cur.fetchone()
        if not row:
            raise LookupError
        cur.execute("DELETE FROM qd_run_public_frames WHERE strategy_id=%s", (sid,))
        cur.execute("DELETE FROM qd_run_public_blocks WHERE strategy_id=%s", (sid,))
        _capture(cur, row)
        result = _settings(row)
        if token:
            result["token"] = token
        return result


def _settings(row):
    return {"active": True, **row["preferences"], "expiresAt": utc(row["expires_at"]) if row["expires_at"] else None}


def read_public(token, history=None):
    if not _TOKEN_PATTERN.fullmatch(token):
        return None
    if history is not None and not re.fullmatch(r"[0-9a-f]{64}", history):
        history = None
    with get_pg_connection() as db:
        cur = db.cursor()
        cur.execute("""SELECT s.referral_code, f.payload, ARRAY(
                           SELECT b.payload FROM jsonb_array_elements_text(f.payload->'_blocks')
                           WITH ORDINALITY AS k(digest, seq)
                           LEFT JOIN qd_run_public_blocks b ON b.strategy_id=s.strategy_id AND b.digest=k.digest
                           WHERE f.payload->>'historyId' IS DISTINCT FROM %s ORDER BY k.seq
                       ) AS blocks
                       FROM qd_run_shares s JOIN qd_strategies_trading t ON t.id=s.strategy_id AND t.user_id=s.owner_id
                       LEFT JOIN LATERAL (
                           SELECT payload FROM qd_run_public_frames WHERE strategy_id=s.strategy_id
                           AND captured_at<=NOW()-(s.preferences->>'delay')::int*INTERVAL '1 minute'
                           ORDER BY captured_at DESC LIMIT 1
                       ) f ON TRUE
                       WHERE (s.token_hash=%s OR s.alias_hash=%s) AND (s.expires_at IS NULL OR s.expires_at>NOW())""",
                    (history, _token_hash(token), _token_hash(token)))
        row = cur.fetchone()
        if not row:
            return None
        data = dict(row["payload"] or {"pending": True})
        data.pop("mode", None)
        data["referralCode"] = row["referral_code"]
        unpack_history(data, row.get("blocks"), history)
        return data

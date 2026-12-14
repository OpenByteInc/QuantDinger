"""Tenant-scoped snapshots. Never hold a transaction during a network call."""
import json
import time
from datetime import datetime, timezone

from app.utils.db import get_db_connection, get_db_transaction
from app.utils.json_helpers import json_object
from .book import REPORT_TARGETS, empty, edit, linked_accounts, notifications, report_channels, require
from .notification_locales import LABELS
from .evidence import portfolio_facts
from .valuation import snapshot
from .daily import changes, roll_days


def encode(value):
    return json.dumps(value, allow_nan=False, ensure_ascii=False)


def decode(value):
    return json.loads(value) if isinstance(value, str) else value or {}


def credentials(cur, uid):
    cur.execute("SELECT id, name, exchange_id FROM qd_exchange_credentials WHERE user_id=%s ORDER BY id", (uid,))
    return [dict(row) for row in cur.fetchall()]


def legacy_rows(cur, uid):
    cur.execute("""SELECT id, market, symbol, side, quantity, entry_price, group_name, notes, created_at, updated_at
                   FROM qd_manual_positions WHERE user_id=%s ORDER BY id""", (uid,))
    return [dict(id=r["id"], symbol=r["symbol"], market=r["market"], side=r["side"], group=r["group_name"],
                 quantity=float(r["quantity"]), cost=float(r["entry_price"]) or None,
                 currency={"HKStock": "HKD", "CNStock": "CNY", "Crypto": "USDT"}.get(r["market"], "USD"),
                 note=r["notes"], created=r["created_at"], updated=r["updated_at"]) for r in cur.fetchall()]


def manual_rows(uid):
    with get_db_connection() as db:
        cur = db.cursor()
        cur.execute("SELECT config FROM qd_asset_books WHERE user_id=%s", (uid,))
        config = decode((cur.fetchone() or {}).get("config")) or empty()
        ids = {a["id"] for a in config["accounts"] if a["enabled"] and not a["paper"]}
        rows = legacy_rows(cur, uid) if config["legacy"] else []
        rows.extend(r for r in config["positions"] if r["account"] in ids)
        return [dict(id=r["id"], market=r["market"], symbol=r["symbol"], quantity=r["quantity"],
                     avg_price=r["cost"], currency=r["currency"], notes=r.get("note"), side=r["side"],
                     created_at=r.get("created"), updated_at=r.get("updated")) for r in rows]


def history_epoch(book, paper):
    # Existing live epochs are nonnegative. Use a disjoint key for paper samples.
    if paper:
        return -1 - book.get("paperEpoch", book["epoch"])
    return book.get("liveEpoch", book["epoch"])


def history_point(fresh, book, paper):
    if paper:
        days = fresh.get("paperDays", [])
        if not days or days[-1]["at"] != fresh["at"]:
            return None
        point = {"flows": 0, **days[-1]}
        accounts = [a for a in fresh["accounts"] if a["id"] in point["scope"]]
    else:
        accounts = [a for a in fresh["accounts"] if not a["paper"]]
        if fresh["missing"] or not accounts:
            return None
        point = dict(total=fresh["total"], flows=book.get("flows", 0), rates=fresh["rates"])
    point.update(at=fresh["at"], SPY=fresh["SPY"], BTC=fresh["BTC"])
    prices = sorted((r for a in accounts for r in a["rows"]
                     if r.get("mark") and r.get("value") is not None and r["market"] != "Cash"),
                    key=lambda r: -abs(r["value"]))
    point["prices"] = {r["market"] + ":" + r["symbol"]: r["mark"] for r in prices[:30]}
    return point


def journal_page(uid, scope, before=None):
    require(scope in ("live", "paper"))
    require(before is None or (before.isascii() and before.isdigit() and len(before) <= 19
                               and 0 < int(before) < 2**63))
    paper = scope == "paper"
    with get_db_connection() as db:
        cur = db.cursor()
        # Older manual edits have no paper flag. Resolve only those against the current snapshot.
        cur.execute("SELECT snapshot->'accounts' AS accounts FROM qd_asset_books WHERE user_id=%s", (uid,))
        accounts = decode((cur.fetchone() or {}).get("accounts")) or []
        ids = [str(a["id"]) for a in accounts if bool(a.get("paper")) == paper]
        cur.execute("""
            SELECT id, recorded, details FROM qd_asset_events
             WHERE user_id=%s AND id <= %s
               AND (details->>'action' IS NOT NULL OR details->>'op' IN ('save','delete','import'))
               AND CASE
                   WHEN jsonb_typeof(details->'paper') = 'boolean' THEN (details->>'paper')::boolean = %s
                   WHEN details->>'action' IS NOT NULL THEN NOT %s
                   ELSE COALESCE(details->'after'->>'account', details->'before'->>'account') = ANY(%s::text[])
               END
             ORDER BY id DESC LIMIT 21
        """, (uid, int(before) - 1 if before else 2**63 - 1, paper, paper, ids))
        rows = cur.fetchall()
        return dict(events=[dict(at=r["recorded"], **decode(r["details"])) for r in rows[:20]],
                    nextCursor=str(rows[19]["id"]) if len(rows) > 20 else None)


def delivery_options(cur, uid, book):
    cur.execute("SELECT email, notification_settings FROM qd_users WHERE id=%s", (uid,))
    row = cur.fetchone() or {}
    settings = json_object(row.get("notification_settings"))
    available = [c for c, field in REPORT_TARGETS.items() if not field
                 or str(settings.get(field) or "").strip()
                 or (c == "email" and str(row.get("email") or "").strip())]
    return dict(available=available, selected=report_channels(book, settings))


def load(uid, *, agent=False, include_events=True):
    now = int(time.time())
    with get_db_connection() as db:
        cur = db.cursor()
        cur.execute("SELECT * FROM qd_asset_books WHERE user_id=%s", (uid,))
        row = cur.fetchone() or {}
        book = decode(row.get("config")) or empty()
        snap = decode(row.get("snapshot"))
        if not agent and snap.get("dailyBases") and snap.get("version") == row.get("version"):
            snap["changes"] = {scope: changes(snap, scope == "paper") for scope in ("live", "paper")}
        snap.pop("dailyBases", None)
        if agent:
            if not snap or snap.get("version") != row["version"]:
                return {"pending": True}
            return portfolio_facts(snap, False, now)
        def history(paper):
            cur.execute("""SELECT totals FROM qd_asset_history WHERE user_id=%s AND epoch=%s
                           ORDER BY bucket DESC LIMIT 9000""", (uid, history_epoch(book, paper)))
            return [decode(r["totals"]) for r in reversed(cur.fetchall())]

        live_history, paper_history = history(False), history(True)
        events = []
        if include_events:
            cur.execute("SELECT recorded, details FROM qd_asset_events WHERE user_id=%s ORDER BY id DESC LIMIT 200", (uid,))
            events = [dict(at=r["recorded"], **decode(r["details"])) for r in cur.fetchall()]
        cur.execute("""SELECT s.id, s.strategy_name AS name, s.status, p.symbol,
                       s.market_category AS market, p.market_type AS product, p.side,
                       c.id AS credential, SUM(ABS(p.size)) AS quantity
                       FROM qd_strategies_trading s JOIN qd_strategy_positions p
                       ON s.id=p.strategy_id AND s.user_id=p.user_id
                       JOIN qd_exchange_credentials c ON c.user_id=p.user_id AND c.id=p.credential_id
                       WHERE s.user_id=%s AND s.execution_mode='live'
                       AND p.position_state='open' AND p.size<>0
                       GROUP BY s.id,p.symbol,p.market_type,p.side,c.id ORDER BY s.id DESC,p.symbol""", (uid,))
        strategies = [dict(r) for r in cur.fetchall()]
        legacy = legacy_rows(cur, uid)
        bindings = credentials(cur, uid)
        report = dict(decode(row.get("report")))
        paper_report = report.pop("paperReport", {})
        return dict(config=book, version=row.get("version", 0), snapshot=snap, history=live_history,
                    delivery=delivery_options(cur, uid, book),
                    paperHistory=paper_history,
                    events=events, journalPaging=not include_events, credentials=bindings, strategies=strategies,
                    needsSync=linked_accounts(book, bindings) != book["accounts"],
                    legacyCount=len(legacy), report=report, paperReport=paper_report,
                    busy=row.get("lease", 0) > now,
                    pending=bool(row and snap.get("version") != row["version"]))


def reuse_snapshot(current, book, payload):
    """Advance an already current valuation only for edits that cannot change prices or balances."""
    if payload["op"] not in ("settings", "targets", "rename"):
        return None
    snap = decode(current["snapshot"])
    if snap.get("version") != current["version"]:
        return None
    if payload["op"] == "rename":
        owner = next(a for a in book["accounts"] if a["id"] == payload["id"])
        groups = {p["id"]: p.get("group") for p in book["positions"] if p["account"] == owner["id"]}
        for account in snap.get("accounts", []):
            if account["id"] == owner["id"]:
                account["name"] = owner["name"]
                for item in account["rows"]:
                    item["group"] = groups.get(item.get("id")) or owner["group"]
    snap["version"] += 1
    return snap


def save(uid, payload):
    now = int(time.time())
    with get_db_transaction() as db:
        cur = db.cursor()
        cur.execute("INSERT INTO qd_asset_books(user_id) VALUES (%s) ON CONFLICT DO NOTHING", (uid,))
        cur.execute("SELECT config,version,snapshot FROM qd_asset_books WHERE user_id=%s FOR UPDATE", (uid,))
        current = cur.fetchone()
        require(payload.get("version") == current["version"], "conflict")
        before = decode(current["config"]) or empty()
        book, event = edit(before, payload, {r["id"] for r in credentials(cur, uid)})
        if event.get('action'):
            source = next(a for a in book['accounts'] if a['id'] == payload['account'])
            if source['kind'] != 'manual':
                current_snap = decode(current['snapshot'])
                observed = next((a for a in current_snap.get("accounts", []) if a["id"] == source["id"]), None)
                require(current_snap.get("version") == current["version"] and observed and
                        not observed["stale"] and not observed.get("partial"), "pending")
                event["paper"] = observed["paper"]
            require(payload.get("paper", False) is event["paper"], "conflict")
        if event.get("flow"):
            last = decode(current["snapshot"])
            rate = 1 if event["currency"] == "USD" else last.get("rates", {}).get(event["currency"])
            require(rate and (event["currency"] == "USD" or now - last.get("fxTime", 0) < 86400), "fx")
            event["usd"] = event["flow"] * rate
            if event["paper"]:
                flows = book.setdefault("paperFlows", {})
                flows[source["id"]] = flows.get(source["id"], 0) + event["usd"]
            else:
                book["flows"] = book.get("flows", 0) + event["usd"]
        cur.execute("""INSERT INTO qd_asset_events(user_id, epoch, recorded, details)
                       VALUES (%s,%s,%s,%s::jsonb)""", (uid, book["epoch"], now, encode(event)))
        cached = reuse_snapshot(current, book, payload)
        if cached is not None:
            enabled = any(notifications(book, p)["daily"] and not notifications(before, p)["daily"]
                          for p in (False, True))
            cur.execute("""UPDATE qd_asset_books SET version=version+1, config=%s::jsonb,
                           snapshot=%s::jsonb, next_refresh=CASE WHEN %s THEN 0 ELSE next_refresh END
                           WHERE user_id=%s""", (encode(book), encode(cached), enabled, uid))
            return
        preserve_report = payload["op"] in ("settings", "targets", "rename")
        cur.execute("""UPDATE qd_asset_books SET version=version+1, config=%s::jsonb, next_refresh=0,
                       report=CASE WHEN %s THEN report WHEN %s THEN report - 'paperReport'
                                   WHEN %s THEN report - 'text' - 'at' - 'failed' ELSE '{}'::jsonb END WHERE user_id=%s""",
                    (encode(book), preserve_report, event.get("paper") is True, event.get("paper") is False, uid))


def refresh(uid, force=False):
    now = int(time.time())
    lease = now + 240
    with get_db_transaction() as db:
        cur = db.cursor()
        if force:
            cur.execute("INSERT INTO qd_asset_books(user_id) VALUES (%s) ON CONFLICT DO NOTHING", (uid,))
        cur.execute("SELECT config FROM qd_asset_books WHERE user_id=%s FOR UPDATE", (uid,))
        row = cur.fetchone()
        if not row:
            return
        book = decode(row["config"]) or empty()
        accounts = linked_accounts(book, credentials(cur, uid))
        if accounts != book["accounts"]:
            book.update(accounts=accounts, epoch=book["epoch"] + 1)
            book.pop("liveEpoch", None)
            book.pop("paperEpoch", None)
            cur.execute("""UPDATE qd_asset_books SET config=%s::jsonb, version=version+1,
                           next_refresh=0, report='{}'::jsonb WHERE user_id=%s""", (encode(book), uid))
        cur.execute("""UPDATE qd_asset_books SET lease=%s WHERE user_id=%s AND lease<=%s
                       AND next_refresh<=%s RETURNING config,snapshot,version""",
                    (lease, uid, now, now + (280 if force else 0)))
        current = cur.fetchone()
        if not current:
            return
        book = decode(current["config"]) or empty()
        legacy = legacy_rows(cur, uid)
    try:
        _finish_refresh(uid, force, lease, current, book, legacy)
    except Exception:
        # Only release our own lease. A later worker may already own this book.
        with get_db_transaction() as db:
            db.cursor().execute("""UPDATE qd_asset_books SET lease=0, next_refresh=%s
                                   WHERE user_id=%s AND lease=%s""", (int(time.time()) + 20, uid, lease))
        raise


def _finish_refresh(uid, force, lease, current, book, legacy):
    old = decode(current["snapshot"])
    legacy_key = [[r["id"], str(r.get("updated")), r["quantity"], r["cost"]] for r in legacy] if book["legacy"] else []
    if old.get("legacyKey", []) != legacy_key and old.get("epoch") == book["epoch"]:
        book.setdefault("paperEpoch", book["epoch"])
        book["epoch"] += 1
        book["liveEpoch"] = book["epoch"]
    fresh = snapshot(uid, dict(book, _version=current["version"]), legacy, old)
    roll_days(fresh, book, old)
    fresh["legacyKey"] = legacy_key
    fresh["version"] = version = current["version"]
    at = fresh["at"]
    day = datetime.fromtimestamp(at, timezone.utc).date().isoformat()
    with get_db_transaction() as db:
        cur = db.cursor()
        cur.execute("""UPDATE qd_asset_books SET lease=0, next_refresh=%s, snapshot=%s::jsonb, config=%s::jsonb
                       WHERE user_id=%s AND version=%s AND lease=%s RETURNING last_report""",
                    (at + 300, encode(fresh), encode(book), uid, version, lease))
        result = cur.fetchone()
        if not result:
            cur.execute("UPDATE qd_asset_books SET lease=0 WHERE user_id=%s AND lease=%s", (uid, lease))
            return
        for paper in (False, True):
            totals = history_point(fresh, book, paper)
            if not totals:
                continue
            cur.execute("""INSERT INTO qd_asset_history(user_id,epoch,bucket,observed,totals)
                           VALUES (%s,%s,%s,%s,%s::jsonb) ON CONFLICT(user_id,epoch,bucket)
                           DO UPDATE SET totals=EXCLUDED.totals,observed=EXCLUDED.observed""",
                        (uid, history_epoch(book, paper), at // 3600, at, encode(totals)))
        due = reports_due(book, fresh, day, result["last_report"])
        if force and due:
            # Leave billable work to the scheduler so UI refreshes never wait on a model.
            cur.execute("UPDATE qd_asset_books SET next_refresh=%s WHERE user_id=%s", (at + 10, uid))
            due = []
        if False in due:
            cur.execute("UPDATE qd_asset_books SET last_report=%s WHERE user_id=%s", (day, uid))
        if True in due:
            book["paperLastReport"] = day
            cur.execute("UPDATE qd_asset_books SET config=%s::jsonb WHERE user_id=%s", (encode(book), uid))
    from .insights import notify
    labels = LABELS.get(book["locale"], LABELS["en-US"])
    for paper in due:
        with get_db_connection() as db:
            cur = db.cursor()
            cur.execute("SELECT 1 FROM qd_asset_books WHERE user_id=%s AND version=%s", (uid, version))
            if not cur.fetchone():
                break
        report = {"at": at}
        try:
            report["text"] = generate_report(uid, book, fresh, paper)
        except Exception:
            report["failed"] = True
        patch = {"paperReport": report} if paper else dict(report, failed=report.get("failed", False),
                                                            text=report.get("text", ""))
        with get_db_transaction() as db:
            cur = db.cursor()
            cur.execute("""UPDATE qd_asset_books SET report=COALESCE(report, '{}'::jsonb) || %s::jsonb
                           WHERE user_id=%s AND version=%s RETURNING user_id""", (encode(patch), uid, version))
            saved = cur.fetchone()
        if saved and report.get("text"):
            notify(uid, labels[paper] + " · " + labels[3], report["text"], book)


def reports_due(book, fresh, day, last_live):
    due = []
    for paper, last in ((False, last_live), (True, book.get("paperLastReport"))):
        if last == day or not notifications(book, paper)["daily"]:
            continue
        missing = (fresh["paper"] if paper else fresh)["missing"]
        if missing and not paper:
            continue
        if any(a["paper"] == paper and a["id"] not in missing and a.get("total") is not None
               for a in fresh["accounts"]):
            due.append(paper)
    return due


def generate_report(uid, book, fresh, paper):
    from .insights import daily_review
    return daily_review(uid, fresh, book["locale"], notifications(book, paper)["threshold"], paper=paper)

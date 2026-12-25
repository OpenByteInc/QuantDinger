"""Public projections for separately granted position and AI review details."""
import re

from app.services.ai_investment_feedback import DEFERRED_REASONS
from app.services.ai_investment_usage import _decisions
from app.services.market.names import _converter
from app.services.market.record_names import _identity
from app.utils.pnl import calc_unrealized_pnl


def disclosed_names(cur, market, frame):
    """Look up only symbols already visible in this snapshot, never the private universe."""
    symbols = {row["symbol"] for key in ("positions", "trades") for row in frame.get(key, [])}
    for entry in frame.get("decisions", []):
        analysis = entry.get("analysis") or {}
        symbols.update(row["symbol"] for row in entry["changes"])
        symbols.update(row["symbol"] for row in analysis.get("orders", []))
        symbols.update(row[0] for key in ("reasons", "watch", "levels") for row in analysis.get(key, []))
    keys = {s: _identity({"symbol": s, "market": market}, {}) for s in symbols}
    requested = sorted({key[1] for key in keys.values() if key and key[0] == market})
    if not requested:
        return {}
    cur.execute("""SELECT DISTINCT ON (symbol) symbol, name, name_zh, name_en
                   FROM qd_market_assets WHERE market=%s AND symbol=ANY(%s)
                   ORDER BY symbol, is_active DESC, id DESC""", (market, requested))
    catalog = {}
    for row in cur.fetchall():
        def label(field):
            value = str(row.get(field) or "").strip()
            return value[:160] if value.upper() != row["symbol"] else ""

        source, chinese, english = label("name"), label("name_zh"), label("name_en")
        preferred = chinese or source or english
        if preferred:
            catalog[row["symbol"]] = {
                "en": english or source or chinese,
                "zh-CN": _converter("t2s").convert(preferred),
                "zh-TW": _converter("s2t").convert(preferred),
            }
    return {s: catalog[key[1]] for s, key in keys.items() if key and key[0] == market and key[1] in catalog}


def position(row, equity, market, detailed):
    qty = abs(float(row["size"]))
    price = float(row.get("current_price") or 0)
    entry = float(row.get("entry_price") or 0)
    value = qty * price if price > 0 else None
    result = {"symbol": row["symbol"], "side": row["side"],
              "weight": round(value / equity * 100, 2)
              if value and equity > 0 and market in ("USStock", "HKStock", "CNStock") else None}
    if detailed:
        pnl = calc_unrealized_pnl(row["side"], entry, price, qty) if value and entry > 0 else None
        result.update(quantity=qty, entryPrice=entry if entry > 0 else None,
                      markPrice=price if value else None, marketValue=round(value, 10) if value else None,
                      unrealizedPnl=round(pnl, 10) if pnl is not None else None,
                      changePct=round(pnl / (entry * qty) * 100, 4) if pnl is not None else None)
    return result


def _symbol(key):
    symbol = str(key).split(":", 1)[-1].split("@")[0]
    return symbol if re.fullmatch(r"[A-Za-z0-9./_-]{1,40}", symbol) else ""


def _text(value, limit):
    if not isinstance(value, str):
        return ""
    if re.search(r"(?i)https?://|[\w.+-]+@[\w.-]+|(?:api[_ -]?key|token|password|secret|account[_ -]?id|"
                 r"credential|user[_ -]?id|order[_ -]?id)\b|(?:账号|账户编号|密钥|验证码|密码)|\d{12,}", value):
        return ""
    return " ".join(value.split())[:limit]


def _receipt(order):
    status = order.get("status")
    if status == "filled":
        label = "orderFilled"
    elif status in ("failed", "error", "rejected"):
        label = "rejected"
    elif status in ("cancelled", "canceled", "expired"):
        label = "orderCancelled"
    elif status == "deferred" and order.get("reason") in DEFERRED_REASONS:
        label = "review_lotDeferred" if order["reason"] == "below_board_lot" else "deferred_" + order["reason"]
    elif status in ("deferred", "notSubmitted"):
        label = "notSubmitted"
    else:
        label = "awaitingFill"
    return {"symbol": _symbol(order["symbol"]), "label": label,
            "filled": order.get("filled"), "price": order.get("price")}


def _review(item, latest):
    state = item["state"]
    action = item["action"] if item["action"] in ("hold", "rebalance", "exit") else "failed"
    if state in ("discarded", "failed"):
        action = state
    trigger = item["trigger"]
    if trigger not in ("initial", "positions_changed", "price_move", "equity_move", "universe_changed",
                       "retry", "manager_review", "market_event", "order_update"):
        trigger = "review"
    entry = dict(at=item["at"], action=action, trigger=trigger, changes=[], factor=None, count=None)
    if action in ("failed", "discarded"):
        if item.get("issue") in {"timeout", "provider", "lotSize", "outputLimit", "invalidPlan",
                                "scope", "budget", "inputLimit"}:
            entry["issue"] = "review_" + item["issue"]
        return entry
    if latest and latest["at"] == item["at"]:
        entry.update(latest)
    else:
        entry["changes"] = [{"symbol": _symbol(k), "target": pct} for k, pct in item["targets"] if _symbol(k)]
    assessment = item.get("assessment") or {}
    entry["analysis"] = {
        "outlook": _text(item["outlook"], 900),
        "lesson": _text(assessment.get("lesson"), 400) if isinstance(assessment, dict) else "",
        "minutes": item.get("minutes"),
        "reasons": [[_symbol(k), _text(text, 360)] for k, text in item["rationale"]
                    if _symbol(k) and _text(text, 360)][:30],
        "orders": [_receipt(order) for order in item["execution"] if _symbol(order["symbol"])],
        "watch": [[_symbol(k), pct] for k, pct in item["watch"].items() if _symbol(k)],
        "levels": [[_symbol(k), bound, v[bound]] for k, v in item["levels"].items() if _symbol(k)
                   for bound in ("above", "below") if v.get(bound)],
    }
    return entry


def public_reviews(cur, sid, uid, legacy):
    result = _decisions(cur, uid, sid, 1, page_size=30)
    if not result or not result["items"]:
        return legacy
    entries = [_review(item, legacy[0] if legacy else None) for item in result["items"]]
    return entries

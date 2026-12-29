"""Owner-only evaluation of a proposal. Nothing here selects or substitutes instruments."""
from __future__ import annotations

import hashlib
import json
import math
import re
import unicodedata
from datetime import datetime, timezone


def account_kind(row):
    if row.get("execution_mode") == "signal":
        return "signal"
    if row.get("venue") == "forthright" and row.get("credential"):
        from app.services.exchange_execution import resolve_exchange_config
        from app.services.openapi_brokers.forthright import GATEWAYS, gateway_url

        cfg = resolve_exchange_config({"exchange_id": "forthright", "credential_id": row["credential"]},
                                      user_id=row["user_id"])
        if cfg.get("exchange_id") == "forthright" and gateway_url(cfg).rstrip("/") == GATEWAYS["sandbox"]:
            return "paper"
    return "broker"


def names_for(cur, market, keys, *, include_hk_issuers=False):
    if market not in ("HKStock", "USStock", "CNStock") or not keys:
        return {}
    symbols = {}
    for key in keys:
        symbol = key.split(":", 1)[-1]
        symbols[symbol.removesuffix(".HK") if market == "HKStock" else symbol] = key
    cur.execute("""SELECT symbol, name_zh, name_en FROM qd_market_assets
                   WHERE market=%s AND (symbol=ANY(%s) OR %s) ORDER BY symbol""",
                (market, list(symbols), include_hk_issuers and market == "HKStock"))
    return {symbols.get(row["symbol"], f"HKStock:{row['symbol']}.HK"): [s.strip()[:100] for s in (row["name_zh"], row["name_en"]) if s and s.strip()]
            for row in cur.fetchall()}


def _normalize(s):
    return unicodedata.normalize("NFKC", s).casefold().strip()


def identity_conflicts(names, targets, rationale, outlook):
    """Only flag explicit issuer/code pairs or an unambiguous issuer heading on a target."""
    aliases = {}
    for key, pair in names.items():
        for name in pair:
            name = _normalize(name)
            if len(name) >= 3 and not name.isdigit():
                aliases.setdefault(name, set()).add(key)
    unique = {a: next(iter(v)) for a, v in aliases.items() if len(v) == 1}
    reasons = {_normalize(k): _normalize(r) for k, r in rationale if isinstance(k, str) and isinstance(r, str)}
    ordered = sorted(unique, key=len, reverse=True)
    conflicts = []
    for item in targets:
        key = item["symbol"]
        if not names.get(key):
            continue
        symbol = re.escape(key.split(":", 1)[-1].casefold())
        reason = reasons.get(_normalize(key), reasons.get(_normalize(key.split(":", 1)[-1]), ""))
        pairs = re.split(r"\(\s*" + symbol + r"\s*\)", _normalize(outlook) + "\n" + reason)[:-1]
        for name in ordered:
            if unique[name] == key:
                continue
            if (any(s.endswith(name) and not any(s.endswith(_normalize(n)) for n in names[key])
                    for s in (p.rstrip() for p in pairs))
                    or reason.startswith((name + ":", name + "(", name + " - "))):
                conflicts.append({"symbol": key, "namedSymbol": unique[name], "name": names[key][0],
                                  "mentioned": names[unique[name]][0]})
                break
    return conflicts


def cohort(cfg, observation, kind, capital):
    """Do not group different pools, balances or owner constraints as comparable tests."""
    keys = sorted(set(observation.get("pool_members") or cfg.get("instruments") or []))
    if not keys or not capital:
        return None
    settings = {k: cfg.get(k) for k in ("market", "frequency", "drawdown", "stop", "take", "cap",
                                        "profit", "preference", "weights", "min_trade", "fee_buffer")}
    config = [kind, float(capital), keys, settings]
    return hashlib.sha256(json.dumps(config, sort_keys=True, allow_nan=False).encode()).hexdigest()[:12]


def observation_dates(market, features, as_of):
    dates = {k: str(v["date"])[:10] for k, v in features.items() if v.get("date")}
    if not dates or market not in ("HKStock", "USStock", "CNStock"):
        return {}
    from app.services.market_schedule import latest_completed_session

    try:
        expected = latest_completed_session(market, now=as_of).date().isoformat()
    except (ValueError, RuntimeError, KeyError, IndexError):
        expected = None
    return {"expected": expected, "oldest": min(dates.values()), "newest": max(dates.values()),
            "lagging": sum(d < expected for d in dates.values()) if expected else None, "count": len(dates)}


def hypothesis(assessment, as_of):
    if not assessment or not assessment.get("at"):
        return {}
    try:
        stamp = datetime.fromisoformat(str(assessment["at"]).replace("Z", "+00:00"))
        age = max(0, int((as_of - stamp.replace(tzinfo=stamp.tzinfo or timezone.utc)).total_seconds() // 60))
    except (ValueError, TypeError):
        return {}
    # A lower bound only. A trading-day count is not a market-session calendar.
    match = re.search(r"(?:未来|接下来|next\s+)\s*(\d{1,3}|[一二两三四五六七八九十])\s*(?:个)?\s*"
                      r"(交易日|天|日|周|weeks?|(?:trading )?days?)", assessment.get("test") or "", re.I)
    timing = {"elapsedMinutes": age}
    if match:
        raw, unit = match.groups()
        days = int(raw) if raw.isdecimal() else "〇一二三四五六七八九十".index(raw.replace("两", "二"))
        days *= 7 if unit == "周" or unit.lower().startswith("week") else 1
        timing["early"] = bool(days and age < days * 1440 and assessment.get("verdict") == "supported")
    return timing


def proposal(reply):
    """Keep bounded application fields only, never raw provider text, discarded prefixes or hidden reasoning."""
    if not isinstance(reply, dict):
        return None
    rows = reply.get("targets")
    if not isinstance(rows, list):
        if not any(k in reply for k in ("outlook", "review_minutes", "watch", "next_test")):
            return None
        rows = []

    def scalar(value, size):
        if isinstance(value, str):
            return value.replace("\x00", "")[:size]
        if type(value) in (int, float) and -1e20 < value < 1e20 and math.isfinite(value):
            return value
        return None

    parameters = {k: scalar(reply[k], 40) for k in ("review_minutes", "drawdown_pct") if k in reply}
    for field in ("watch", "price_levels"):
        values = reply.get(field)
        if not isinstance(values, dict):
            continue
        for symbol, value in list(values.items())[:32]:
            key = f"{field}.{scalar(symbol, 96)}"
            if field == "price_levels" and isinstance(value, dict):
                for side in ("above", "below"):
                    if side in value:
                        parameters[f"{key}.{side}"] = scalar(value[side], 40)
            else:
                parameters[key] = scalar(value, 40)

    return {"outlook": scalar(reply.get("outlook"), 900), "parameters": parameters,
            "targets": [[scalar(x.get("symbol"), 96), scalar(x.get("pct"), 32),
                         scalar(x.get("reason"), 900)] for x in rows[:32] if isinstance(x, dict)],
            "count": len(rows), "verdict": scalar(reply.get("verdict"), 32),
            "nextTest": scalar(reply.get("next_test"), 480), "lesson": scalar(reply.get("lesson"), 480)}


def evaluate(observation, cfg, result, names, at):
    targets = list(result.get("targets") or [])
    capture = observation.get("audit_capture") or {}
    original = capture.get("proposal", observation.get("proposal"))
    revision = capture.get("revision")
    # A discarded proposal must never supply the rationale used by the execution guard.
    final = (revision.get("proposal") if revision else original) or {}
    seen = {t["symbol"] for t in targets}
    for key, _, _ in final.get("targets", []):
        if isinstance(key, str) and key in names and key not in seen:
            targets.append({"symbol": key})
            seen.add(key)
    reasons = [(k, r) for k, _, r in final.get("targets", []) if isinstance(k, str) and isinstance(r, str)]
    outlook = result.get("outlook") or final.get("outlook")
    conflicts = identity_conflicts(names, targets, reasons or result.get("rationale", []),
                                   outlook if isinstance(outlook, str) else "")
    dates = observation.get("sessions", {})
    return {
        "policy": "model_self_correction", "kind": observation.get("account_kind", "broker"),
        "cohort": observation.get("cohort"), "poolSize": len(observation.get("pool_members") or cfg.get("instruments", [])),
        "sessions": dates, "conflicts": conflicts, "systemWatch": result.get("system_watch", []),
        "coverage": {"eligible": len(observation.get("eligible", [])),
                     "closeOnly": len(observation.get("close_only", []))},
        "account": {"equity": observation.get("equity"), "weights": observation.get("weights", {})},
        "evidence": result.get("queries", []), "nextTest": result.get("next_test"),
        "timing": hypothesis(result.get("review_of_previous"), at),
        "proposal": original, "stage": capture.get("stage"), "revision": revision,
        "screenRetry": capture.get("screenRetry"),
        **({"tradeCycles": observation["journal"]["trades"]} if (observation.get("journal") or {}).get("trades") else {}),
        "risk": {k: cfg.get(k, 0) for k in ("stop", "take", "cap", "drawdown", "min_trade", "fee_buffer")},
        "modelDrawdown": cfg.get("manager_drawdown") or result.get("drawdown_pct"),
    }

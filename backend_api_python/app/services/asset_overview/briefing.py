"""Measured portfolio sensitivities and same-scope follow-up for daily reports."""
import hashlib
import json
from datetime import datetime

from . import daily


def key(row):
    return row["market"], row["symbol"]


def watch_scope(snap, paper):
    points = snap.get("dailyBases", {}).get("paper" if paper else "live", [])
    if not points or points[-1]["at"] != snap["at"]:
        return None
    point = points[-1]
    raw = json.dumps([paper, point["epoch"], sorted(point["scope"])])
    return hashlib.sha256(raw.encode()).hexdigest()


def prior_watch(previous, scope, now):
    watch = ((previous or {}).get("summary") or {}).get("watch") or {}
    if (scope and watch.get("scope") == scope and not previous.get("failed")
            and previous.get("at") and 0 < now - previous["at"] <= 3 * daily.DAY):
        return watch
    return {}


def sensitivity(row):
    return dict(market=row["market"], symbol=row["symbol"], net=row["net_usd"],
                share_of_gross_pct=row.get("share_of_observed_gross_pct"))


def price_scenarios(payload, rate):
    """Apply the same FX rate to both observations and round only in the reporting currency."""
    risks = payload["sensitivity"]
    rows = [risks["largest_directional"]] if "largest_directional" in risks else []
    if "follow_up" in risks:
        rows.extend(risks["follow_up"][k] for k in ("previous", "current"))
    rows.extend(item["exposure"] for item in payload["news"]["items"])
    for row in rows:
        net = row["net"] / rate
        row.update(net=round(net, 2), if_up_1pct=round(net / 100, 2), if_down_5pct=round(-net / 20, 2))


def enrich(payload, ranked, previous, scope, now):
    """Compute amounts in USD before display conversion. Do not attribute a move to a headline."""
    watch = {"scope": scope} if scope else {}
    incomplete = {key(p) for p in payload["positions"]
                  if p.get("notional" if p.get("contract") else "value") is None or p.get("fixed_price")}
    priced = {key(r): r for r in ranked if key(r) not in incomplete}
    risks = payload["sensitivity"] = {}
    if priced:
        leader = max(priced.values(), key=lambda r: abs(r["net_usd"]))
        risks["largest_directional"] = sensitivity(leader)
        if scope:
            watch["risk"] = dict(risks["largest_directional"])
    old = previous.get("risk")
    if old and key(old) in priced:
        risks["follow_up"] = dict(previous_at_utc=previous["as_of"], previous=old.copy(),
                                  current=sensitivity(priced[key(old)]))

    news = payload["news"]
    period = payload["performance"].get(payload["comparison"].get("period"))
    start = datetime.fromisoformat(period["start_utc"]) if period else None
    candidates = []
    for item in news["items"]:
        if key(item) not in priced or item["priority"] > 1:
            continue
        event = dict(item, exposure=sensitivity(priced[key(item)]))
        if start:
            event["within_period"] = datetime.fromisoformat(item["published"].replace("Z", "+00:00")) >= start
        candidates.append(event)
    candidates.sort(key=lambda e: (e["priority"], not e.get("within_period", True),
                                   -abs(e["exposure"]["net"])))
    last = previous.get("event")
    if last and key(last) in priced:
        related = next((e for e in candidates if key(e) == key(last)), None)
        if (related and related["headline"] != last["headline"]
                and datetime.fromisoformat(related["published"].replace("Z", "+00:00"))
                > datetime.fromisoformat(previous["as_of"])):
            related["previous_context"] = last
            candidates = [related] + [e for e in candidates if e is not related]
        else:
            if related:
                candidates.remove(related)
            checked = last["symbol"] in news.get("checked", []) and last["symbol"] not in news.get("failed", [])
            news["prior_check"] = dict(symbol=last["symbol"], market=last["market"],
                                       status="no_new_evidence" if checked else "unavailable")
    news["items"] = candidates[:3]
    if scope:
        watch["as_of"] = daily.utc(now)
        if news["items"]:
            watch["event"] = {k: news["items"][0][k] for k in
                              ("symbol", "market", "source", "headline", "published")}
        elif last and key(last) in priced:
            published = datetime.fromisoformat(last["published"].replace("Z", "+00:00"))
            if now - published.timestamp() <= 3 * daily.DAY:
                watch["event"] = last
    return watch

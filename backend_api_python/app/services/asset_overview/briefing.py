"""Measured portfolio sensitivities and same-scope follow-up for daily reports."""
import hashlib
import json
from collections import Counter
from datetime import datetime

from . import daily


def key(row):
    return row["market"], row["symbol"]


def _table(records):
    """Factor repeated fields out of long lists without losing instruments or sources."""
    if len(records) < 40:
        return records
    shared = {k: v for k, v in records[0].items()
              if v is not None and all(row.get(k) == v for row in records)}
    columns = list(dict.fromkeys(k for row in records for k in row if k not in shared))
    return dict(shared=shared, columns=columns, rows=[[r.get(k) for k in columns] for r in records])


def model_input(payload):
    news = payload["news"].copy()
    for field in ("items", "coverage", "instruments"):
        if field in news:
            news[field] = _table(news[field])
    facts = dict(payload, positions=_table(payload["positions"]), news=news)
    return json.dumps(facts, ensure_ascii=False, allow_nan=False, separators=(",", ":"))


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


def convert_exposures(payload, rate):
    """Apply the same FX rate to both observations and round only in the reporting currency."""
    risks = payload["sensitivity"]
    rows = [risks["largest_directional"]] if "largest_directional" in risks else []
    if "follow_up" in risks:
        rows.extend(risks["follow_up"][k] for k in ("previous", "current"))
    rows.extend(item["exposure"] for item in payload["news"]["items"] if item.get("exposure"))
    for row in rows:
        for field in ("net", "unrealized"):
            if row.get(field) is not None:
                row[field] = round(row[field] / rate, 2)


def event_context(row, leader, losses, period):
    exposure = sensitivity(row)
    exposure["unrealized"] = row["unrealized_usd"]
    if (row["unrealized_usd"] or 0) < 0:
        exposure["share_of_known_unrealized_losses_pct"] = round(-100 * row["unrealized_usd"] / losses, 2)
    if row["net_usd"] and key(leader) != key(row):
        exposure["largest_to_this_abs_net_ratio"] = round(abs(leader["net_usd"] / row["net_usd"]), 2)
    if period:
        effects = [e for e in period["main_price_effects"] if key(e) == key(row)]
        if effects:
            exposure["observed_price_effects"] = effects
    return exposure


def _new_events(news, held, previous, watch, now):
    """Exclude repeats per instrument, retaining unrelated updates and stronger evidence."""
    last = previous.get("event")
    seen = {k: until for k, until in previous.get("seen", {}).items() if until >= now}
    events = []
    for item in news["items"]:
        if key(item) not in held:
            continue
        identity = [*key(item), item.get("headline", "").casefold(), item.get("evidence")]
        digest = hashlib.sha256(json.dumps(identity).encode()).hexdigest()[:24]
        if digest in seen:
            continue
        stamp = datetime.fromisoformat(item["published"].replace("Z", "+00:00"))
        seen[digest] = int(stamp.timestamp()) + daily.NEWS_WINDOW
        if (last and key(last) == key(item) and item.get("headline") == last["headline"]
                and (last.get("evidence") == item.get("evidence") or not last.get("evidence"))):
            continue
        events.append(dict(item))
    if watch:
        watch["seen"] = seen
    counts = Counter(map(key, events))
    for row in news.get("coverage", []):
        row["newEvents"] = counts[key(row)]
    return events


def _follow_up(news, candidates, last, as_of):
    related = next((e for e in candidates if key(e) == key(last)
                    and datetime.fromisoformat(e["published"].replace("Z", "+00:00"))
                    > datetime.fromisoformat(as_of)), None)
    if related:
        related["previous_context"] = last
        candidates.remove(related)
        candidates.insert(0, related)
    else:
        if "coverage" in news:
            checked = any(key(row) == key(last) and row["status"] == "complete" for row in news["coverage"])
        else:
            checked = last["symbol"] in news.get("checked", []) and last["symbol"] not in news.get("failed", [])
        news["prior_check"] = dict(symbol=last["symbol"], market=last["market"],
                                   status="no_new_evidence" if checked else "unavailable")


def enrich(payload, ranked, previous, scope, now):
    """Compute amounts in USD before display conversion. Do not attribute a move to a headline."""
    watch = {"scope": scope} if scope else {}
    incomplete = {key(p) for p in payload["positions"]
                  if p.get("notional" if p.get("contract") else "value") is None or p.get("fixed_price")}
    priced = {key(r): r for r in ranked if key(r) not in incomplete}
    risks = payload["sensitivity"] = {}
    leader = max(priced.values(), key=lambda r: abs(r["net_usd"]), default=None)
    losses = sum(max(0, -(r["unrealized_usd"] or 0)) for r in priced.values())
    if leader:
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
    end = datetime.fromisoformat(period["end_utc"]) if period else None
    held = {key(r) for r in payload["positions"] if r["market"] != "Cash"}
    candidates = _new_events(news, held, previous, watch, now)
    for event in candidates:
        if start:
            published = datetime.fromisoformat(event["published"].replace("Z", "+00:00"))
            event["within_period"] = start <= published <= end
    candidates.sort(key=lambda e: (e["priority"], not e.get("within_period", True),
                                   -abs(priced.get(key(e), {}).get("net_usd", 0))))
    last = previous.get("event")
    if last and key(last) in held:
        _follow_up(news, candidates, last, previous["as_of"])

    # Lead with one event per holding, then provide the other evidence without repeating its exposure.
    first, extra = {}, []
    for event in candidates:
        instrument = key(event)
        if instrument in first:
            extra.append(event)
            continue
        first[instrument] = event
        row = priced.get(instrument)
        event["exposure"] = event_context(row, leader, losses, period) if row else None
    news["items"] = [*first.values(), *extra]
    if scope:
        watch["as_of"] = daily.utc(now)
        if news["items"]:
            watch["event"] = {k: news["items"][0][k] for k in
                              ("symbol", "market", "source", "headline", "published", "evidence")
                              if k in news["items"][0]}
        elif last and key(last) in held:
            published = datetime.fromisoformat(last["published"].replace("Z", "+00:00"))
            if now - published.timestamp() <= daily.NEWS_WINDOW:
                watch["event"] = last
    return watch

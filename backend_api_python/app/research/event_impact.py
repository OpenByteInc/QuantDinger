"""Issuer news and observed price windows for research snapshots only."""

from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, urlsplit
from xml.etree import ElementTree

from .fundamentals import finite_number

_TOPICS = (
    ("governance", r"\b(?:resign(?:ed|s|ation|ing)?|oust(?:ed|s|er)?|step(?:s|ped|ping)? down|"
                   r"board of directors|board (?:says|asks|votes|calls|tells|weigh\w*|consider\w*|consult\w*))\b"
                   r"|\b(?:CEO|CFO|chief executive|board)\b.{0,80}\b(?:appoint\w*|replac\w*|succession|leaves?|return\w*|fired)\b"
                   r"|\b(?:appoint\w*|replac\w*|reinstat\w*|fires?)\b.{0,80}\b(?:CEO|CFO|chief executive|director)\b"
                   r"|董事[会會]|辞职|辭職|辞任|辭任|罢免|罷免|离任|離任|复职|復職"),
    ("regulation", r"antitrust|scrutiny|lawsuit|litigation|probes?\b|regulatory|regulator|investigation|export[ -]controls?\b"
                   r"|制裁|反垄断|反壟斷|调查|調查|诉讼|訴訟|罚款|罰款|監管|监管"),
    ("guidance", r"guidance|outlook|profit warning|profit alert|盈警|預警|预警|指引|展望|盈喜"),
    ("earnings", r"earnings|results|revenue|net income|sales\b|margin|财报|財報|業績|业绩|营收|營收|盈利|利潤|利润|销售|銷售"),
    ("capital_return", r"dividend|repurchas|buyback|回購|回购|購回|购回|派息|股息|分红|分紅"),
    ("deal", r"acqui(?:si|r)|merger|joint venture|partnership|divest|sale of|takeover|收購|收购|併購|并购|合資|合资|合作|出售"),
    ("financing", r"debt|financing|offering|issuance|convertible|增发|增發|配股|发债|發債|融资|融資"),
    ("operations", r"launch|supply|shipment|production|\borders?\b|delivery|deliveries|contract|推出|发布|發布|訂單|订单|交付|供应|供應|投产|投產|中標|中标|簽約|签约"),
)
_NOISE = re.compile(
    r"stock price (and data|today)|quote and history|price prediction|is now a good time|should you buy"
    r"|tokenized stock|xstock|coinmarketcap|歷來價格|最近內幕交易|歷來資料|歷史股價|财报日期，财务报告|財報日期，財務報告"
    r"|\([A-Z0-9-]+\.(?:BK|VI|DE|L|TO|F|MX|SW|BE)\)|大手買入|大手賣出|大手买入|大手卖出|異動快報|异动快报|个股快讯", re.I,
)


def fetch_news_snippets(market, symbol, name, *, aliases=(), http=None, supply=False, finance=False):
    """Use publisher summaries from a fixed feed. Never fetch user- or feed-provided links."""
    import requests
    from app.data_providers.asset_events import asset_terms, attributable, clean_text, published_at

    if market == "HKStock" and name and name.isascii():
        name = re.sub(r"(?i)\s+(?:holdings?\s+)?(?:inc\.?|limited|ltd\.?)$", "", name)
    terms = asset_terms(market, symbol, name, aliases=aliases)
    terms = [term for term in terms if not term.isdigit() and len(term) > 1]
    names = [term for term in terms if not term.upper().endswith(".HK") and term != symbol]
    if not names and market == "HKStock":
        return []
    if market == "HKStock":
        name = min((s for s in names if not s.isascii()), key=len, default=min(names, key=len))
    query = f"{name} {symbol}".strip() if market == "USStock" else name
    if not terms or not query:
        return []
    if supply:
        topic = '供应商 OR 采购 OR 订单 OR 供應商' if market == "HKStock" else 'supplier OR "supply agreement" OR procurement'
        query = f'"{name[:74]}" ({topic})'
    endpoint = "https://www.bing.com/news/search"
    params = {"format": "rss", "q": query[:150]}
    if finance:
        endpoint = "https://feeds.finance.yahoo.com/rss/2.0/headline"
        params = {"s": symbol, "region": "US", "lang": "en-US"}
    with (http or requests).get(
        endpoint, params=params, timeout=(4, 6), allow_redirects=False, stream=True,
    ) as response:
        response.raise_for_status()
        if response.status_code != 200:
            return []
        body = bytearray()
        for chunk in response.iter_content(32768):
            body.extend(chunk)
            if len(body) > 1_000_000:
                return []
    if b"<!DOCTYPE" in body.upper():
        return []
    rows = []
    for node in ElementTree.fromstring(body).findall("./channel/item")[:25]:
        title = clean_text(node.findtext("title"))[:240]
        summary = clean_text(node.findtext("description"))[:480]
        stamp = published_at(node.findtext("pubDate"))
        if not title or not summary or not stamp or not attributable(title if finance else title + " " + summary, terms):
            continue
        try:
            url = node.findtext("link") or ""
            if not finance:
                link = urlsplit(url)
                if link.hostname != "www.bing.com" or link.path != "/news/apiclick.aspx":
                    continue
                url = parse_qs(link.query).get("url", [""])[0]
            target = urlsplit(url)
            if target.scheme != "https" or not target.hostname or target.username or len(url) > 1600:
                continue
        except ValueError:
            continue
        publisher = clean_text(node.findtext("{*}Source"))[:80] or (target.hostname if finance else "Bing News")
        rows.append({"headline": title, "summary": summary, "source": publisher, "url": url,
                     "datetime": stamp, "asset_relevance": "direct", "event_kind": "news",
                     "evidence_depth": "snippet", "sentiment": "unknown"})
    return rows


def _topic(row):
    text = str(row.get("headline") or "") + " " + str(row.get("summary") or "")
    return next((topic for topic, pattern in _TOPICS if re.search(pattern, text, re.I)), "other")


def _window(stamp, closes):
    try:
        t = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
        if t.tzinfo is None:
            return {}
        index = next((i for i, (dt, _) in enumerate(closes) if dt > t), None)
        if not index:
            return {}
        prev, bar = closes[index - 1][1], closes[index][1]
        base = finite_number(prev["close"])
        first = finite_number(bar["close"])
        if not base or base < 0 or not first or first < 0:
            return {}
        result = {"basis": "previous_close_to_first_close_after_publication",
                  "base_session": prev["session"], "first_session": bar["session"],
                  "base_close": base, "first_close": first, "adjustment": bar.get("adjustment"),
                  "return_pct": round((first / base - 1) * 100, 4)}
        if index >= 20:
            volumes = [finite_number(b.get("volume")) for _, b in closes[index - 20:index + 1]]
            if all(v is not None and v >= 0 for v in volumes) and sum(volumes[:-1]) > 0:
                result["volume_vs_prior_20x"] = round(volumes[-1] * 20 / sum(volumes[:-1]), 3)
        if index + 2 < len(closes):
            third = closes[index + 2][1]
            last = finite_number(third.get("close"))
            if last and last > 0:
                result.update(third_session=third["session"], third_close=last,
                              three_session_return_pct=round((last / base - 1) * 100, 4))
        return result
    except (KeyError, ValueError, TypeError, AttributeError, OverflowError):
        return {}


def rank_events(rows, market, bars, now):
    """Use only uninterrupted, completed trading sessions; co-movement does not imply causality."""
    from app.services.market_schedule import _calendar

    closes = []
    if bars:
        try:
            calendar = _calendar(market)
            for bar in bars[-32:]:
                end = calendar.session_close(bar["session"]).to_pydatetime().astimezone(timezone.utc)
                if end <= now:
                    closes.append((end, bar))
        except (KeyError, ValueError, TypeError, AttributeError, OverflowError):
            closes = []
    events = []
    for row in rows:
        if _NOISE.search(str(row.get("headline") or "")):
            continue
        event = {**row, "topic": _topic(row)}
        reaction = _window(row.get("datetime"), closes)
        if reaction:
            event["observed_window"] = reaction
        events.append(event)
    events.sort(key=lambda item: (
        item.get("datetime") or "", item["topic"] != "other", bool(item.get("summary"))
    ), reverse=True)
    by_title = {}
    for event in events:
        title = str(event.get("headline") or "").removesuffix(" - " + str(event.get("source") or ""))
        title = re.sub(r"財經新聞\s*Financial News\s*$", "", title, flags=re.I)
        key = re.sub(r"[\W_]+", "", title.casefold())
        if not key:
            continue
        previous = by_title.get(key)
        if previous:
            # Preserve the latest publication time. For other same-day
            # syndications, prefer an excerpt with its own original source.
            same_day = (previous.get("datetime") or "")[:10] == (event.get("datetime") or "")[:10]
            if previous is events[0] or not same_day or previous.get("summary") or not event.get("summary"):
                continue
        by_title[key] = event
    selected = sorted(by_title.values(), key=lambda item: item.get("datetime") or "", reverse=True)
    # Keep the newest item and surface distinct risk events across a weekend.
    if not selected:
        return []
    now = now.astimezone(timezone.utc)
    cutoff = (now - timedelta(days=3)).isoformat().replace("+00:00", "Z")
    priority = [selected[0]]
    topics = {"governance", "regulation"} - {selected[0]["topic"]}
    for event in selected[1:]:
        if event["topic"] in topics and (event.get("datetime") or "") >= cutoff:
            priority.append(event)
            topics.remove(event["topic"])

    # Give the three-item card different publisher/topic pairs before
    # repeating a publisher's coverage of the same event in another locale.
    def coverage(event):
        return event.get("source"), event["topic"], (event.get("datetime") or "")[:10]

    covered = {coverage(event) for event in priority}
    for event in selected[:5]:
        if len(priority) >= 3:
            break
        if coverage(event) not in covered:
            priority.append(event)
            covered.add(coverage(event))
    # Retain a recent excerpt even on days with a flood of headline-only rows.
    day = (now - timedelta(days=1)).isoformat().replace("+00:00", "Z")
    if not any(event.get("summary") for event in priority):
        snippet = next((e for e in selected if e.get("summary") and (e.get("datetime") or "") >= day), None)
        if snippet:
            priority.append(snippet)
    return (priority + [event for event in selected if event not in priority])[:10]

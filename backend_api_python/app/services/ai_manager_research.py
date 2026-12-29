"""Read-only, scope-checked research for one portfolio review."""
from __future__ import annotations

import time
from concurrent.futures import ThreadPoolExecutor, wait

from app.research import equity_client
from app.research.equity_context import canonical, card
from app.services.ai_manager_evidence import bounded, project
from app.services.strategy_v2.instruments import parse_instrument

# Only the public ticker and a server-owned topic leave the research boundary.
SEARCH = {
    "earnings_call": "latest earnings call guidance margins",
    "competition": "competitors market share industry pricing",
    "valuation": "valuation peer multiples cash flows",
    "supply": "suppliers customers supply chain",
    "regulation": "regulatory investigation litigation",
    "insiders": "insider trading management changes",
    "catalysts": "upcoming earnings product launch catalysts",
    "risks": "risk warnings debt downgrade",
    "breaking_news": "latest company news",
    "governance": "board CEO resignation management changes succession",
    "gap": "stock price gap today why shares moved premarket news",
    "guidance": "earnings revenue outlook guidance revisions forecast",
    "liquidity": "market liquidity trading volume bid ask spread halt",
    "capital": "stock buyback offering dilution dividend announcement",
    "filing_news": "investor relations latest regulatory filing material event",
    "contracts": "contract awards cancellations customer demand backlog",
    "industry": "industry sector trends macro sensitivity interest rates",
    "options_flow": "options implied volatility short interest earnings risk",
}
DOMAINS = {
    "financials": ("financial_periods", "fundamental", "revenue"),
    "filings": ("events", "capital_events"),
    "operations": ("company", "supply_chain", "hiring"),
    "news": ("news",), "options": ("options",), "macro": ("macro", "macro_series"),
}
CRYPTO_SEARCH = {
    "breaking_news": "latest cryptocurrency market news",
    "risks": "crypto security incident exploit delisting regulatory risk",
    "catalysts": "network upgrade token unlock ETF institutional demand",
    "flows": "on-chain exchange flows stablecoin liquidity",
}
MAX_QUERIES = 12
MAX_EXTERNAL = 4
MAX_PICKS = 24
NO_DATA = frozenset({"pending", "unavailable", "empty", "disabled", "invalid", "stale", "failed", "timeout"})


def _domain(data, topic):
    values = {k: data[k] for k in DOMAINS[topic] if data.get(k)}
    status = data.get("status") or "unavailable"
    if not values and status in {"ready", "partial"}:
        status = "empty"
    return bounded({"status": status, "as_of": data.get("as_of"), **values}, chars=350, items=5)


def completed_topics(pending):
    """A cache miss never schedules collection or wakes a model."""
    from functools import partial
    from app.services.ai_allocation import snapshot
    from app.services.ai_manager_sources import gather, _READERS

    jobs = {k: (_READERS, partial(snapshot, k, cached_only=True)) for k, t in pending if t in DOMAINS}
    results = gather(None, jobs, timeout=6) if jobs else {}
    return [[k, t] for k, t in pending if k in results and t in DOMAINS
            and _domain(results[k][0], t)["status"] in {"ready", "partial"}]


def overview(market, eligible):
    if market not in ("USStock", "HKStock"):
        return {}
    codes = {}
    for key in eligible:
        try:
            asset = parse_instrument(key)
            codes[canonical(market, asset.symbol)] = key
        except ValueError:
            continue
    snapshot = equity_client.cached_headlines(market, list(codes))
    if not snapshot:
        return {"status": "unavailable"}
    return {"snapshots_last_48h": snapshot["coverage"], "universe": len(eligible),
            "recent_sample": [[codes[s], date, kind, headline] for s, date, kind, headline
                              in snapshot["items"] if s in codes][:60]}


def monitored_headlines(market, keys):
    """Only new, dated filings and material news on holdings or watched names can wake a review."""
    from datetime import datetime, timedelta, timezone
    import re

    if market == "Crypto":
        from functools import partial
        from app.services.ai_manager_sources import _OPTIONAL, _crypto_news, gather, public, public_enabled

        if not public_enabled(market):
            return None
        jobs = {}
        ordered = sorted(keys)
        start = int(time.time() // 300) * MAX_PICKS % max(1, len(ordered))
        for key in (ordered[start:] + ordered[:start])[:MAX_PICKS]:
            asset = parse_instrument(key)
            if asset.market == "Crypto" and asset.market_type == "spot":
                jobs[key] = (_OPTIONAL, partial(public, _crypto_news, asset.symbol))
        results = gather(None, jobs, timeout=10)
        if not results:
            return None
        snapshot = {"recent_sample": [[k, str(r.get("datetime") or "")[:10], "news", r.get("headline") or ""]
                                      for k in sorted(results) for r in results[k]]}
    else:
        snapshot = overview(market, sorted(keys))
    if "recent_sample" not in snapshot:
        return None
    today = datetime.now(timezone.utc).date()
    recent = (today - timedelta(days=1)).isoformat()
    material = re.compile(
        r"earnings|results|guidance|profit warning|investigation|bankrupt|merger|acquisition|halt|recall|"
        r"dividend|restatement|resigns|default|delist|lawsuit|sanction|exploit|hack|depeg|ETF|token unlock|"
        r"network outage|hard fork|業績|业绩|盈利|財報|财报|"
        r"調查|调查|停牌|收購|收购|併購|并购|派息|違約|违约|退市|回購|回购", re.I)
    return [[key, date, kind, title] for key, date, kind, title in snapshot["recent_sample"]
            if key in keys and recent <= date <= today.isoformat()
            and (kind == "filing" or material.search(title))]


def _read(symbol, topic):
    asset = parse_instrument(symbol)
    crypto = asset.market == "Crypto"
    topics = CRYPTO_SEARCH if crypto else SEARCH
    if topic in topics and asset.market in ("USStock", "HKStock", "Crypto"):
        from app.services.ai_manager_sources import public_enabled
        from app.services.search import get_search_service

        if not public_enabled(asset.market):
            return {"status": "disabled"}
        name = asset.symbol.split("/")[0] if crypto else canonical(asset.market, asset.symbol)
        query = name + " " + topics[topic]
        days = 3 if topic in {"gap", "breaking_news", "governance"} else 30
        result = get_search_service().search_free_first(query, max_results=4, days=days)
        rows = [{"title": r.title[:160], "source": r.source[:64], "date": r.published_date,
                 "url": r.url[:240], "excerpt": r.snippet[:350]} for r in result.results[:4]]
        return {"status": "unverified_search" if rows else "empty", "items": rows}
    if not equity_client.enabled(asset.market, "professional") or topic not in DOMAINS:
        return {"status": "unavailable"}
    response = equity_client.read(asset.market, asset.symbol, "professional")
    data = equity_client.analysis_data(response)
    if not data:
        return {"status": response.get("status", "unavailable")}
    brief = card(data)
    brief.update(project(brief))
    return _domain(dict(brief, status=response["status"], as_of=data.get("collected_at")), topic)


def _safe_read(symbol, topic):
    try:
        return bounded(_read(symbol, topic), chars=350, items=5)
    except Exception:
        return {"status": "unavailable"}


class ResearchDesk:
    def __init__(self, market, requested_at):
        self.market = market
        self.deadline = time.monotonic() + min(270, 270 - (time.time() - requested_at))
        self.results = {}
        self.skipped = 0
        self.paused = {}
        self.snapshots = {}

    def resume(self, state, allowed):
        now = time.time()
        arrived = {(s, t) for s, t in state.get("research_ready", [])}
        arrived.update((s, "source/snapshot") for s, _ in state.get("research_ready", []))
        for s, topic, status, until in state.get("research_limits", []):
            if s not in allowed or until <= now or ((s, topic) in arrived and status == "pending"):
                continue
            self.paused[s, topic] = (status, until)

    def limits(self):
        return [[s, t, status, until] for (s, t), (status, until) in list(self.paused.items())[-128:]]

    def _remember(self, key, status):
        if status in NO_DATA:
            # Skipping an unavailable source must never extend its original deadline.
            ttl = 1800 if status in {"pending", "stale"} else 3600
            self.paused.setdefault(key, (status, int(time.time()) + ttl))
        elif status != "cooldown":
            self.paused.pop(key, None)

    def source_limits(self, keys):
        return {(k, t.removeprefix("source/")): v[0] for (k, t), v in self.paused.items()
                if k in keys and t.startswith("source/")}

    def observe(self, research):
        for symbol, data in research.items():
            if self.market in ("USStock", "HKStock") and data.get("status") and not data.get("snapshot_paused"):
                self.snapshots[symbol] = data
                self._remember((symbol, "source/snapshot"), data["status"])
            for source in data.get("missing", []):
                if source in {"valuation", "southbound", "flows", "derivatives", "options"}:
                    self._remember((symbol, "source/" + source), "unavailable")

    def remaining(self):
        seconds = self.deadline - time.monotonic()
        if seconds < 5:
            raise TimeoutError("review_expired")
        return seconds

    def directions(self):
        if self.market == "Crypto":
            return ('Optional "queries":[{"symbol":"full key","topic":"risks"}]. Only use topics '
                    + ", ".join(CRYPTO_SEARCH) + '. At most four public searches. Verify untrusted leads.')
        if self.market not in ("HKStock", "USStock"):
            return "No extra queries available. Use the supplied data."
        return (
            'Optionally request specific evidence in "queries":[{"symbol":"full key","topic":"filings"}]. '
            'Use scoped symbols only. Research topics: ' + ", ".join(DOMAINS) +
            '. Public search topics: ' + ", ".join(SEARCH) +
            '. Max 12 distinct queries total including at most 4 public searches. '
            'Choose the most relevant lookup yourself. If the research store is missing or stale, '
            'use public searches for time-sensitive developments and gap explanations. '
            'Check publication dates and issuer identity. Search snippets are leads, not verified facts. '
            'Missing coverage is unknown, not absence of risk.'
        )

    def supplement(self, research, allowed):
        """Use spare search capacity for missing issuer evidence, with a short deadline."""
        from app.services.ai_manager_sources import public_enabled

        if not research or self.remaining() < 120 or not public_enabled(self.market):
            return
        requested = {symbol for symbol, _ in self.results}
        candidates = [symbol for symbol, data in research.items()
                      if symbol not in requested and symbol in allowed
                      and (data.get("status") in {"stale", "unavailable"} or
                           ("daily_close_volume" in data and not (data.get("news") or data.get("events"))))]
        jobs = [dict(symbol=k, topic="breaking_news") for k in candidates[:2]]
        if len(allowed) == 1 and self.market in ("USStock", "HKStock"):
            jobs.extend(dict(symbol=k, topic="valuation") for k, data in research.items()
                        if data.get("valuation") or data.get("fundamental"))
        if jobs:
            self.query(jobs, allowed, optional=True, timeout=8)

    def query(self, batch, allowed, *, optional=False, timeout=None):
        from app.services.ai_manager import _instrument_key

        if batch is None or batch == []:
            return False
        if optional and isinstance(batch, dict):
            batch = [batch]
        if not isinstance(batch, list) or len(batch) > 128:
            if optional:
                self.skipped += 1
                return False
            raise ValueError("invalid_queries")
        jobs = []
        for request in batch:
            if optional and isinstance(request, dict) and set(request) <= {"symbol", "topic", "reason"}:
                request = {k: v for k, v in request.items() if k != "reason"}
            if not isinstance(request, dict) or set(request) != {"symbol", "topic"}:
                if optional:
                    self.skipped += 1
                    continue
                raise ValueError("invalid_query")
            try:
                symbol = _instrument_key(request["symbol"], allowed)
            except ValueError:
                if not optional:
                    raise
                self.skipped += 1
                continue
            topic = request["topic"]
            if not isinstance(topic, str):
                if optional:
                    self.skipped += 1
                    continue
                raise ValueError("unknown_topic")
            if optional:
                topic = topic.strip().lower()
                topic = {"earnings": "earnings_call", "fundamentals": "financials",
                         "company": "operations", "catalyst": "catalysts"}.get(topic, topic)
            valid = topic in CRYPTO_SEARCH if self.market == "Crypto" else topic in SEARCH or topic in DOMAINS
            if not valid:
                if optional:
                    self.skipped += 1
                    continue
                raise ValueError("unknown_topic")
            job = (symbol, topic)
            if job in self.results or job in jobs:
                if self.results.get(job, {}).get("status") in NO_DATA:
                    self.skipped += 1
                continue
            if job in self.paused or (topic in DOMAINS and (symbol, "source/snapshot") in self.paused
                                      and symbol not in self.snapshots):
                self.skipped += 1
                if len(self.results) < MAX_QUERIES:
                    self.results[job] = {"status": "cooldown"}
                continue
            jobs.append(job)
        if not jobs:
            return False
        topics = CRYPTO_SEARCH if self.market == "Crypto" else SEARCH
        external = sum(t in topics for _, t in self.results)
        tasks = []
        for job in jobs:
            public = job[1] in topics
            if len(tasks) + len(self.results) >= MAX_QUERIES or (public and external >= MAX_EXTERNAL):
                self.skipped += 1
                continue
            external += int(public)
            tasks.append(job)
        if not tasks:
            return False
        timeout = min(timeout or 12, self.remaining())
        pool = ThreadPoolExecutor(max_workers=4)
        try:
            work = {}
            for symbol, topic in tasks:
                if topic in DOMAINS and symbol in self.snapshots:
                    self.results[symbol, topic] = _domain(self.snapshots[symbol], topic)
                else:
                    work[symbol, topic] = pool.submit(_safe_read, symbol, topic)
            done, _ = wait(work.values(), timeout=timeout)
            for job, future in work.items():
                self.results[job] = future.result() if future in done else {"status": "unavailable"}
            for job in tasks:
                self._remember(job, self.results[job]["status"])
        finally:
            pool.shutdown(wait=False, cancel_futures=True)
        return True

    def findings(self):
        return [dict(symbol=k, topic=t, result=result) for (k, t), result in self.results.items()]

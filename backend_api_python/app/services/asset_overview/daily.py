"""Scoped daily attribution and public evidence for portfolio reports."""
import math
import re
import unicodedata
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, wait
from datetime import datetime, timezone

DAY = 86400
NEWS_WINDOW = 7 * DAY
NEWS_TIMEOUT = 40
_news_workers = ThreadPoolExecutor(max_workers=6, thread_name_prefix="portfolio_news")


def utc(stamp):
    return datetime.fromtimestamp(stamp, timezone.utc).isoformat()


def observation(snap, book, paper):
    """Only compare the same valued accounts. Keep contract marks separate by venue."""
    covered = [a for a in snap["accounts"] if a["paper"] == paper and not a.get("stale")
               and not a.get("partial") and a.get("total") is not None]
    if not covered or (not paper and snap["missing"]):
        return None
    scope = sorted(a["id"] for a in covered)
    flows = (sum(book.get("paperFlows", {}).get(k, 0) for k in scope)
             if paper else book.get("flows", 0))
    values = {}
    for account in covered:
        for row in account["rows"]:
            mark = row.get("mark")
            fx = snap["rates"].get(row["currency"])
            contract = bool(row.get("contract"))
            if not mark or not fx or (contract and row.get("notional") is None):
                continue
            sign = -1 if row.get("side") == "short" else 1
            key = (account["id"], row["market"], row["symbol"], row["currency"],
                   contract, row.get("side", "long"))
            if key in values:
                values[key] = None
            else:
                values[key] = [sign * row["quantity"], mark, fx]
    return dict(at=snap["at"], total=sum(a["total"] for a in covered), flows=flows, scope=scope,
                references={key: snap.get(key) for key in ("BTC", "SPY")},
                epoch=book.get("paperEpoch" if paper else "liveEpoch", book["epoch"]),
                legs=[list(k) + v for k, v in values.items() if v])


def roll_days(snap, book, previous):
    """Retain two UTC closes plus the first and latest samples of the current day."""
    days = {}
    today = snap["at"] // DAY
    for paper, key in ((False, "live"), (True, "paper")):
        old = previous.get("dailyBases", {}).get(key, [])
        point = observation(snap, book, paper)
        epoch = book.get("paperEpoch" if paper else "liveEpoch", book["epoch"])
        old = [p for p in old if p["epoch"] == epoch]
        closes = {p["at"] // DAY: p for p in old if today - 2 <= p["at"] // DAY < today}
        days[key] = list(closes.values())
        samples = [p for p in old if p["at"] // DAY == today]
        if point:
            if samples and samples[0]["scope"] == point["scope"]:
                days[key].append(samples[0])
            days[key].append(point)
        else:
            days[key].extend(samples)
    snap["dailyBases"] = days


def attribution(start, end, period):
    """Price then FX effects on unchanged quantities. Leave trading and fees in the residual."""
    if (not start or not end or start["at"] >= end["at"] or start["scope"] != end["scope"]
            or start["epoch"] != end["epoch"]):
        return None
    net_flow = end["flows"] - start["flows"]
    pnl = end["total"] - start["total"] - net_flow
    old = {tuple(r[:6]): r[6:] for r in start["legs"]}
    moves = defaultdict(float)
    prices = defaultdict(set)
    fx_effect = 0
    for row in end["legs"]:
        key = tuple(row[:6])
        qty, price, fx = row[6:]
        if key not in old or old[key][0] != qty:
            continue
        _, prior_price, prior_fx = old[key]
        instrument = (key[1], key[2], key[4])
        moves[instrument] += qty * (price - prior_price) * fx
        if prior_price > 0:
            prices[instrument].add(round((price / prior_price - 1) * 100, 2))
        if not key[4]:
            fx_effect += qty * prior_price * (fx - prior_fx)
    ranked = sorted(moves.items(), key=lambda pair: -abs(pair[1]))
    # Reserve one slot for the other direction, even on a very one-sided day.
    leaders = ranked[:5]
    if leaders and all(value * leaders[0][1] > 0 for _, value in leaders):
        offset = next((pair for pair in ranked[5:] if pair[1] * leaders[0][1] < 0 and abs(pair[1]) >= .005), None)
        if offset:
            leaders[-1] = offset
    return dict(period=period, start_utc=utc(start["at"]), end_utc=utc(end["at"]),
                accounts=len(end["scope"]), net_deposits=round(net_flow, 2), pnl=round(pnl, 2),
                return_ratio=pnl / start["total"] if start["total"] > 0 and not net_flow else None,
                price_effect=round(sum(moves.values()), 2), fx_effect=round(fx_effect, 2),
                unexplained=round(pnl - sum(moves.values()) - fx_effect, 2),
                main_price_effects=[dict(market=m, symbol=s, contract=c, usd=round(v, 2),
                                         price_change_pct=next(iter(prices[m, s, c]))
                                         if len(prices[m, s, c]) == 1 else None)
                                    for (m, s, c), v in leaders if abs(v) >= .005])


def reference_returns(start, end, markets):
    result = {}
    for symbol, market in (("SPY", "USStock"), ("BTC", "Crypto")):
        before = start.get("references", {}).get(symbol)
        after = end.get("references", {}).get(symbol)
        if market in markets and all(type(n) in (int, float) and n > 0 and math.isfinite(n)
                                     for n in (before, after)):
            result[symbol] = round((after / before - 1) * 100, 3)
    return result


def weight_at(point, market, symbol):
    sizes = defaultdict(float)
    for _, m, s, _, _, _, qty, price, fx in point["legs"]:
        if m != "Cash":
            sizes[m, s] += abs(qty * price * fx)
    gross = sum(sizes.values())
    if gross and (market, symbol) in sizes:
        return round(sizes[market, symbol] * 100 / gross, 2)


def review_comparison(snap, paper, performance, ranked, baseline=None):
    """Compare the same valued accounts and time bounds as the selected P&L."""
    key = next((name for name, value in performance.items() if value), None)
    period = performance.get(key)
    if not period:
        return {}
    points = snap["dailyBases"]["paper" if paper else "live"]
    samples = {utc(p["at"]): p for p in points}
    if baseline:
        samples[utc(baseline["at"])] = baseline
    start, end = samples[period["start_utc"]], samples[period["end_utc"]]
    result = dict(period=key, returns_usd_pct=reference_returns(start, end, {r["market"] for r in ranked}))
    if period["return_ratio"] is not None:
        result["portfolio_return_usd_pct"] = round(period["return_ratio"] * 100, 4)
    if ranked:
        largest = ranked[0]
        market, symbol = largest["market"], largest["symbol"]
        before, after = (weight_at(p, market, symbol) for p in (start, end))
        if before is not None and after == largest["share_of_observed_gross_pct"]:
            result["top_weight_pct"] = dict(symbol=symbol, market=market, start=before, end=after)
    return result


def changes(snap, paper):
    points = snap.get("dailyBases", {}).get("paper" if paper else "live", [])
    by_day = {p["at"] // DAY: p for p in points}
    today = snap["at"] // DAY
    last = by_day.get(today - 1)
    current = by_day.get(today)
    if not current or current["at"] != snap["at"]:
        return {}
    provisional = attribution(last, current, "provisional_utc_day")
    previous_day = attribution(by_day.get(today - 2), last, "completed_utc_day") if provisional else None
    first = next(p for p in points if p["at"] // DAY == today)
    return dict(previous_day=previous_day, today=provisional,
                since_first_sample=None if provisional else attribution(first, current, "intraday_only"))


def report_performance(snap, paper, baseline=None):
    """Prefer successive reports. On first use, choose a comparable sample near 24 hours ago."""
    points = snap.get("dailyBases", {}).get("paper" if paper else "live", [])
    now = snap["at"]
    if not points or points[-1]["at"] != now:
        return {}
    current = points[-1]
    choices = sorted(points[:-1], key=lambda p: abs(now - p["at"] - DAY))
    if baseline:
        choices.insert(0, baseline)
    for start in choices:
        if not 1800 <= now - start["at"] <= DAY * 1.5:
            continue
        name = "since_report" if start is baseline else "since_sample"
        period = attribution(start, current, name)
        if not period:
            continue
        if period["main_price_effects"] or any(period[k] for k in (
                "net_deposits", "pnl", "price_effect", "fx_effect", "unexplained")):
            return {name: period}
        return {}
    return {}


def risks(positions):
    gross = defaultdict(float)
    net = defaultdict(float)
    pnl = defaultdict(float)
    incomplete = set()
    for row in positions:
        if row["market"] == "Cash":
            continue
        key = (row["market"], row["symbol"])
        if row.get("pnl") is None:
            incomplete.add(key)
        else:
            pnl[key] += row["pnl"]
        amount = row.get("value")
        if row.get("contract"):
            amount = row.get("notional")
            if amount is not None and row.get("side") == "short":
                amount = -amount
        if amount is not None:
            gross[key] += abs(amount)
            net[key] += amount
    ranked = sorted(gross, key=lambda key: -gross[key])
    return [dict(market=m, symbol=s, gross_usd=round(gross[m, s], 2), net_usd=round(net[m, s], 2),
                 unrealized_usd=None if (m, s) in incomplete else round(pnl[m, s], 2)) for m, s in ranked]


def review_order(ranked, performance, prior_event=None):
    """Reserve news slots for directional risk, price drivers and P&L outliers."""
    if not ranked:
        return []
    by_key = {(r["market"], r["symbol"]): r for r in ranked}
    priority = {}

    def include(row):
        key = (row["market"], row["symbol"])
        if key in by_key:
            priority[key] = by_key[key]

    include(max(ranked, key=lambda r: abs(r["net_usd"])))
    if prior_event:
        include(prior_event)
    for period in performance.values():
        moves = (period or {}).get("main_price_effects", [])
        if moves:
            include(moves[0])
    for sign in (-1, 1):
        candidates = [r for r in ranked if (r["unrealized_usd"] or 0) * sign > 0]
        if candidates:
            include(max(candidates, key=lambda r: abs(r["unrealized_usd"])))
    for row in ranked:
        include(row)
    return list(priority.values())


def financial_evidence(ordered, at):
    """Only send dated, attributed fields from existing research snapshots."""
    from app.services.fundamental_data import get_fundamental_data_service
    day = datetime.fromtimestamp(at, timezone.utc).date()
    result = []
    for row in ordered[:6]:
        if row["market"] not in ("CNStock", "HKStock", "USStock"):
            continue
        try:
            data = get_fundamental_data_service().latest_for_analysis(
                market=row["market"], symbol=row["symbol"], as_of=day)
            if not data or not data["fresh"]:
                continue
            raw = data["payload"]
            fields = {}
            for key in ("revenue_growth", "earnings_growth", "profit_margin", "operating_cash_flow",
                        "free_cash_flow", "roe", "pe_ratio", "revenue", "net_income"):
                info = raw.get("field_metadata", {}).get(key) or {}
                if not all(info.get(k) for k in ("period_end", "source", "unit")):
                    continue
                if raw.get(key) is None or (info["unit"] == "currency" and not info.get("currency")):
                    continue
                try:
                    if datetime.strptime(str(info["period_end"])[:10], "%Y-%m-%d").date() > day:
                        continue
                    value = float(raw[key])
                except (ValueError, TypeError, OverflowError):
                    continue
                if math.isfinite(value):
                    fields[key] = dict(value=value, **{k: str(info.get(k) or "")[:64] for k in
                                                      ("source", "unit", "currency", "period_type", "period_end")})
            if fields:
                result.append(dict(market=row["market"], symbol=row["symbol"], metrics=fields))
        except Exception:
            continue
    return result


def _news_priority(story):
    """Prefer primary evidence and operating events, preserving recency within each tier."""
    if story.get("event_kind") == "issuer_disclosure":
        return 0
    title = str(story.get("headline") or "")
    if re.search(r"earnings|revenue|margin|guidance|cash flow|buyback|dividend|regulat|"
                 r"recall|merger|acquisition|restructur|antitrust|downgrade|approves?|unit growth|"
                 r"data breach|profit warning|supply deal|investigation|launches|price cuts?|layoffs?|"
                 r"upgrade|mainnet|testnet|protocol|outage|exploit|token (unlock|burn)|net flows?|"
                 r"财报|财务|业绩|营收|利润|盈利|回购|分红|监管|解锁|主网|测试网|漏洞|升级|"
                 r"財報|業績|營收|利潤|回購|監管|測試網|升級|收購|收购|派息|停牌|复牌|復牌|"
                 r"架構調整|架构调整|重組|重组|配股|增发|召回|中標|中标|获批|獲批|"
                 r"股息|签约|簽約|订单|訂單|立案|調查|调查|減持|减持|增持|盈警|预亏|预增", title, re.I):
        return 1
    return 2


def _search_names(selected):
    """Use public catalog names only, in a single lookup. Keep HK ticker queries in local language."""
    from app.utils.db import get_db_connection
    names = {}
    for market, symbol in selected:
        if market == "Crypto":
            base = symbol.split("/")[0]
            names[market, symbol] = {"BTC": "Bitcoin", "ETH": "Ethereum", "DOGE": "Dogecoin"}.get(base, base)
    codes = [s for m, s in selected if m in ("USStock", "CNStock")]
    if not codes:
        return names
    try:
        with get_db_connection() as db:
            cur = db.cursor()
            cur.execute("""SELECT market, symbol, MIN(name) AS name FROM qd_market_assets
                           WHERE is_active=1 AND market IN ('USStock','CNStock') AND symbol=ANY(%s)
                           GROUP BY market, symbol HAVING COUNT(DISTINCT name)=1""", (codes,))
            for row in cur.fetchall():
                name = re.split(r"\s+-\s+", row["name"] or "")[0].strip()
                if row["market"] == "CNStock":
                    name = "".join(unicodedata.normalize("NFKC", name).split())
                name = re.sub(r"[,\s]+(?:inc\.?|corp\.?|corporation|ltd\.?|plc)$", "", name, flags=re.I)
                if name != row["symbol"] and re.fullmatch(r"[\w&' .-]{2,72}", name):
                    names[row["market"], row["symbol"]] = name
    except Exception:
        pass  # A missing public catalog must not suppress ticker-only search.
    return names


def _irrelevant_story(market, title, story):
    if story.get("event_kind") == "issuer_disclosure":
        return bool(re.search(r"翌日披露|月报表|月報表|已取消", title))
    if re.search(r"price (prediction|forecast|target)|prediction:|deadline:|class action|law firm|"
                 r"interactive stock chart|stock price today|quotes & news|historical data|"
                 r"option chain|stock quote|\b(?:put|call) \([A-Z]+\d{6}[PC]\d+|"
                 r"investors with losses|seasonal returns|stock forecast|should you buy|"
                 r"\bconvert(?:er)?\b|copy trad|USDT-M|perpetual futures|chart of the day|"
                 r"personal opinion|we asked|if you invested|价格预测|股價預測|技術分析", title, re.I):
        return True
    if market == "Crypto":
        # Short ticker collisions are common. Require an identifiable on-chain or market event.
        return not re.search(r"token|blockchain|network|mainnet|testnet|protocol|staking|crypto|"
                             r"ETF|on.chain|stablecoin|wallet|validator|exploit|exchange|hack|"
                             r"hard fork|layer [12]|deposits?|withdrawals?|liquidations?|airdrop", title, re.I)
    return False


def _disclosure_excerpt(summary):
    """Keep the sentence around disclosed figures even after a long legal preamble."""
    body = " ".join((summary or "").split())
    match = re.search(r"(?:合同金额|中标金额|交易金额|占比|营业收入|净利润|同比|"
                      r"contract value|revenue|net income|guidance)[^。\n]{0,60}?\d", body, re.I)
    start = max(0, match.start() - 100) if match else 0
    return body[start:start + 450]


def _issuer_background(result, at, headline):
    """Offer dated context from an already fetched filing, without treating it as event confirmation."""
    from app.data_providers.asset_events import published_at
    for row in result.get("disclosures", ()):
        if row.get("event_kind") != "issuer_disclosure" or row.get("evidence_depth") != "document_excerpt":
            continue
        stamp = published_at(row.get("datetime"))
        title = str(row.get("headline") or "").strip()[:200]
        if not stamp or not title or title == headline or not row.get("source"):
            continue
        age = at - datetime.fromisoformat(stamp.replace("Z", "+00:00")).timestamp()
        if not 0 <= age <= 30 * DAY or _news_priority({"headline": title}) > 1:
            continue
        excerpt = _disclosure_excerpt(row.get("summary"))
        if re.search(r"\d[\d,.]*\s*(?:%|亿元|万元|元|億|萬|million|billion)", excerpt, re.I):
            return dict(published=stamp, headline=title, source=row["source"][:80], excerpt=excerpt)
    return None


def _holding_stories(market, symbol, result, at):
    from app.data_providers.asset_events import published_at

    items = []
    seen = set()
    stories = [*result["news"], *result.get("disclosures", [])]
    for story in sorted(stories, key=_news_priority):
        if story.get("asset_relevance") not in ("direct", "material"):
            continue
        stamp = published_at(story.get("datetime"))
        source = str(story.get("source") or "").strip()
        if not stamp or not source:
            continue
        age = at - datetime.fromisoformat(stamp.replace("Z", "+00:00")).timestamp()
        if not 0 <= age <= NEWS_WINDOW:
            continue
        title = str(story.get("headline") or "").removesuffix(" - " + source)
        subject = " ".join(title.split())[:200]
        if not subject or subject.casefold() in seen or _irrelevant_story(market, subject, story):
            continue
        priority = _news_priority(dict(story, headline=subject))
        if priority > 1 and subject.isascii() and len(subject) < 16:
            continue
        seen.add(subject.casefold())
        item = dict(market=market, symbol=symbol, headline=subject, published=stamp,
                    source=source[:80], kind=story.get("event_kind", "news"), priority=priority)
        if item["kind"] == "issuer_disclosure" and story.get("evidence_depth") == "document_excerpt":
            item["excerpt"] = _disclosure_excerpt(story.get("summary"))
        item["evidence"] = "document_excerpt" if item.get("excerpt") else "headline_only"
        items.append(item)
    if items:
        background = _issuer_background(result, at, items[0]["headline"])
        if background and background["headline"].casefold() not in seen:
            items[0]["separate_issuer_background"] = background
    return items


def _holding_news(market, symbol, name, at):
    from app.data_providers.asset_events import collect_asset_events

    result = collect_asset_events(market, symbol, name) if name else collect_asset_events(market, symbol)
    collection = result["collection"]
    providers = collection.get("providers", {})
    if collection["status"] == "fetch_failed":
        timed_out = providers and all("timeout" in str(p.get("error", "")).lower() for p in providers.values())
        return ("timeout" if timed_out else "failed"), []
    partial = any(p.get("status") == "fetch_failed" for p in providers.values())
    return "partial" if partial else "complete", _holding_stories(market, symbol, result, at)


def headlines(ranked, at):
    """Look up each public instrument once. A failed search is not an empty search."""
    coverage = {}
    selected = []
    for row in ranked:
        market, symbol = row["market"], row["symbol"]
        key = market, symbol
        if market == "Cash" or key in coverage:
            continue
        coverage[key] = dict(market=market, symbol=symbol, status="unsupported")
        if (market in {"USStock", "HKStock", "CNStock", "Crypto"}
                and re.fullmatch(r"[A-Z0-9][A-Z0-9./:-]{0,24}", symbol)):
            selected.append(key)
    names = _search_names(selected)
    jobs = {key: _news_workers.submit(_holding_news, *key, names.get(key), at) for key in selected}
    done, pending = wait(jobs.values(), timeout=NEWS_TIMEOUT)
    for job in pending:
        job.cancel()
    items, checked, failed = [], [], []
    for key, job in jobs.items():
        if job not in done or job.cancelled():
            status = "timeout"
        elif job.exception():
            status = "timeout" if isinstance(job.exception(), TimeoutError) else "failed"
        else:
            status, stories = job.result()
            items.extend(stories)
        coverage[key]["status"] = status
        (checked if status in ("complete", "partial") else failed).append(key[1])
    issuers = [dict(market=m, symbol=s, name=names[m, s]) for m, s in selected if (m, s) in names]
    return dict(checked=checked, failed=failed, items=items, instruments=issuers,
                coverage=list(coverage.values()))

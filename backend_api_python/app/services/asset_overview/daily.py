"""Scoped daily attribution and public evidence for portfolio reports."""
import re
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, wait
from datetime import datetime, timezone

DAY = 86400
_news_workers = ThreadPoolExecutor(max_workers=3, thread_name_prefix="portfolio_news")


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
    fx_effect = 0
    for row in end["legs"]:
        key = tuple(row[:6])
        qty, price, fx = row[6:]
        if key not in old or old[key][0] != qty:
            continue
        _, prior_price, prior_fx = old[key]
        moves[(key[1], key[2], key[4])] += qty * (price - prior_price) * fx
        if not key[4]:
            fx_effect += qty * prior_price * (fx - prior_fx)
    ranked = sorted(moves.items(), key=lambda pair: -abs(pair[1]))
    return dict(period=period, start_utc=utc(start["at"]), end_utc=utc(end["at"]),
                accounts=len(end["scope"]), net_deposits=round(net_flow, 2), pnl=round(pnl, 2),
                return_ratio=pnl / start["total"] if start["total"] > 0 and not net_flow else None,
                price_effect=round(sum(moves.values()), 2), fx_effect=round(fx_effect, 2),
                unexplained=round(pnl - sum(moves.values()) - fx_effect, 2),
                main_price_effects=[dict(market=m, symbol=s, contract=c, usd=round(v, 2))
                                    for (m, s, c), v in ranked[:5] if abs(v) >= .005])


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
                 unrealized_usd=None if (m, s) in incomplete else round(pnl[m, s], 2),
                 minus_10pct_price_effect_usd=round(-net[m, s] * .10, 2)) for m, s in ranked]


def review_order(ranked, performance):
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
    for period in ("previous_day", "today"):
        moves = (performance.get(period) or {}).get("main_price_effects", [])
        if moves:
            include(moves[0])
    for sign in (-1, 1):
        candidates = [r for r in ranked if (r["unrealized_usd"] or 0) * sign > 0]
        if candidates:
            include(max(candidates, key=lambda r: abs(r["unrealized_usd"])))
    for row in ranked:
        include(row)
    return list(priority.values())


def adjustment_cases(positions, ordered):
    """Compare proportional changes for simple spot positions, never a single hedge leg."""
    spot = defaultdict(list)
    for row in positions:
        spot[row["market"], row["symbol"]].append(row)
    cases = []
    for risk in ordered:
        legs = spot[risk["market"], risk["symbol"]]
        if not legs or not risk["net_usd"] or any(
            r.get("contract") or r.get("fixed_price") or not r.get("value")
            or (r["value"] > 0) != (risk["net_usd"] > 0) for r in legs
        ):
            continue
        size = abs(risk["net_usd"])
        cases.append(dict(market=risk["market"], symbol=risk["symbol"],
                          adverse_move_pct=-10 if risk["net_usd"] > 0 else 10,
                          current_loss_usd=round(size * .10, 2), trim_pct=25,
                          trim_exposure_usd=round(size * .25, 2), remaining_loss_usd=round(size * .075, 2)))
        if len(cases) == 3:
            break
    return cases


def _news_priority(story):
    """Prefer primary evidence and operating events, preserving recency within each tier."""
    if story.get("event_kind") == "issuer_disclosure":
        return 0
    title = str(story.get("headline") or "")
    if re.search(r"earnings|revenue|margin|guidance|cash flow|buyback|dividend|regulat|"
                 r"upgrade|mainnet|testnet|protocol|outage|exploit|token unlock|net flows?|"
                 r"财报|财务|业绩|营收|利润|盈利|回购|分红|监管|解锁|主网|测试网|漏洞|升级|"
                 r"財報|業績|營收|利潤|回購|監管|測試網|升級", title, re.I):
        return 1
    return 2


def headlines(ranked, at):
    """Look up public symbols only. Never send account data to news providers."""
    from app.data_providers.asset_events import collect_asset_events, published_at
    selected = []
    for row in ranked:
        market, symbol = row["market"], row["symbol"]
        if market not in {"USStock", "HKStock", "CNStock", "Crypto"}:
            continue
        if not re.fullmatch(r"[A-Z0-9][A-Z0-9./:-]{0,24}", symbol):
            continue
        selected.append((market, symbol))
        if len(selected) == 6:
            break
    jobs = {key: _news_workers.submit(collect_asset_events, *key) for key in selected}
    done, pending = wait(jobs.values(), timeout=14)
    for job in pending:
        job.cancel()
    items, failed, seen = [], [], set()
    for (market, symbol), job in jobs.items():
        if job not in done or job.cancelled() or job.exception():
            failed.append(symbol)
            continue
        result = job.result()
        if result["collection"]["status"] == "fetch_failed":
            failed.append(symbol)
        for story in sorted(result["news"], key=_news_priority):
            stamp = published_at(story.get("datetime"))
            title = str(story.get("headline") or "").strip()[:200]
            if not stamp or not title or title.casefold() in seen or not story.get("source"):
                continue
            if not 0 <= at - datetime.fromisoformat(stamp.replace("Z", "+00:00")).timestamp() <= 3 * DAY:
                continue
            if story.get("asset_relevance") not in ("direct", "material"):
                continue
            subject = title.removesuffix(" - " + story["source"]).strip()
            if len(subject) < 16 and subject.isascii():
                continue
            if re.search(r"price prediction|prediction:|deadline:|class action|law firm|"
                         r"interactive stock chart|stock price today|quotes & news|historical data|"
                         r"option chain|stock quote|\b(?:put|call) \([A-Z]+\d{6}[PC]\d+|"
                         r"investors with losses|seasonal returns|stock forecast|should you buy", title, re.I):
                continue
            item = dict(market=market, symbol=symbol, headline=subject, published=stamp,
                        source=story["source"][:80], kind=story.get("event_kind", "news"))
            if item["kind"] == "issuer_disclosure" and story.get("evidence_depth") == "document_excerpt":
                item["excerpt"] = (story.get("summary") or "")[:450]
            items.append(item)
            seen.add(title.casefold())
            break
    return dict(checked=[s for _, s in selected], failed=failed, items=items)

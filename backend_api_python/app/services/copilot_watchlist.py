"""Bounded, read-only screening of the authenticated user's watchlist."""
from __future__ import annotations

from collections import Counter
from math import isfinite
import re

from app.services.ai_market_query import quote_evidence
from app.services.market.quotes import get_price_map
from app.services.market.watchlist import get_user_watchlist_pairs


def wants_watchlist_scan(message: str) -> bool:
    if re.search(r"(?:不要|别|不用|无需|不需要|禁止|不可|不允许|不准|不能|避免)[^，。！？\n]{0,18}"
                 r"(?:[扫掃]描|[筛篩][选選]|自[选選]|读取|查看)|如何|怎么|怎樣|教程|教我|"
                 r"\b(?:how (?:to|do|can)|tutorial|example)\b|"
                 r"\b(?:do not|don't|without|never)\b[^,.!?\n]{0,40}\b(?:scan|screen|read|watch\s*list)\b", message, re.I):
        return False
    return bool(re.search(r"自[选選](?:股|列表)?|\bwatch\s*list\b", message, re.I)
                and re.search(r"雷达|雷達|扫[描瞄]|掃描|[筛篩][选選]|[机機][会會]|异动|異動|涨跌|漲跌|"
                              r"\b(scan|screen|radar|movers|opportunities)\b", message, re.I))


def simple_movers_request(text: str) -> bool:
    """Only accept direct, read-only rankings by provider-reported percentage change."""
    return bool(wants_watchlist_scan(text) and re.fullmatch(
        r"(?:(?:请)?(?:帮我)?(?:扫描|筛选|查看)(?:我的)?(?:加密货币|美股|港股|A股)?自选(?:股|列表)?"
        r"[，, ]*(?:按)?(?:涨跌幅绝对值|涨跌幅度|波动幅度)(?:排序|排名|列出|筛选)?"
        r"(?:波动最大(?:的)?|最大(?:的)?|前)?(?:[一二两三四1-4](?:个|名|只|项)?(?:标的|股票)?)?"
        r"(?:[，,。 ]+(?:(?:说明|注明)(?:检查)?(?:范围|来源|时间)(?:和时间)?|不要交易|\d{1,3}字以内))*"
        r"|(?:scan|screen) my (?:crypto |us stock |hk stock )?watchlist (?:for |by )?"
        r"(?:the )?(?:top [1-4] )?(?:biggest movers|absolute percentage change))", text, re.I,
    ))


def screen_watchlist(user_id: int, message: str) -> dict:
    """Shortlist by observed absolute percentage move, never by predicted return."""
    scopes = {
        "USStock": r"美股|\bu[.]?s[.]? stocks?\b",
        "HKStock": r"港股|\bhk stocks?\b",
        "CNStock": r"A股|\ba.shares\b",
        "AStock": r"A股|\ba.shares\b",
        "Crypto": r"加密|[币幣]圈|\bcrypto\b",
    }
    markets = {key for key, pattern in scopes.items() if re.search(pattern, message, re.I)}
    result = {"scope": "watchlist", "markets": sorted(markets), "method": "absolute_change_percent",
              "size": 0, "sampled": 0, "eligible": 0, "excluded": {}, "shortlist": []}
    try:
        rows = [r for r in get_user_watchlist_pairs(user_id) if not markets or r["market"] in markets]
        sample = rows[:30]
        result.update(size=len(rows), sampled=len(sample))
        if not sample:
            return dict(result, status="empty")
        quotes = get_price_map(sample, timeout_sec=5)
    except Exception:
        return dict(result, status="unavailable")
    by_asset = {(q["market"], q["symbol"]): q for q in quotes if q.get("market") and q.get("symbol")}
    excluded = Counter()
    eligible = []
    for row in sample:
        key = row["market"], row["symbol"]
        quote = by_asset.get(key) or {}
        try:
            change, price = float(quote.get("changePercent")), float(quote.get("price"))
            if not (isfinite(change) and isfinite(price) and price > 0):
                raise ValueError
        except (ValueError, TypeError, OverflowError):
            excluded["missing"] += 1
            continue
        evidence = quote_evidence(quote, key[0])
        if evidence["freshness"] != "recent":
            excluded[evidence["freshness"]] += 1
            continue
        eligible.append({"market": key[0], "symbol": key[1], "change_percent": change,
                         "venue": quote.get("source_exchange_id") or quote.get("exchange_id"),
                         "product": quote.get("source_market_type") or quote.get("market_type"),
                         "source": quote.get("source"), "observed_at_utc": evidence["observed_at_utc"]})
    eligible.sort(key=lambda row: -abs(row["change_percent"]))
    result.update(eligible=len(eligible), excluded=dict(excluded), shortlist=eligible[:4],
                  status="complete" if len(eligible) == len(rows) else "partial" if eligible else "unavailable")
    return result

"""Bounded, read-only screening of the authenticated user's watchlist."""
from __future__ import annotations

from collections import Counter
from math import isfinite

from app.services.ai_market_query import quote_evidence
from app.services.market.quotes import get_price_map
from app.services.market.watchlist import get_user_watchlist_pairs


WATCHLIST_MARKETS = ("USStock", "HKStock", "CNStock", "AStock", "Crypto")


def watchlist_scope(entities: dict) -> list[str] | None:
    if entities.get("watchlist_scan") is not True:
        return None
    scope = entities.get("watchlist_markets", [])
    if not isinstance(scope, list) or any(item not in WATCHLIST_MARKETS for item in scope):
        return None
    markets = set(scope)
    if markets.intersection({"AStock", "CNStock"}):
        markets.update({"AStock", "CNStock"})
    return sorted(markets)


def screen_watchlist(user_id: int, markets: list[str]) -> dict:
    """Rank by absolute percentage move, never by predicted return."""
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

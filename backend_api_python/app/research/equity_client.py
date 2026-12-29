"""The only bridge from interactive analysis to the private snapshot reader."""

import os
import re
import time
from copy import deepcopy
from datetime import datetime, timezone

import requests
from flask import g, has_request_context

from .equity_context import COMPANY_SIGNALS, allowed, canonical, card, professional_bars
from .equity_secrets import credential


def _permitted(market, entry):
    return (bool(os.getenv("EQUITY_RESEARCH_URL"))
            and os.getenv("RESEARCH_ENABLED", "true").lower() == "true"
            and os.getenv("RESEARCH_EGRESS_APPROVED", "true").lower() == "true"
            and allowed("MARKETS", market)
            and allowed("ENTRIES", entry))


def enabled(market, entry):
    return market in ("USStock", "HKStock") and _permitted(market, entry)


def read(market, symbol, entry, snapshot_id=None):
    if not enabled(market, entry):
        return {"status": "disabled"}
    return _read(market, symbol, snapshot_id)


def cached_headlines(market, symbols):
    if not symbols or not enabled(market, "professional"):
        return {}
    token = credential("RESEARCH_TOKEN")
    if not token:
        return {}
    try:
        with requests.Session() as session:
            session.trust_env = False
            response = session.post(os.environ["EQUITY_RESEARCH_URL"].rstrip("/") + "/research/v1/headlines",
                                    json={"market": market, "symbols": symbols},
                                    headers={"Authorization": "Bearer " + token},
                                    timeout=(0.5, 2.5), allow_redirects=False)
            return response.json() if response.status_code == 200 else {}
    except (ValueError, requests.RequestException):
        return {}


def read_crypto_options(symbol):
    if not _permitted("Crypto", "professional"):
        return {}
    from .equity_context import utc
    from .option_metrics import usable

    result = _read("Crypto", symbol, None)
    options = (result.get("data") or {}).get("options") or {}
    if usable(options, "Crypto", utc()):
        return options
    return {}


def cached_snapshot(market, symbol):
    """Observe completed work without enqueuing or extending a collection job."""
    if not enabled(market, "professional"):
        return {"status": "disabled"}
    return _read(market, symbol, None, cached_only=True)


def _read(market, symbol, snapshot_id, *, refresh=False, cached_only=False):
    token = credential("RESEARCH_TOKEN")
    url = os.getenv("EQUITY_RESEARCH_URL")
    if not token or not url:
        return {"status": "unavailable"}
    try:
        code = canonical(market, symbol)
        cache = g.setdefault("_equity_research", {}) if has_request_context() else {}
        key = (market, code, snapshot_id, "cached") if cached_only else (market, code, snapshot_id)
        if key in cache and not refresh:
            return deepcopy(cache[key])
        params = {"market": market, "symbol": code}
        if cached_only:
            params["cached_only"] = "1"
        if snapshot_id:
            if not isinstance(snapshot_id, str) or not re.fullmatch("[a-f0-9]{64}", snapshot_id):
                return {"status": "invalid"}
            params["snapshot_id"] = snapshot_id
        with requests.Session() as session:
            session.trust_env = False
            response = session.post(url.rstrip("/") + "/research/v1/context", json=params,
                                    headers={"Authorization": "Bearer " + token},
                                    timeout=(0.5, 1.8), allow_redirects=False)
            if response.status_code != 200:
                return {"status": "unavailable"}
            result = response.json()
        if result.get("status") in ("ready", "partial", "stale"):
            data = result["data"]
            summary = data["research_evidence"]
            if (data["symbol"] != code or data["market"] != market or summary["status"] != result["status"]
                    or (snapshot_id and summary["id"] != snapshot_id)):
                return {"status": "invalid"}
            cache[(market, code, summary["id"])] = result
        elif result.get("status") not in ("pending", "disabled", "unavailable"):
            return {"status": "invalid"}
        if market != "Crypto" or result["status"] == "ready":
            cache[key] = result
        return deepcopy(result)
    except (requests.RequestException, ValueError, AttributeError, TypeError, KeyError):
        return {"status": "unavailable"}


def refreshed_snapshot_id(market, symbol, entry, fallback_id=None):
    """Join the collection already queued by the unpinned read, with a bounded fallback."""
    if not enabled(market, entry):
        return fallback_id
    for delay in (2, 4, 8, 12, 12, 12):
        time.sleep(delay)
        latest = _read(market, symbol, None, refresh=True)
        if latest.get("status") in ("ready", "partial") and ready_for_analysis(latest):
            return latest["data"]["research_evidence"]["id"]
        if latest.get("status") not in {"stale", "pending"}:
            break
    return fallback_id


def analysis_data(result):
    """Use completed daily closes when a research quote is unavailable or stale."""
    if result.get("status") not in ("ready", "partial", "stale"):
        return None
    data = result.get("data") or {}
    if data.get("options"):
        from .equity_context import utc
        from .option_metrics import usable

        if not usable(data["options"], data.get("market"), utc()):
            data = {k: v for k, v in data.items() if k != "options"}
    bars = professional_bars(data)
    if not (data.get("research_evidence") or {}).get("id"):
        return None
    price = data.get("price") or {}
    if bars and (result["status"] != "ready" or price.get("stale") or not price.get("price")):
        last = bars[-1]
        close = last["close"]
        price = {
            "price": close,
            "timestamp": datetime.fromtimestamp(last["time"], timezone.utc).isoformat(),
            "source": last.get("source") or "kline_fallback", "basis": "daily_close", "stale": True,
        }
        if len(bars) > 1:
            previous = bars[-2]["close"]
            price.update(previousClose=previous, change=round(close - previous, 6),
                         changePercent=round((close / previous - 1) * 100, 4))
    elif result["status"] == "stale" and price:
        price = {**price, "stale": True}
    return {**data, "price": price, "kline": bars}


def ready_for_analysis(result):
    return analysis_data(result) is not None


def projection(result):
    if result.get("data"):
        return card(analysis_data(result) or result["data"])
    return {"status": result["status"]}


def lookup(data, domain, years):
    if domain in COMPANY_SIGNALS:
        rows = data.get(domain)
        if rows:
            first = rows[0] if isinstance(rows, list) else rows
            return {domain: rows, "source": first.get("source"), "source_url": first.get("source_url")}
        return {}
    if domain == "insider_activity" and data.get("market") == "HKStock":
        trades = [row for row in data.get("capital_events", []) if row.get("kind") == "insider_trade"]
        if trades:
            return {"transactions": trades, "source": trades[0]["source"], "source_url": trades[0]["source_url"]}
    if domain == "options":
        return data.get("options") or {}
    if domain == "filings":
        rows = data.get("sec_filings") or data.get("hkex_announcements")
        if rows:
            return {"filings": rows, "source": rows[0]["source"]}
    if domain == "fundamentals":
        annual = data.get("annual_revenue") or {}
        fundamental = data.get("fundamental") or {}
        if data.get("financial_periods"):
            fundamental = {**fundamental, "financial_periods": data["financial_periods"]}
        if annual.get("points"):
            points = annual["points"][-years:]
            return {**annual, **fundamental, "points": points, "requested_years": years, "complete": len(points) >= years}
        if fundamental:
            periods = fundamental.get("financial_periods")
            return {"source": periods[0]["source"] if periods else "eastmoney", **fundamental}
    if domain == "company_profile":
        return data.get("company") or {}
    return {}


def pin(market, symbol, snapshot_id):
    if not has_request_context():
        return
    result = read(market, symbol, "chat", snapshot_id)
    if result["status"] == "ready":
        g._equity_research[(market, canonical(market, symbol), None)] = result

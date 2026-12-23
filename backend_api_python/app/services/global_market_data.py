"""Compute helpers for global market dashboard routes."""

from __future__ import annotations

import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed, wait
from typing import Any, Dict, List

from app.data_providers import cached_or_compute, get_cached, section_quotes, set_cached
from app.services.market_data_service import market_data
from app.data_providers.commodities import fetch_commodities
from app.data_providers.crypto import fetch_crypto_prices
from app.data_providers.forex import fetch_forex_pairs
from app.data_providers.indices import fetch_stock_indices
from app.data_providers.opportunities import (
    analyze_opportunities_crypto,
    analyze_opportunities_forex,
    analyze_opportunities_local_stocks,
    analyze_opportunities_stocks,
)
from app.data_providers.sentiment import (
    fetch_dollar_index,
    fetch_fear_greed_index,
    fetch_gvz,
    fetch_put_call_ratio,
    fetch_vix,
    fetch_vxn,
    fetch_yield_curve,
)
from app.utils.logger import get_logger
from app.utils.market_visibility import is_market_visible

logger = get_logger(__name__)


_overview_pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="global_market")
_overview_jobs = {}
_overview_lock = threading.Lock()
_OVERVIEW_WAIT = 4.0


def _overview_section(name, key, fetch):
    rows = section_quotes(name, fetch)
    if name == "indices":
        rows = [row for row in rows or [] if (row.get("price") or 0) > 0]
    if not rows or not any(row.get("price") for row in rows):
        raise ValueError(f"No market quotes for {key}")
    set_cached(key, rows, 120)
    return {"rows": rows, "timestamp": int(time.time())}


def _read_section(name, cache_id, key, fetch, force):
    data = cached_or_compute(cache_id, lambda: _overview_section(name, key, fetch), ttl=120, force=force)
    if not data:
        set_cached(cache_id + ":retry", True, 60)
    return data


def compute_market_overview(*, force=False) -> Dict[str, Any]:
    """Bound the cold read and let late sections populate their own caches."""
    sections = {
        "indices": ("stock_indices", fetch_stock_indices),
        "forex": ("forex_pairs", fetch_forex_pairs),
        "crypto": ("crypto_prices", fetch_crypto_prices),
        "commodities": ("commodities", fetch_commodities),
    }
    ready, pending = {}, {}
    for name, (key, fetch) in sections.items():
        cache_id = "market_overview:" + name
        cached = None if force else get_cached(cache_id)
        if cached:
            ready[name] = cached
            continue
        if not force and get_cached(cache_id + ":retry"):
            continue
        job_key = market_data.prefix("Overview") + name
        with _overview_lock:
            job = _overview_jobs.get(job_key)
            if job is None or job.done():
                job = _overview_pool.submit(_read_section, name, cache_id, key, fetch, force)
                _overview_jobs[job_key] = job
            pending[job] = name
    done, _ = wait(pending, timeout=min(0.15, _OVERVIEW_WAIT) if ready else _OVERVIEW_WAIT)
    for job in done:
        try:
            data = job.result()
            if data:
                ready[pending[job]] = data
        except Exception:
            logger.warning("Market overview section failed: %s", pending[job], exc_info=True)
    result = {name: ready[name]["rows"] if name in ready else [] for name in sections}
    result["timestamp"] = min((part["timestamp"] for part in ready.values()), default=0)
    return result


def compute_market_sentiment() -> Dict[str, Any]:
    """Fetch macro sentiment indicators in parallel without inventing observations."""
    with ThreadPoolExecutor(max_workers=7) as executor:
        futures = {
            executor.submit(fetch_fear_greed_index): "fear_greed",
            executor.submit(fetch_vix): "vix",
            executor.submit(fetch_dollar_index): "dxy",
            executor.submit(fetch_yield_curve): "yield_curve",
            executor.submit(fetch_vxn): "vxn",
            executor.submit(fetch_gvz): "gvz",
            executor.submit(fetch_put_call_ratio): "vix_term",
        }
        results: Dict[str, Any] = {}
        for future in as_completed(futures):
            key = futures[future]
            try:
                results[key] = future.result()
            except Exception as exc:
                logger.error("Failed to fetch %s: %s", key, exc)
                results[key] = None

    logger.info(
        "Sentiment compute: Fear&Greed=%s, VIX=%s, DXY=%s",
        (results.get("fear_greed") or {}).get("value"),
        (results.get("vix") or {}).get("value"),
        (results.get("dxy") or {}).get("value"),
    )
    return {
        "fear_greed": results.get("fear_greed") or {"status": "unavailable", "level": "unknown"},
        "vix": results.get("vix") or {"status": "unavailable", "level": "unknown"},
        "dxy": results.get("dxy") or {"status": "unavailable", "level": "unknown"},
        "yield_curve": results.get("yield_curve") or {"status": "unavailable", "level": "unknown"},
        "vxn": results.get("vxn") or {"status": "unavailable", "level": "unknown"},
        "gvz": results.get("gvz") or {"status": "unavailable", "level": "unknown"},
        "vix_term": results.get("vix_term") or {"status": "unavailable", "level": "unknown"},
        "timestamp": int(time.time()),
    }


def compute_trading_opportunities() -> List[Dict[str, Any]]:
    """Run enabled market scanners and return sorted opportunity rows."""
    opportunities: List[Dict[str, Any]] = []
    candidate_scanners = [
        ("Crypto", lambda: analyze_opportunities_crypto(opportunities)),
        ("USStock", lambda: analyze_opportunities_stocks(opportunities)),
        ("Forex", lambda: analyze_opportunities_forex(opportunities)),
        ("CNStock", lambda: analyze_opportunities_local_stocks(opportunities, "CNStock")),
        ("HKStock", lambda: analyze_opportunities_local_stocks(opportunities, "HKStock")),
    ]
    scanners = [(label, fn) for label, fn in candidate_scanners if is_market_visible(label)]
    for label, scanner in scanners:
        try:
            scanner()
            count = len([item for item in opportunities if item.get("market") == label])
            logger.info("Trading opportunities: found %d %s opportunities", count, label)
        except Exception as exc:
            logger.error("Failed to analyze %s opportunities: %s", label, exc, exc_info=True)

    opportunities.sort(key=lambda item: abs(item.get("change_24h", 0)), reverse=True)
    by_market: Dict[str, int] = {}
    for item in opportunities:
        market = item.get("market", "?")
        by_market[market] = by_market.get(market, 0) + 1
    logger.info("Trading opportunities: total %d (%s)", len(opportunities), by_market)
    return opportunities

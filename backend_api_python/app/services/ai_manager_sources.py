"""Finite research reads for Celery. No order authority or private account lookups."""
from __future__ import annotations

import os
import time
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor, wait
from datetime import datetime, timezone
from functools import partial
from threading import BoundedSemaphore, Lock

from app.services.ai_manager_evidence import bounded, fields
from app.services.ai_manager_technical import indicators, normalized_bars, number
from app.services.market.entitlements import market_owner, submit_market
from app.services.strategy_v2.instruments import parse_instrument

# Pools start threads lazily in the worker child. Never wait for a stalled supplier on shutdown of a review.
_READERS = ThreadPoolExecutor(max_workers=8, thread_name_prefix="investment-data")
_OPTIONAL = ThreadPoolExecutor(max_workers=6, thread_name_prefix="investment-extra")
_CAPACITY = {_READERS: BoundedSemaphore(160), _OPTIONAL: BoundedSemaphore(160)}
_CACHE = OrderedDict()
_LOCK = Lock()


def utc():
    return datetime.now(timezone.utc).isoformat()


def public_enabled(market=None):
    from app.research.equity_context import allowed

    return (all(os.getenv(flag, "true").lower() == "true"
                for flag in ("RESEARCH_ENABLED", "RESEARCH_EGRESS_APPROVED"))
            and ("RESEARCH_ENTRIES" not in os.environ or allowed("ENTRIES", "professional"))
            and (not market or "RESEARCH_MARKETS" not in os.environ or allowed("MARKETS", market)))


def _read(fn, deadline):
    if time.monotonic() >= deadline:
        return None
    try:
        return fn()
    except Exception:
        return None


def gather(uid, jobs, timeout):
    """Run (pool, callable) jobs, dropping optional results beyond the review budget."""
    deadline = time.monotonic() + timeout
    futures = {}
    with market_owner(uid):
        for key, (pool, fn) in jobs.items():
            capacity = _CAPACITY[pool]
            if not capacity.acquire(blocking=False):
                continue
            try:
                future = submit_market(pool, _read, fn, deadline)
            except Exception:
                capacity.release()
                continue
            future.add_done_callback(lambda _, slot=capacity: slot.release())
            futures[future] = key
    done, pending = wait(futures, timeout=max(0, deadline - time.monotonic()))
    for future in pending:
        future.cancel()
    return {key: f.result() for f, key in futures.items()
            if f in done and not f.cancelled() and not f.exception() and f.result()}


def public(fn, *args, ttl=300):
    """Only public, account-independent data may use this process-local cache."""
    if not public_enabled():
        return None
    key = (fn, args)
    with _LOCK:
        entry = _CACHE.get(key)
        if entry and time.monotonic() < entry[0]:
            return entry[1]
    try:
        value = bounded(fn(*args), items=32, depth=8)
    except Exception:
        value = None
    with _LOCK:
        _CACHE[key] = (time.monotonic() + (ttl if value else min(ttl, 20)), value)
        _CACHE.move_to_end(key)
        if len(_CACHE) > 1024:
            _CACHE.popitem(last=False)
    return value


def bars(asset, frame):
    from app.data_sources.factory import DataSourceFactory

    return normalized_bars(DataSourceFactory.get_kline(
        asset.market, asset.symbol, frame, 260 if frame == "1d" else 96, closed_only=True,
        exchange_id=asset.exchange_id or None, market_type=asset.market_type or None))


def _book(venue, symbol):
    import requests
    from app.services.quick_trade.orderbook import fetch_order_book

    with requests.Session() as session:
        book = fetch_order_book(session, exchange_id=venue, symbol=symbol, market_type="spot",
                                limit=10, timeout=3, remember_for_execution=False)
    if book["best_bid"] >= book["best_ask"] or not -2 <= time.time() - book["timestamp"]/1000 <= 30:
        return {}
    return dict(venue=venue, product="spot", timestamp_ms=book["timestamp"],
                bid_levels=len(book["bids"]), ask_levels=len(book["asks"]),
                bid_notional_usdt=book["bid_total"], ask_notional_usdt=book["ask_total"],
                bid_share_pct=book["bid_share"], spread_bps=book["spread_bps"])


def _flows(base):
    from app.services.market_data_collector import get_market_data_collector

    collector = get_market_data_collector()
    data = {}
    response = collector._coinglass_get("/api/futures/coin/netflow", {"symbol": base}, ttl_sec=180) or {}
    payload = response.get("data")
    if isinstance(payload, dict) and str(payload.get("symbol", base)).upper() == base:
        windows = {k: n for k in ("net_flow_usd_1h", "net_flow_usd_4h", "net_flow_usd_24h")
                   if (n := number(payload.get(k))) is not None}
        if windows:
            data["futures_taker_imbalance"] = dict(windows, source="coinglass", venues="Binance,Bybit,OKX")
    if base in {"BTC", "ETH"}:
        response = collector._cryptoquant_get(f"/v1/{base.lower()}/exchange-flows/netflow",
                                              {"exchange": "all_exchange", "window": "day", "limit": 1})
        row = collector._pick_latest_item(response)
        value = number(row.get("netflow_total"))
        if value is not None and row.get("date"):
            data["onchain_exchange_netflow"] = dict(value=value, unit=base, date=row["date"],
                                                    source="cryptoquant", scope="all_exchange")
    return dict(data, retrieved_at=utc()) if data else {}


def _derivatives(base):
    from app.services.market_data_collector import get_market_data_collector

    collector = get_market_data_collector()
    raw = collector._get_crypto_derivatives_metrics(base)
    if not raw.get("source"):
        return {}
    metrics = {k: dict(value=raw[k], **meta) for k, meta in raw["field_metadata"].items()
               if raw.get(k) is not None}
    if not metrics:
        return {}
    return {"retrieved_at": utc(), **fields(raw, "source stats_time"), "metrics": metrics}


def _crypto_news(symbol):
    from app.data_providers.asset_events import fetch_news_rss

    return bounded([fields(r, "headline datetime source url summary") for r in
                    fetch_news_rss("Crypto", symbol, "", timeout=4)[:4]], chars=180)


def _southbound(symbol):
    from app.data_providers.hk_research import fetch_hk_southbound_holdings

    result = fetch_hk_southbound_holdings(symbol)
    if result.get("date"):
        return fields(result, "source date scope holding_shares holding_market_value_hkd "
                              "holding_change_shares_1d holding_change_pct_1d")


def _profile(market, symbol):
    import yfinance as yf

    ticker = (symbol.split(".")[0].zfill(5).lstrip("0").zfill(4) + ".HK"
              if market == "HKStock" else symbol.replace(".", "-"))
    info = yf.Ticker(ticker).get_info()
    if str(info.get("symbol", "")).upper() != ticker:
        return {}
    metrics = fields(info, "sector industry trailingPE forwardPE priceToBook priceToSalesTrailing12Months "
                           "marketCap currency regularMarketTime")
    return dict(metrics, source="yfinance", retrieved_at=utc()) if metrics else {}


def _jobs(assets):
    from app.services.ai_allocation import snapshot
    from app.research.equity_client import read_crypto_options

    # All names get a chance at the primary daily data before any intraday work.
    for key, asset in assets.items():
        yield (key, "1d"), (_READERS, partial(bars, asset, "1d"))
        if asset.market in {"USStock", "HKStock"}:
            yield (key, "snapshot"), (_READERS, partial(snapshot, key))
    for key, asset in assets.items():
        symbol = asset.symbol
        if not public_enabled(asset.market):
            continue
        if asset.market == "Crypto":
            base = symbol.split("/")[0]
            yield (key, "news"), (_OPTIONAL, partial(public, _crypto_news, symbol))
            yield (key, "derivatives"), (_OPTIONAL, partial(public, _derivatives, base, ttl=120))
            yield (key, "flows"), (_OPTIONAL, partial(public, _flows, base, ttl=180))
            if base in {"BTC", "ETH"}:
                yield (key, "options"), (_READERS, partial(read_crypto_options, base))
            yield (key, "spot_book"), (_OPTIONAL, partial(public, _book, asset.exchange_id, symbol, ttl=5))
        if asset.market in {"USStock", "HKStock"}:
            yield (key, "valuation"), (_OPTIONAL, partial(public, _profile, asset.market, symbol, ttl=3600))
        if asset.market == "HKStock":
            yield (key, "southbound"), (_OPTIONAL, partial(public, _southbound, symbol, ttl=1800))
    for frame in ("1H", "15m", "4H"):
        for key, asset in assets.items():
            yield (key, frame), (_READERS, partial(bars, asset, frame))


def _assemble(key, results):
    from app.services.ai_allocation import _daily_averages

    report, fallback = results.get((key, "snapshot"), ({}, []))
    data = dict(report)
    daily = results.get((key, "1d"))
    data["history_source"] = "market_reader" if daily else "research_snapshot"
    daily = daily or normalized_bars(fallback)
    data["daily_close_volume"] = [[r.get("session") or r["time"], float(r["close"]), number(r.get("volume"))]
                                  for r in daily[-30:]]
    averages = _daily_averages(data["daily_close_volume"])
    for period in (60, 120, 250):
        if len(daily) >= period:
            averages[str(period)] = float(f"{sum(float(r['close']) for r in daily[-period:])/period:.9g}")
    data["daily_sma"] = averages
    technical = {}
    for frame in ("1d", "1H", "15m", "4H"):
        rows = daily if frame == "1d" else results.get((key, frame))
        if rows:
            technical[frame] = indicators(rows)
    data["technical"] = technical
    for field in ("valuation", "southbound", "derivatives", "flows", "news", "options", "spot_book"):
        if (key, field) in results:
            data[field] = results[key, field]
    if not daily:
        data["history_source"] = "unavailable"
    data["retrieved_at"] = utc()
    return data


def collect(keys, uid, paused=None):
    from app.services.ai_allocation import snapshot

    assets = {key: parse_instrument(key) for key in keys}
    jobs = dict(_jobs(assets))
    skipped = {k: jobs.pop(k) for k in (paused or {}) if k in jobs}
    budget = 14 if len(keys) == 1 else 32
    deadline = time.monotonic() + budget
    results = gather(uid, jobs, timeout=budget)
    # An unpinned read requests a refresh. Recheck only selected issuers after the
    # other feeds have run, without extending the original research deadline.
    refresh = {k: (_READERS, partial(snapshot, k[0], cached_only=True)) for k, result in results.items()
               if k[1] == "snapshot" and result[0].get("status") in {"pending", "stale"}}
    remaining = deadline - time.monotonic()
    if refresh and remaining > 0:
        for k, result in gather(uid, refresh, timeout=min(2.5, remaining)).items():
            data = result[0]
            if data.get("status") in {"ready", "partial"} and data.get("snapshot_id"):
                results[k] = result
    for k in skipped:
        if k[1] == "snapshot":
            results[k] = ({"status": paused[k], "snapshot_paused": True}, [])
    research = {}
    for key in assets:
        try:
            item = _assemble(key, results)
            if (key, "snapshot") in jobs and (key, "snapshot") not in results:
                item["status"] = "unavailable"
            item["missing"] = [name for symbol, name in (*jobs, *skipped) if symbol == key and
                               ((name == "snapshot" and not item.get("snapshot_id")) or
                                ((symbol, name) not in results and name not in item["technical"]))]
            research[key] = item
        except (ValueError, TypeError, KeyError, ArithmeticError):
            research[key] = {"status": "unavailable"}
    return research

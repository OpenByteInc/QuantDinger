"""Quote fetching and cache helpers for watchlist pricing."""

import os
from app.services.market.entitlements import submit_market
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FuturesTimeoutError, as_completed

from app.services.kline import KlineService
from app.services.market.equity_quotes import (
    QUOTE_CACHE_TTL_SEC, QUOTE_STALE_TTL_SEC, QUOTE_FETCH_TIMEOUT_SEC,
    batch_equity, display_equity_prices, quote_cache_key,
)
from app.services.market_context import (
    default_crypto_exchange_id,
    normalize_exchange_id,
    normalize_market_type,
)
from app.services.market.symbol_search import find_market_symbol
from app.services.market.assets import (
    AssetResolutionError, active_product_contexts, choose_research_instrument, resolve_research_instrument,
)
from app.utils.cache import CacheManager
from app.utils.logger import get_logger
from app.utils.request_guard import RequestGuardError, cache_key, guarded_cached
from app.services.market_data_service import market_data, timestamp_ms

logger = get_logger(__name__)

kline_service = KlineService()
_market_cache = CacheManager()

CRYPTO_SWAP_FIRST_BASES = frozenset(
    value.strip().upper()
    for value in os.getenv("WATCHLIST_CRYPTO_SWAP_FIRST_BASES", "XAU,XAG").split(",")
    if value.strip()
)


def _executor_workers() -> int:
    try:
        value = int(os.getenv("MARKET_EXECUTOR_WORKERS", "6"))
        return value if value > 0 else 6
    except Exception:
        return 6


executor = ThreadPoolExecutor(max_workers=_executor_workers())


def _quote_source_context(
    market: str,
    exchange_id: str = "",
    market_type: str = "",
) -> tuple[str, str]:
    if str(market or "").strip() != "Crypto":
        return "", ""
    resolved_exchange_id = normalize_exchange_id(exchange_id) or default_crypto_exchange_id()
    resolved_market_type = normalize_market_type(market_type, market="Crypto")
    return resolved_exchange_id, resolved_market_type


def empty_price(
    market: str,
    symbol: str,
    *,
    exchange_id: str = "",
    market_type: str = "",
    error: str = "",
) -> dict:
    out = {
        "market": market,
        "symbol": symbol,
        "exchange_id": exchange_id,
        "market_type": market_type,
        "price": 0,
        "change": 0,
        "changePercent": 0,
    }
    if error:
        out["error"] = error
    return out


def normalize_price_payload(
    market: str,
    symbol: str,
    price_data: dict,
    *,
    exchange_id: str = "",
    market_type: str = "",
    cached: bool = False,
    stale: bool = False,
    source_exchange_id: str = "",
    source_market_type: str = "",
) -> dict:
    out = {
        "market": market,
        "symbol": symbol,
        "exchange_id": exchange_id,
        "market_type": market_type,
        "price": price_data.get("price", 0),
        "change": price_data.get("change", 0),
        "changePercent": price_data.get("changePercent", 0),
    }
    if cached:
        out["cached"] = True
    if stale or price_data.get("stale"):
        out["stale"] = True
    event = timestamp_ms(price_data.get("event_at_ms") or price_data.get("timestamp"))
    if event:
        out["event_at_ms"] = event
    if price_data.get("received_at_ms"):
        out["received_at_ms"] = price_data["received_at_ms"]
    if price_data.get("source"):
        out["source"] = price_data.get("source")
    if source_exchange_id:
        out["source_exchange_id"] = source_exchange_id
    if source_market_type:
        out["source_market_type"] = source_market_type
    return out


def _has_price(value: object) -> bool:
    try:
        return isinstance(value, dict) and 0 < float(value.get("price") or 0) < float("inf")
    except (ValueError, TypeError, OverflowError):
        return False


def _source_candidates(
    market: str,
    symbol: str,
    exchange_id: str,
    market_type: str,
) -> list[tuple[str, str]]:
    primary = _quote_source_context(market, exchange_id, market_type)
    candidates = [primary]
    # Only unqualified research symbols may fall back from spot to a contract.
    if market_type or market_data.prefix(market, *primary) or market_data.prefix(market, primary[0], "swap"):
        return candidates
    if str(market or "").strip() == "Crypto" and primary[1] == "spot":
        base = str(symbol or "").strip().upper().split("/", 1)[0]
        if base in CRYPTO_SWAP_FIRST_BASES:
            try:
                swap_match = find_market_symbol(
                    "Crypto",
                    symbol,
                    exchange_id=primary[0],
                    market_type="swap",
                )
                if swap_match:
                    return [(primary[0], "swap")]
            except Exception as exc:
                logger.debug(
                    "Quote catalog lookup failed for %s@%s: %s",
                    symbol,
                    primary[0],
                    exc,
                )
        candidates.append((primary[0], "swap"))
    return candidates


def _decorate_price_source(
    price_data: dict,
    source_exchange_id: str,
    source_market_type: str,
) -> dict:
    decorated = dict(price_data)
    decorated["_source_exchange_id"] = source_exchange_id
    decorated["_source_market_type"] = source_market_type
    return decorated


def _actual_price_source(
    price_data: dict,
    default_exchange_id: str,
    default_market_type: str,
) -> tuple[str, str]:
    return (
        str(price_data.get("_source_exchange_id") or default_exchange_id),
        str(price_data.get("_source_market_type") or default_market_type),
    )


def _store_price(
    market: str,
    symbol: str,
    price_data: dict,
    *,
    instrument_id: str = "",
    source_exchange_id: str,
    source_market_type: str,
) -> dict:
    decorated = _decorate_price_source(
        price_data,
        source_exchange_id,
        source_market_type,
    )
    _market_cache.set(
        quote_cache_key(
            market,
            symbol,
            exchange_id=source_exchange_id,
            market_type=source_market_type,
            instrument_id=instrument_id,
        ),
        decorated,
        QUOTE_CACHE_TTL_SEC,
    )
    _market_cache.set(
        quote_cache_key(
            market,
            symbol,
            exchange_id=source_exchange_id,
            market_type=source_market_type,
            instrument_id=instrument_id,
            stale=True,
        ),
        decorated,
        QUOTE_STALE_TTL_SEC,
    )
    return decorated


def _fetch_price_data(
    market: str,
    symbol: str,
    source_exchange_id: str,
    source_market_type: str,
    instrument_id: str = "",
) -> dict:
    return guarded_cached(
        cache_key(
            market_data.prefix(market, source_exchange_id, source_market_type) + "single_quote_fetch",
            market,
            source_exchange_id,
            source_market_type,
            instrument_id,
            symbol,
        ),
        lambda: kline_service.get_realtime_price(
            market,
            symbol,
            exchange_id=source_exchange_id or None,
            market_type=source_market_type or None,
            instrument_id=instrument_id or None,
        ),
        ttl_sec=QUOTE_CACHE_TTL_SEC,
        stale_ttl_sec=QUOTE_STALE_TTL_SEC,
        timeout_sec=QUOTE_FETCH_TIMEOUT_SEC,
        namespace="single_quote_fetch",
        max_concurrent=_executor_workers(),
        cache_if=lambda value: _has_price(value) and not value.get("stale"),
        allow_stale=False,
    )


def get_single_price(
    market: str,
    symbol: str,
    exchange_id: str = "",
    market_type: str = "",
    instrument_id: str = "",
    *,
    resolved_crypto_exchange_id: str = "",
) -> dict:
    """Get one quote snapshot with fresh and stale cache fallback."""
    if market == "Futures" and market_data.prefix(market).startswith("fd:"):
        from app.services.market.dated_futures import expired_contract
        if expired_contract(symbol):
            return dict(empty_price(market, symbol, error="expired"), source="expired", stale=True)
    if batch_equity(dict(market=market, symbol=symbol, exchange_id=exchange_id,
                         market_type=market_type, instrument_id=instrument_id)):
        from .equity_quotes import cached_display_prices
        display = cached_display_prices(market, [symbol]).get(symbol)
        if display:
            return normalize_price_payload(market, symbol, display, cached=True)
    source_exchange_hint = exchange_id
    if str(market or "").strip() == "Crypto" and not source_exchange_hint:
        source_exchange_hint = resolved_crypto_exchange_id
    candidates = _source_candidates(market, symbol, source_exchange_hint, market_type)

    for source_exchange_id, source_market_type in candidates:
        live = market_data.stream_price(market, source_exchange_id, source_market_type, symbol, instrument_id)
        if live:
            return normalize_price_payload(
                market, symbol, live, exchange_id=exchange_id, market_type=market_type,
                source_exchange_id=source_exchange_id, source_market_type=source_market_type,
            )
        fresh_key = quote_cache_key(
            market,
            symbol,
            exchange_id=source_exchange_id,
            market_type=source_market_type,
            instrument_id=instrument_id,
        )
        cached = _market_cache.get(fresh_key)
        if _has_price(cached):
            actual_exchange_id, actual_market_type = _actual_price_source(
                cached,
                source_exchange_id,
                source_market_type,
            )
            return normalize_price_payload(
                market,
                symbol,
                cached,
                exchange_id=exchange_id,
                market_type=market_type,
                cached=True,
                source_exchange_id=actual_exchange_id,
                source_market_type=actual_market_type,
            )

        try:
            price_data = _fetch_price_data(
                market,
                symbol,
                source_exchange_id,
                source_market_type,
                instrument_id,
            )
        except RequestGuardError as exc:
            logger.info(
                "Price fetch guarded for %s:%s@%s:%s - %s",
                market,
                symbol,
                source_exchange_id,
                source_market_type,
                exc,
            )
            continue
        except Exception as exc:
            logger.error(
                "Failed to fetch price %s:%s@%s:%s - %s",
                market,
                symbol,
                source_exchange_id,
                source_market_type,
                exc,
            )
            continue

        if not _has_price(price_data):
            continue
        if price_data.get("stale"):
            return normalize_price_payload(
                market, symbol, price_data, exchange_id=exchange_id, market_type=market_type,
                source_exchange_id=source_exchange_id, source_market_type=source_market_type, stale=True,
            )

        decorated = _store_price(
            market,
            symbol,
            price_data,
            instrument_id=instrument_id,
            source_exchange_id=source_exchange_id,
            source_market_type=source_market_type,
        )
        return normalize_price_payload(
            market,
            symbol,
            decorated,
            exchange_id=exchange_id,
            market_type=market_type,
            source_exchange_id=source_exchange_id,
            source_market_type=source_market_type,
        )

    for source_exchange_id, source_market_type in candidates:
        stale = _market_cache.get(
            quote_cache_key(
                market,
                symbol,
                exchange_id=source_exchange_id,
                market_type=source_market_type,
                instrument_id=instrument_id,
                stale=True,
            )
        )
        if _has_price(stale):
            actual_exchange_id, actual_market_type = _actual_price_source(
                stale,
                source_exchange_id,
                source_market_type,
            )
            return normalize_price_payload(
                market,
                symbol,
                stale,
                exchange_id=exchange_id,
                market_type=market_type,
                cached=True,
                stale=True,
                source_exchange_id=actual_exchange_id,
                source_market_type=actual_market_type,
            )

    return empty_price(
        market,
        symbol,
        exchange_id=exchange_id,
        market_type=market_type,
        error="unavailable",
    )


def batch_crypto(row):
    return (row.get("market") == "Crypto" and row.get("asset_id") and row.get("symbol")
            and not any(row.get(k) for k in ("exchange_id", "instrument_id", "market_type")))


def load_crypto_batch(rows):
    """Resolve logical watchlist rows together before grouping by venue and product."""
    from app.services.market.crypto_quotes import display_crypto_prices

    contexts = active_product_contexts(row["asset_id"] for row in rows.values())
    groups, output = {}, {}
    for key, row in rows.items():
        asset_id = int(row["asset_id"])
        symbol = row["symbol"]
        try:
            product = choose_research_instrument(contexts.get(asset_id), row.get("preferred_exchange_id"))
        except AssetResolutionError as exc:
            output[key] = {}, dict(empty_price("Crypto", symbol, error=str(exc)), asset_id=asset_id)
            continue
        venue, kind = product.get("exchange_id"), product.get("market_type")
        if (not venue or kind not in ("spot", "swap") or product.get("product_type") not in (None, "", "crypto")
                or product.get("api_family") not in (None, "", "spot", "swap")):
            quote = get_single_price("Crypto", symbol, venue, kind, product.get("instrument_id", ""))
            quote.update(asset_id=asset_id, exchange_id="", market_type="")
            output[key] = product, quote
            continue
        groups.setdefault((venue, kind), {})[key] = product
    for (venue, kind), products in groups.items():
        prices = display_crypto_prices([rows[k]["symbol"] for k in products], venue, kind)
        missing = [key for key in products if rows[key]["symbol"] not in prices]
        fallback = dict(zip(missing, _fallback_rows([
            dict(rows[k], exchange_id=venue, market_type=kind) for k in missing
        ], "unavailable")))
        for key, product in products.items():
            row = rows[key]
            symbol = row["symbol"]
            quote = fallback[key] if key in fallback else normalize_price_payload("Crypto", symbol, prices[symbol])
            quote.update(asset_id=int(row["asset_id"]), exchange_id="", market_type="",
                         source_exchange_id=venue, source_market_type=kind)
            output[key] = product, quote
    return output


def load_equity_batch(market, rows):
    """Return one product and display quote per logical watchlist row."""
    resolved, output = {}, {}
    contexts = active_product_contexts(row.get("asset_id") for row in rows.values())
    for key, row in rows.items():
        try:
            asset_id = int(row.get("asset_id") or 0)
            product = choose_research_instrument(
                contexts.get(asset_id), row.get("preferred_exchange_id", ""),
            ) if asset_id else {}
            resolved[key] = product
        except AssetResolutionError as exc:
            output[key] = {}, dict(empty_price(market, row["symbol"], error=str(exc)), asset_id=asset_id)
    prices = display_equity_prices(market, (rows[k]["symbol"] for k in resolved))
    missing = [k for k in resolved if rows[k]["symbol"] not in prices]
    fallback = dict(zip(missing, _fallback_rows([rows[k] for k in missing], "unavailable")))
    for key, product in resolved.items():
        row = rows[key]
        symbol = row["symbol"]
        if symbol in prices:
            quote = normalize_price_payload(market, symbol, prices[symbol])
        else:
            quote = fallback[key]
        if row.get("asset_id"):
            quote.update(asset_id=int(row["asset_id"]), source_exchange_id=product.get("exchange_id") or "",
                         source_market_type=product.get("market_type") or "")
        output[key] = product, quote
    return output


def _fallback_rows(items, error):
    """Recover stale ticks for a failed batch without one Redis call per symbol."""
    if not items:
        return []
    keys = []
    for item in items:
        venue, product = _quote_source_context(
            item["market"], item.get("exchange_id", ""), item.get("market_type", ""),
        )
        key = quote_cache_key(
            item["market"], item["symbol"], exchange_id=venue, market_type=product,
            instrument_id=item.get("instrument_id", ""), stale=True,
        )
        keys.append((key, venue, product))
    cached = _market_cache.get_many(dict.fromkeys(k for k, _, _ in keys))
    output = []
    for item, (key, venue, product) in zip(items, keys):
        market, symbol = item["market"], item["symbol"]
        exchange_id, market_type = item.get("exchange_id", ""), item.get("market_type", "")
        stale = cached.get(key)
        if _has_price(stale):
            price = normalize_price_payload(
                market, symbol, stale, exchange_id=exchange_id, market_type=market_type,
                cached=True, stale=True, source_exchange_id=venue, source_market_type=product,
            )
        else:
            price = empty_price(market, symbol, exchange_id=exchange_id, market_type=market_type, error=error)
        if item.get("asset_id"):
            price["asset_id"] = int(item["asset_id"])
        output.append(price)
    return output


def _stream_snapshots(watchlist):
    """Use only current, unqualified logical-asset snapshots from this feed."""
    if not _market_cache.is_redis:
        return {}
    from app.services.market.quote_stream import QuoteSnapshotStore

    rows = [row for row in watchlist if row.get("asset_id")
            and not market_data.prefix(row.get("market")).startswith("fd:")
            and not any(row.get(k) for k in ("exchange_id", "market_type", "instrument_id"))]
    try:
        snapshots = QuoteSnapshotStore(_market_cache.redis_client).read(rows)
        return {(q["asset_id"], q["market"], q["symbol"]): q for q in snapshots if not q.get("stale")}
    except Exception as exc:
        logger.debug("Watchlist stream cache unavailable (%s)", type(exc).__name__)
        return {}


def get_price_map(watchlist: list, timeout_sec: int = 30) -> list:
    """Fetch only the rows missing from the watchlist collector."""
    results = []
    streamed = _stream_snapshots(watchlist)
    futures = {}
    resolved_crypto_exchange_id = ""
    if any(str(item.get("market") or "").strip() == "Crypto" for item in watchlist):
        resolved_crypto_exchange_id = default_crypto_exchange_id()
    grouped = {}
    singles = []
    for item in watchlist:
        snapshot = streamed.get((item.get("asset_id"), item.get("market"), item.get("symbol")))
        if snapshot and not any(item.get(k) for k in ("exchange_id", "market_type", "instrument_id")):
            results.append(snapshot)
        elif batch_crypto(item):
            grouped.setdefault("Crypto", []).append(dict(item, preferred_exchange_id=resolved_crypto_exchange_id))
        elif batch_equity(item):
            grouped.setdefault(item["market"], []).append(item)
        elif item.get("market") and item.get("symbol"):
            singles.append(item)
    for market, rows in grouped.items():
        batch = dict(enumerate(rows))
        future = (submit_market(executor, load_crypto_batch, batch) if market == "Crypto"
                  else submit_market(executor, load_equity_batch, market, batch))
        futures[future] = rows, True
    for item in singles:
        market, symbol = item["market"], item["symbol"]
        asset_id = int(item.get("asset_id") or 0)
        if asset_id > 0:
            future = submit_market(executor, _get_logical_asset_price, asset_id, market, symbol, resolved_crypto_exchange_id)
        else:
            future = submit_market(executor, get_single_price, market, symbol, item.get("exchange_id", ""), item.get("market_type", ""),
                item.get("instrument_id", ""), resolved_crypto_exchange_id=resolved_crypto_exchange_id,
            )
        futures[future] = [item], False

    failed = []
    try:
        for future in as_completed(futures, timeout=timeout_sec):
            rows, grouped_result = futures.pop(future)
            try:
                data = future.result()
                if grouped_result:
                    results.extend(quote for _, quote in data.values())
                else:
                    results.append(data)
            except Exception as exc:
                logger.warning("Watchlist fetch failed for %s rows (%s)", len(rows), type(exc).__name__)
                failed.extend(rows)
    except FuturesTimeoutError:
        late = []
        for future, (rows, _) in futures.items():
            future.cancel()
            late.extend(rows)
        results.extend(_fallback_rows(late, "timeout"))
    results.extend(_fallback_rows(failed, "failed"))
    return results


def _get_logical_asset_price(
    asset_id: int,
    market: str,
    symbol: str,
    preferred_exchange_id: str,
) -> dict:
    try:
        product = resolve_research_instrument(
            asset_id,
            preferred_exchange_id=preferred_exchange_id,
            preferred_market_type="spot",
        )
    except AssetResolutionError as exc:
        out = empty_price(market, symbol, error=str(exc))
        out["asset_id"] = asset_id
        return out
    result = get_single_price(
        market,
        symbol,
        product.get("exchange_id") or "",
        product.get("market_type") or "",
        product.get("instrument_id") or "",
    )
    result["asset_id"] = asset_id
    result["source_exchange_id"] = product.get("exchange_id") or result.get("source_exchange_id") or ""
    result["source_market_type"] = product.get("market_type") or result.get("source_market_type") or ""
    result["exchange_id"] = ""
    result["market_type"] = ""
    return result

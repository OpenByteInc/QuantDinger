"""Trading-support-owned quote collection with bounded, independent source work."""

from concurrent.futures import ThreadPoolExecutor
import json
import threading
import time

from app.services.market.assets import resolve_research_instrument
from app.services.market_data_service import market_data
from app.services.market.quotes import batch_crypto, batch_equity, get_single_price, load_crypto_batch, load_equity_batch
from app.services.market.quote_stream import QuoteSnapshotStore
from app.services.market.watchlist_ticker import WatchlistTickerFeed
from app.utils.logger import get_logger

logger = get_logger(__name__)


def load_quote(row):
    product = resolve_research_instrument(int(row["asset_id"]),
        preferred_exchange_id=row["preferred_exchange_id"], preferred_market_type="spot")
    quote = get_single_price(row["market"], row["symbol"], product.get("exchange_id", ""),
                            product.get("market_type", ""), product.get("instrument_id", ""))
    quote.update(asset_id=row["asset_id"], exchange_id="", market_type="")
    quote.setdefault("received_at_ms", int(time.time() * 1000))
    return product, quote


class WatchlistQuoteCollector:
    def __init__(self, *, store=None, lease_guard=None):
        self.store = store or QuoteSnapshotStore()
        self.lease_guard = lease_guard
        self._stop = threading.Event()
        self._thread = None
        self._pools = {}
        self._pending = {}
        self._products = {}
        self._quotes = {}
        self._next_fetch = {}
        self._written = {}
        self._feeds = {}

    def start(self):
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._pools = {"Crypto": ThreadPoolExecutor(4, thread_name_prefix="QuoteCrypto"),
                       "other": ThreadPoolExecutor(4, thread_name_prefix="QuoteOther")}
        self._thread = threading.Thread(target=self._run, name="WatchlistQuotes", daemon=True)
        self._thread.start()

    def stop(self):
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=5)

    def _run(self):
        from .forthright_stream import SubscriptionPool
        from .public_stream import PublicBarCollector
        private = SubscriptionPool()
        bars = PublicBarCollector(self.store.client)
        try:
            while not self._stop.is_set():
                try:
                    if self.lease_guard and not self.lease_guard():
                        break
                    try:
                        private.tick()
                    except Exception as exc:
                        private.stop()
                        logger.warning("Forthright demand unavailable (%s)", type(exc).__name__)
                    self.tick()
                    bars.tick()
                except Exception:
                    logger.warning("Shared watchlist quotes unavailable; HTTP fallback remains active", exc_info=True)
                    self._stop.wait(3)
                self._stop.wait(0.5)
        finally:
            bars.close()
            private.stop()
            for _, feed in self._feeds.values():
                feed.stop(timeout=0.5)
            self._feeds.clear()
            for pool in self._pools.values():
                pool.shutdown(wait=False, cancel_futures=True)

    def _record(self, key, quote):
        previous = self._quotes.get(key) or {}
        event = int(quote.get("event_at_ms") or 0)
        prior_event = int(previous.get("event_at_ms") or 0)
        now = time.time() * 1000
        if event > now + 5000 or (event and prior_event and event < prior_event):
            return
        if previous.get("source") == "public_websocket" and quote.get("source") != "public_websocket":
            received = int(previous.get("received_at_ms") or 0)
            fresh = not previous.get("stale") and now - min(received, prior_event or received) < 15000
            if fresh and (not event or event == prior_event):
                return
        self._quotes[key] = quote

    def tick(self):
        active = self.store.active()
        now = time.monotonic()
        for key, (pool_key, future) in list(self._pending.items()):
            if not future.done():
                continue
            del self._pending[key]
            try:
                result = future.result()
                product, quote = result[key] if isinstance(result, dict) else result
                if key in active:
                    self._products[key] = product
                    if float(quote.get("price") or 0) > 0:
                        json.dumps(quote, allow_nan=False)
                        self._record(key, quote)
            except Exception:
                logger.debug("Watchlist quote fetch failed", exc_info=True)
            self._next_fetch[key] = now + 10
        for mapping in (self._products, self._quotes, self._next_fetch, self._written):
            for key in set(mapping) - set(active):
                mapping.pop(key, None)
        # Oldest completed work goes first even if a full pass exceeds the refresh interval.
        active = dict(sorted(active.items(), key=lambda pair: self._next_fetch.get(pair[0], 0)))
        self._reconcile_feeds(active)
        streaming = {}
        for _, feed in self._feeds.values():
            streaming.update(feed.quotes())
        pending_counts = {name: len({f for p, f in self._pending.values() if p == name}) for name in self._pools}
        if "other" in pending_counts:
            pending_counts["other"] = self._schedule_equities(active, now, pending_counts["other"])
        crypto_batch = {}
        updates = {}
        for key, row in active.items():
            streamed = streaming.get(key)
            if (streamed and not streamed.get("stale")
                    and time.time() * 1000 - min(streamed["received_at_ms"], streamed.get("event_at_ms") or 0) < 15000):
                product = self._products[key]
                quote = {"asset_id": row["asset_id"], "market": row["market"], "symbol": row["symbol"],
                         "exchange_id": "", "market_type": "", "source_exchange_id": product.get("exchange_id"),
                         "source_market_type": product.get("market_type"), **streamed}
                self._record(key, quote)
            else:
                pool_key = "Crypto" if row["market"] == "Crypto" else "other"
                if (key not in self._pending and now >= self._next_fetch.get(key, 0)
                        and pending_counts[pool_key] < 4 and not batch_equity(row)):
                    if batch_crypto(row):
                        if len(crypto_batch) < 100:
                            crypto_batch[key] = dict(row)
                    else:
                        self._pending[key] = (pool_key, self._pools[pool_key].submit(load_quote, dict(row)))
                        pending_counts[pool_key] += 1
            quote = self._quotes.get(key)
            if quote and self._written.get(key) != quote:
                if streamed and quote.get("source") == "public_websocket":
                    product = self._products[key]
                    market_data.publish_stream(
                        row["market"], product.get("exchange_id"), product.get("market_type"),
                        product.get("symbol") or row["symbol"], product.get("instrument_id"), quote,
                    )
                updates[key] = dict(quote)

        if updates:
            if hasattr(self.store, "write_many"):
                self.store.write_many(updates)
            else:
                for key, quote in updates.items():
                    self.store.write(key, quote)
            self._written.update(updates)

        if crypto_batch:
            future = self._pools["Crypto"].submit(load_crypto_batch, crypto_batch)
            for key in crypto_batch:
                self._pending[key] = ("Crypto", future)

    def _schedule_equities(self, active, now, count):
        # Give each market a turn before filling idle slots with further chunks.
        batches = {}
        available = 4
        for key, row in active.items():
            if row["market"] == "Crypto" or key in self._pending or now < self._next_fetch.get(key, 0):
                continue
            if not batch_equity(row):
                available = 3
                continue
            batch = batches.setdefault(row["market"], [])
            if len(batch) < 400:
                batch.append((key, row))
        for offset in range(0, 400, 100):
            for market, entries in batches.items():
                if count >= available:
                    return count
                if offset >= len(entries):
                    continue
                batch = {key: dict(row) for key, row in entries[offset:offset + 100]}
                future = self._pools["other"].submit(load_equity_batch, market, batch)
                for key in batch:
                    self._pending[key] = ("other", future)
                count += 1
        return count

    def _reconcile_feeds(self, active):
        groups = {}
        for key, product in sorted(self._products.items()):
            if key not in active or active[key]["market"] != "Crypto":
                continue
            exchange, market = product.get("exchange_id"), product.get("market_type")
            if market_data.prefix("Crypto", exchange, market):
                continue
            if exchange not in {"binance", "okx"} or market not in {"spot", "swap"}:
                continue
            api_family = product.get("api_family") or market
            if api_family not in {"spot", "swap"}:
                continue
            groups.setdefault((exchange, market), []).append({
                "key": key, "symbol": product.get("symbol") or active[key]["symbol"],
                "instrument_id": product.get("instrument_id", ""), "api_family": api_family,
            })
        desired = {}
        for group, instruments in groups.items():
            for index in range(0, len(instruments), 100):
                desired[(*group, index // 100)] = instruments[index:index + 100]
        for group in set(self._feeds) - set(desired):
            self._feeds.pop(group)[1].stop(timeout=0.5)
        for group, instruments in desired.items():
            previous = self._feeds.get(group)
            if previous and previous[0] == instruments:
                continue
            if previous:
                previous[1].stop(timeout=0.5)
            feed = WatchlistTickerFeed(exchange_id=group[0], market_type=group[1], instruments=instruments)
            self._feeds[group] = (instruments, feed)
            feed.start()

"""Public last-trade tickers, distinct from strategy mark-price feeds."""

import math
import time

from app.services.market_price_stream import PublicMarketPriceFeed, _normalized_symbol


class WatchlistTickerFeed(PublicMarketPriceFeed):
    def __init__(self, **kwargs):
        super().__init__(rest_fallback=lambda: {}, **kwargs)
        self._quotes = {}

    def _url(self):
        if self.exchange_id == "binance":
            host = "wss://fstream.binance.com/market" if self.market_type == "swap" else "wss://data-stream.binance.vision"
            streams = "/".join(f"{_normalized_symbol(symbol).lower()}@ticker" for symbol in self._symbols())
            return f"{host}/stream?streams={streams}"
        return super()._url()

    def _parse(self, payload):
        if self.exchange_id == "binance":
            data = payload.get("data", payload)
            if not isinstance(data, dict):
                return []
            rows = [(data.get("s"), data.get("c"), data.get("o"), data.get("E"))]
        else:
            rows = [(r.get("instId"), r.get("last"), r.get("open24h"), r.get("ts"))
                    for r in payload.get("data", []) if isinstance(r, dict)]
        prices = []
        for symbol, price, opening, timestamp in rows:
            key = self._aliases.get(_normalized_symbol(symbol))
            try:
                price, opening = float(price or 0), float(opening or 0)
                event_ms = int(timestamp or 0)
            except (ValueError, TypeError, OverflowError):
                continue
            if not key or not math.isfinite(price) or price <= 0 or not math.isfinite(opening) or opening <= 0:
                continue
            change_percent = (price / opening - 1) * 100
            if not math.isfinite(change_percent):
                continue
            received_ms = int(time.time() * 1000)
            if event_ms > received_ms + 5000:
                continue
            quote = {"price": price, "change": price - opening,
                     "changePercent": change_percent,
                     "event_at_ms": event_ms, "received_at_ms": received_ms,
                     "source": "public_websocket", "stale": not event_ms or not -5000 <= received_ms - event_ms <= 15000}
            with self._lock:
                previous = self._quotes.get(key)
                if previous and event_ms and event_ms < previous["event_at_ms"]:
                    continue
                self._quotes[key] = quote
            prices.append((symbol, price))
        return prices

    def quotes(self):
        with self._lock:
            return dict(self._quotes)

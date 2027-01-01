"""Resolve cash-equity strategy quotes without inheriting a different broker's feed."""
from datetime import datetime, timezone
from functools import lru_cache, partial
from itertools import count
from threading import Lock

from app.data_sources.base import usable_ticker_price
from app.observability.market import failure_reason, report
from app.services.market import entitlements
from app.services.market_data_service import FeedRoute, market_data, scope_key
from app.services.market_schedule import equity_order_session_error
from app.services.strategy_runtime.price_freshness import batch_quote_delay, filter_execution_prices
from app.utils.request_priority import reading_positions


def _now():
    return datetime.now(timezone.utc)


def _matches(market, symbol, quote):
    if not isinstance(quote, dict):
        return False
    if quote.get("market") and quote["market"] != market:
        return False
    actual = str(quote.get("symbol") or symbol).strip().upper()
    expected = symbol.strip().upper()
    if market in {"HKStock", "CNStock"}:
        from app.data_sources.tencent import normalize_cn_code, normalize_hk_code
        normalize = normalize_hk_code if market == "HKStock" else normalize_cn_code
        return normalize(actual) == normalize(expected)
    if market == "USStock":
        return actual.removesuffix(".US") == expected.removesuffix(".US")
    return actual == expected


def _usable(market, symbol, quote, now):
    if not _matches(market, symbol, quote):
        return False
    price = usable_ticker_price(quote)
    if price is None or quote.get("session") in ("pre", "post"):
        return False
    key = f"{market}:{symbol}"
    # Near-future native ticks still have to mature in the runtime buffer before use.
    if batch_quote_delay({key: quote}, now.timestamp()):
        return True
    return bool(filter_execution_prices({key: price}, {key: quote}, now=now, execution_mode="live"))


@lru_cache(maxsize=128)
def _single_reads(scope, market, positions, names):
    return Lock(), count(0, 4), {}


def _fallback(source, symbols, market, scope):
    batch = getattr(source, "get_tickers", None)
    if callable(batch):
        try:
            return batch(symbols)
        except NotImplementedError:
            pass
    # Rotate single-only providers without renewing observation times on unpolled symbols.
    names = tuple(sorted(symbols))
    lock, cursor, previous = _single_reads(scope, market, reading_positions(), names)
    with lock:
        start = next(cursor) % len(names)
    selected = (names[start:] + names[:start])[:4]
    result = {}
    for symbol in selected:
        try:
            tick = source.get_ticker(symbol)
            if isinstance(tick, dict):
                result[symbol] = dict(tick)
        except Exception as exc:
            reason = failure_reason(exc)
            report(market, "ticker", reason)
            if reason in {"cooldown", "access_denied", "rate_limited", "timeout", "unsupported"}:
                break
    if len(names) <= 4:
        return result
    with lock:
        for symbol in selected:
            previous.pop(symbol, None)
        previous.update(result)
        return previous.copy()


class ExecutionQuotes:
    def __init__(self, market, broker, primary, fallback, scope):
        self.market = market
        self.broker = broker
        self.primary = primary
        self.fallback = fallback
        self.scope = scope

    def get_tickers(self, symbols):
        now = _now()
        if equity_order_session_error(self.market, now=now):
            return {}
        try:
            quotes = self.primary(symbols) if self.primary else {}
        except Exception as exc:
            report(self.broker, "batch", failure_reason(exc))
            quotes = {}
        now = _now()
        missing = [s for s in symbols if not _usable(self.market, s, quotes.get(s), now)]
        if not missing:
            return quotes
        try:
            replacements = _fallback(self.fallback(), missing, self.market, self.scope)
            if not isinstance(replacements, dict):
                replacements = {}
        except Exception as exc:
            report(self.market, "batch", failure_reason(exc))
            replacements = {}
        now = _now()
        for symbol in missing:
            original = quotes.get(symbol)
            other = replacements.get(symbol) or replacements.get(symbol.upper())
            if _usable(self.market, symbol, other, now):
                quotes[symbol] = dict(other, fallback_from=self.broker,
                                      fallback_reason="stale" if original else "unavailable")
            else:
                # Keep observation times for the stale-price diagnostics only.
                failed = original or other
                if _matches(self.market, symbol, failed):
                    quotes[symbol] = dict(failed, stale=True)
                else:
                    quotes.pop(symbol, None)
        return quotes


def execution_source(market, venue, product, account, native):
    route = FeedRoute.of(market, venue, product)
    base = partial(market_data.base_source, route, native)
    broker = str(account.get("exchange_id") or account.get("exchangeId") or "").strip().lower()
    credential = account.get("credential_id") or account.get("credentials_id")
    primary = None
    identity = ""
    if broker == "forthright":
        from .forthright_feed import ForthrightFeed

        linked = entitlements.binding(market, credential_id=int(credential)) if credential else None
        if linked:
            identity = linked.prefix
            feed = ForthrightFeed(linked, market, base)
            primary = partial(feed.snapshots, refresh_if=lambda s, q: not _usable(market, s, q, _now()))
    elif broker == "alpaca" and market == "USStock":
        from app.services.alpaca_trading.market_quotes import latest_trades

        key = str(account.get("api_key") or account.get("apiKey") or "").strip()
        secret = str(account.get("secret_key") or account.get("secret") or account.get("secretKey") or "").strip()
        if key and secret:
            identity = scope_key(key, secret)
            primary = partial(latest_trades, api_key=key, secret=secret, scope=identity)
    else:
        return base(), "execution:base"
    scope = scope_key("execution", entitlements.owner_id(), broker, credential, identity,
                      market_data.namespace, route.venue, route.product)
    return ExecutionQuotes(market, broker, primary, base, scope), scope

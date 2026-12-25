"""Venue-bound prices for quote-sized Quick Trade entries only."""

import math
import time
from copy import copy
from urllib.parse import urlsplit

from app.services.market_data_service import market_data, scope_key, timestamp_ms
from app.services.quick_trade.errors import parse_trade_error_hint
from app.services.quick_trade.orderbook import _extract_rows, _request_spec, normalize_symbol
from app.utils.logger import get_logger

logger = get_logger(__name__)

MAX_AGE_MS = 5000
MAX_SPREAD = 0.01


class QuoteRejected(ValueError):
    """An explicit venue rejection or unsafe book must not fall through to another price."""

    def __init__(self, hint="quickTrade.errorHints.sizingUnavailable"):
        super().__init__(hint)
        self.hint = hint


def _positive(value):
    try:
        number = float(value)
        return number if number > 0 and math.isfinite(number) else 0.0
    except (ValueError, TypeError, OverflowError):
        return 0.0


def _fresh(stamp):
    return -1000 <= time.time() * 1000 - timestamp_ms(stamp) <= MAX_AGE_MS


def _check_identity(row, native):
    for name in ("symbol", "s", "instId", "contract", "currency_pair", "contract_code"):
        if row.get(name) and str(row[name]).upper() != native.upper():
            raise QuoteRejected()


def read_public(client, venue, product, path, params):
    """Read through the selected trading client, including its demo environment."""
    if venue == "bitget" and getattr(client, "simulated_trading", False):
        status, data, _ = client._request("GET", path, params=params, headers={"PAPTRADING": "1"})
        if status >= 400 or str(data.get("code")) not in {"00000", "0"}:
            raise ValueError(f"Bitget HTTP {status}: {data.get('code')} {data.get('msg', '')}")
        return data
    if venue == "htx":
        request = client._spot_public_request if product == "spot" else client._swap_public_request
    else:
        request = client._public_request
    return request("GET", path, params=params)


def _book(client, venue, product, parts, side):
    url, params = _request_spec(venue, parts, product, 5)
    raw = read_public(client, venue, product, urlsplit(url).path, params)
    top = _book_prices(venue, product, params, raw)
    return top[side] if top else 0.0


def _book_prices(venue, product, params, raw):
    native = next(params[k] for k in ("symbol", "instId", "contract", "currency_pair", "contract_code") if k in params)
    data = raw.get("data") or raw.get("result") or raw.get("tick") or raw
    if isinstance(data, list):
        data = data[0]
    for row in (raw, data):
        _check_identity(row, native)
        if row.get("stale"):
            return 0.0
    if raw.get("ch") and not str(raw["ch"]).upper().startswith(f"MARKET.{native.upper()}."):
        raise QuoteRejected()
    bids, asks, _ = _extract_rows(venue, raw)
    # A quiet book can be current even if its last transaction was minutes ago.
    if venue == "binance":
        stamp = raw.get("E") or raw.get("T") or raw.get("ts")
    elif venue == "gate":
        stamp = raw.get("current") or raw.get("update")
    elif venue == "bybit":
        stamp = data.get("ts") or data.get("cts") or raw.get("time")
    else:
        stamp = data.get("ts") or raw.get("ts") or raw.get("requestTime") or raw.get("time")
    # Binance spot depth publishes only lastUpdateId. Its direct REST read is timed by the caller.
    if not (venue == "binance" and product == "spot" and not stamp and raw.get("lastUpdateId")):
        if not _fresh(stamp):
            return 0.0
    if not bids or not asks:
        return 0.0

    def top(row):
        price, size = (row.get("p"), row.get("s")) if isinstance(row, dict) else row[:2]
        return _positive(price) if _positive(size) else 0.0

    bid, ask = top(bids[0]), top(asks[0])
    if not bid or not ask or ask < bid or ask > bid * (1 + MAX_SPREAD):
        raise QuoteRejected()
    return {"buy": ask, "sell": bid, "event_at_ms": timestamp_ms(stamp) or int(time.time() * 1000)}


def _book_key(venue, product, parts):
    return "quick-entry-book:v1:" + scope_key(venue, product, parts.base, parts.quote)


def remember_public_book(venue, product, parts, params, raw):
    """Only server-fetched production books can populate this cache."""
    from app.utils.cache import CacheManager

    try:
        top = _book_prices(venue, product, params, raw)
        if top:
            top["received_at_ms"] = int(time.time() * 1000)
            CacheManager().set_newer_tick(_book_key(venue, product, parts), top, ttl=2)
    except Exception:
        logger.debug("Skipping execution book cache for %s %s", venue, parts.compact)


def _recent_book(client, venue, product, parts, side):
    if getattr(client, "simulated_trading", False) or getattr(client, "enable_demo_trading", False):
        return 0.0
    url, _ = _request_spec(venue, parts, product, 5)
    endpoint = str(getattr(client, "base_url", "")).rstrip("/")
    if venue == "okx" and endpoint == "https://openapi.okx.com":
        endpoint = "https://www.okx.com"
    if endpoint != "https://" + urlsplit(url).netloc:
        return 0.0
    top = market_data.read_quote(_book_key(venue, product, parts))
    if top and all(0 <= time.time() * 1000 - int(top[k]) <= 1000 for k in ("event_at_ms", "received_at_ms")):
        return _positive(top[side])
    return 0.0


def _last(client, venue, product, parts):
    spot = product == "spot"
    native = parts.compact
    if venue == "binance":
        path = "/api/v3/ticker/price" if spot else "/fapi/v2/ticker/price"
        row = read_public(client, venue, product, path, {"symbol": native})
        _check_identity(row, native)
        if row.get("symbol") != native or (not spot and not _fresh(row.get("time"))):
            return 0.0
    elif venue == "okx":
        native = parts.dashed if spot else parts.dashed + "-SWAP"
        row = client.get_ticker(inst_id=native)
        if not _fresh(row.get("ts")):
            return 0.0
    elif venue == "bitget":
        raw = read_public(client, venue, product, "/api/v3/market/tickers",
                          {"category": "SPOT" if spot else "USDT-FUTURES", "symbol": native})
        rows = raw.get("data") or []
        row = rows if isinstance(rows, dict) else next((r for r in rows if r.get("symbol") == native), {})
        if not _fresh(row.get("ts") or raw.get("requestTime")):
            return 0.0
    elif venue == "bybit":
        raw = read_public(client, venue, product, "/v5/market/tickers",
                          {"category": "spot" if spot else "linear", "symbol": native})
        row = next((r for r in raw["result"]["list"] if r.get("symbol") == native), {})
        if not _fresh(raw.get("time")):
            return 0.0
    elif venue == "htx":
        native = parts.compact.lower() if spot else parts.dashed
        path = "/market/detail/merged" if spot else "/linear-swap-ex/market/detail/merged"
        raw = read_public(client, venue, product, path, {"symbol" if spot else "contract_code": native})
        if raw.get("ch") and not str(raw["ch"]).upper().startswith(f"MARKET.{native.upper()}."):
            raise QuoteRejected()
        if not _fresh(raw.get("ts")):
            return 0.0
        row = raw.get("tick") or {}
    elif venue == "gate":
        native = parts.underscored
        field = "currency_pair" if spot else "contract"
        path = "/api/v4/spot/tickers" if spot else "/api/v4/futures/usdt/tickers"
        rows = read_public(client, venue, product, path, {field: native})
        row = next((r for r in rows if r.get(field) == native), {})
        # The general Gate ticker adapter may substitute mark or index for a missing trade.
        if not _positive(row.get("last")) and not _fresh(row.get("time") or row.get("ts")):
            return 0.0
    else:
        return 0.0
    _check_identity(row, native)
    stamps = ("time", "ts", "timestamp", "event_at_ms", "received_at_ms")
    if row.get("stale") or any(not _fresh(row[k]) for k in stamps if k in row):
        return 0.0
    price = _positive(row.get("last") or row.get("lastPrice") or row.get("lastPr") or row.get("close") or row.get("price"))
    return price or (0.0 if spot else _checked_mark(row))


def _checked_mark(row):
    mark = _positive(row.get("markPrice") or row.get("mark_price"))
    index = _positive(row.get("indexPrice") or row.get("index_price"))
    return mark if index and abs(mark / index - 1) <= MAX_SPREAD else 0.0


def _binance_mark(client, parts):
    row = read_public(client, "binance", "swap", "/fapi/v1/premiumIndex", {"symbol": parts.compact})
    if row.get("symbol") == parts.compact and _fresh(row.get("time")) and not row.get("stale"):
        return _checked_mark(row)
    return 0.0


def entry_price(client, symbol, product, venue, side):
    try:
        price = _positive(market_data.execution_stream_price(client, symbol, product))
    except Exception as exc:
        logger.debug("Quick Trade stream failed for %s %s: %s", venue, symbol, type(exc).__name__)
        price = 0.0
    if price:
        return price
    parts = normalize_symbol(symbol.split(":", 1)[0])
    try:
        price = _recent_book(client, venue, product, parts, side)
        if price:
            return price
    except Exception:
        logger.debug("Execution book cache unavailable for %s %s", venue, symbol)
    # A slow public endpoint must leave time for the next source. Keep the
    # original client's timeout unchanged for signed orders and reconciliation.
    if getattr(client, "timeout_sec", None):
        client = copy(client)
        client.timeout_sec = min(1.5, client.timeout_sec)
    sources = [
        ("book", lambda: _book(client, venue, product, parts, side)),
        ("last", lambda: _last(client, venue, product, parts)),
    ]
    if venue == "binance" and product == "swap":
        sources.append(("mark", lambda: _binance_mark(client, parts)))
    for name, read in sources:
        started = time.monotonic()
        try:
            price = read()
        except QuoteRejected:
            logger.warning("Quick Trade rejected %s for %s %s", name, venue, symbol)
            raise
        except Exception as exc:
            hint = parse_trade_error_hint(str(exc))
            if hint in {"quickTrade.errorHints.symbolUnavailable", "quickTrade.errorHints.regionRestricted",
                        "quickTrade.errorHints.binanceTradFiAgreement",
                        "quickTrade.errorHints.rateLimit", "quickTrade.errorHints.authError"}:
                raise QuoteRejected(hint) from exc
            logger.debug("Quick Trade %s failed for %s %s: %s", name, venue, symbol, type(exc).__name__)
            price = 0.0
        # Only Binance spot and Gate ticker can lack an exchange timestamp.
        untimed = (venue == "binance" and product == "spot") or (venue == "gate" and name == "last")
        if price and (not untimed or time.monotonic() - started <= MAX_AGE_MS / 1000):
            return price
    return 0.0

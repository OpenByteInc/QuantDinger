"""REST read quota metadata; scheduling and feedback live in SharedRequestBudget.

Reviewed 2026-12-12. Official references and rollout details:
docs/trading/EXCHANGE_REST_LIMITS.md. Unknown endpoints retain a small fallback
per endpoint/account, rather than throttling every account and route together.
"""

import json
import os
import re

from app.utils.exchange_request_budget import RequestQuota


_OKX_READS = {
    "/api/v5/market/candles": (40, 2),
    "/api/v5/market/history-candles": (20, 2),
    "/api/v5/market/books": (40, 2),
    "/api/v5/market/books-full": (10, 2),
    "/api/v5/market/ticker": (20, 2),
    "/api/v5/market/tickers": (20, 2),
    "/api/v5/public/instruments": (20, 2),
    "/api/v5/account/balance": (10, 2),
    "/api/v5/account/positions": (10, 2),
    "/api/v5/account/config": (5, 2),
}
_BITGET_READS = {
    **{f"/api/v3/market/{name}": (20, 1) for name in (
        "instruments", "tickers", "orderbook", "candles", "history-candles",
    )},
    **{f"/api/v2/{product}/market/{name}": (20, 1)
       for product in ("spot", "mix") for name in ("candles", "history-candles", "tickers")},
    "/api/v3/account/settings": (20, 1),
    "/api/v2/mix/account/account": (10, 1),
    "/api/v2/mix/account/accounts": (10, 1),
}
_BYBIT_READS = {
    path: (10, 1) for path in (
        "/v5/order/realtime", "/v5/order/history", "/v5/execution/list",
        "/v5/position/list", "/v5/position/closed-pnl",
        "/v5/account/wallet-balance", "/v5/account/transaction-log",
        "/v5/account/info",
    )
}


def legacy_read_limit(venue):
    value = os.getenv(f"{venue.upper()}_REST_READS_PER_SECOND", "auto").strip().lower()
    if value in {"", "auto"}:
        return None
    try:
        return max(1, int(value))
    except ValueError:
        return 5


def is_public_read(venue, path, authenticated):
    if not authenticated:
        return True
    prefixes = {
        "okx": ("/api/v5/market/", "/api/v5/public/"),
        "bybit": ("/v5/market/",),
        "bitget": ("/api/v3/market/", "/api/v2/mix/market/", "/api/v2/spot/market/", "/api/v2/spot/public/"),
        "htx": ("/market/", "/linear-swap-ex/market/", "/swap-ex/market/"),
    }
    if venue == "gate":
        return bool(re.match(
            r"/api/v4/(spot|futures/[^/]+|delivery/[^/]+)/(tickers|candlesticks|order_book|trades|contracts|currency_pairs)(/|$)",
            path,
        )) or path.startswith("/api/v4/stock/market/")
    return path.startswith(prefixes.get(venue, ()))


_SHARED_IP = {
    "bybit": (RequestQuota("ip:all", 600, 5, reserve=2),),
    "bitget": (RequestQuota("ip:all", 8000, 60, reserve=2),),
}


def read_quotas(venue, path, endpoint, *, public, derivatives=False):
    """The first quota owns response feedback; subsequent quotas are aggregates."""
    if venue == "okx":
        limit, window = _OKX_READS.get(path, (5, 1))
        return (RequestQuota(endpoint, limit, window),)
    if venue == "bybit":
        if public:
            return _SHARED_IP[venue]
        # Known trading reads use a common lower tier; fee-rate and unknown
        # endpoints keep the fallback instead of inheriting a higher quota.
        limit, window = _BYBIT_READS.get(path, (5, 1))
        return (RequestQuota(endpoint, limit, window), *_SHARED_IP[venue])
    if venue == "bitget":
        limit, window = _BITGET_READS.get(path, (5, 1))
        return (RequestQuota(endpoint, limit, window), *_SHARED_IP[venue])
    if venue == "gate":
        if path.startswith("/api/v4/stock/"):
            return (RequestQuota(endpoint, 5, 1),)
        if public or path.startswith(("/api/v4/spot/", "/api/v4/futures/", "/api/v4/delivery/", "/api/v4/options/")):
            return (RequestQuota(endpoint, 200, 10),)
        return (RequestQuota(endpoint, 5, 1),)
    if derivatives and endpoint.endswith(":read"):
        limit = 72 if ":linear:" in endpoint else 36
        return (RequestQuota(endpoint, limit, 3),)
    if derivatives and public:
        # Shared public family cap below both market and non-market ceilings.
        return (RequestQuota("ip:derivatives:public", 240, 3),)
    if derivatives:
        return (RequestQuota(endpoint, 5, 1),)
    # Legacy HTX spot quotas are shared, not independent for every URL.
    owner = endpoint.split(":")[2]
    return (RequestQuota(f"{owner}:spot:read", 10, 1),)


def write_ip_quotas(venue):
    return _SHARED_IP.get(venue, ())


def binance_read_weight(path, params):
    """Known hot reads only; unsupported API families keep legacy admission."""
    static = {
        "/api/v3/klines": 2, "/api/v3/exchangeInfo": 20,
        "/api/v3/time": 1, "/api/v3/account/commission": 20,
        "/api/v3/account": 20, "/api/v3/myTrades": 20, "/api/v3/order": 4,
        "/fapi/v1/exchangeInfo": 1, "/fapi/v1/time": 1,
        "/fapi/v1/positionSide/dual": 30, "/fapi/v1/income": 30, "/fapi/v1/commissionRate": 20,
        "/fapi/v2/account": 5, "/fapi/v3/account": 5,
        "/fapi/v2/balance": 5, "/fapi/v3/balance": 5,
        "/fapi/v2/positionRisk": 5, "/fapi/v3/positionRisk": 5,
        "/fapi/v1/userTrades": 5, "/fapi/v1/order": 1,
    }
    if path in static:
        return static[path]
    if path == "/fapi/v1/klines":
        try:
            count = max(1, int(params.get("limit", 500)))
        except (TypeError, ValueError, OverflowError):
            count = 1500
        return 1 if count < 100 else 2 if count < 500 else 5 if count <= 1000 else 10
    if path in {"/fapi/v1/ticker/price", "/fapi/v2/ticker/price"}:
        return 1 if params.get("symbol") else 2
    if path == "/api/v3/ticker/price":
        return 2 if params.get("symbol") else 4
    if path in {"/fapi/v1/premiumIndex", "/fapi/v1/ticker/24hr", "/fapi/v1/openOrders"}:
        return 1 if params.get("symbol") else (10 if path.endswith("premiumIndex") else 40)
    if path == "/api/v3/ticker/24hr":
        if params.get("symbol"):
            return 2
        symbols = params.get("symbols")
        if isinstance(symbols, str):
            try:
                symbols = json.loads(symbols)
            except ValueError:
                return 80
        if isinstance(symbols, (list, tuple)) and 0 < len(symbols) <= 100:
            return 2 if len(symbols) <= 20 else 40
        return 80
    if path == "/api/v3/openOrders":
        return 6 if params.get("symbol") else 80
    return None

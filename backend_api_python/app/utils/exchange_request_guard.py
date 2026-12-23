"""Venue-specific REST throttling without replaying HTTP or ambiguous orders."""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import math
import re
import time
from dataclasses import dataclass
from email.utils import parsedate_to_datetime
from urllib.parse import parse_qs, urlsplit

from app.utils.exchange_request_budget import ExchangeRateLimitError, RequestQuota, SharedRequestBudget
from app.utils.exchange_request_policy import is_public_read, legacy_read_limit, read_quotas, write_ip_quotas
from app.utils.manual_exchange_request import is_manual_exchange_request

logger = logging.getLogger(__name__)

_DOMAINS = {
    "okx": ("okx.com", "okx.cab", "okx.hk"),
    "bybit": ("bybit.com", "bybit.eu", "bybit.kz", "bybit.nl", "bybit-tr.com", "bybit.ae", "bybitgeorgia.ge", "bybick.com"),
    "bitget": ("bitget.com",),
    "gate": ("gateio.ws", "gate.com", "gateapi.io"),
    "htx": ("htx.com", "huobi.pro", "hbdm.com"),
}
_KEY_HEADERS = {"okx": "ok-access-key", "bybit": "x-bapi-api-key", "bitget": "access-key", "gate": "key"}
_CODES = {
    "okx": {"50011", "50061"},
    "bybit": {"10006", "429"},
    "bitget": {"429"},
    "gate": {"TOO_MANY_REQUESTS", "CONCURRENCY_LIMIT_EXCEEDED"},
    "htx": {"1032", "frequent-invoke", "base-request-exceed-number-limit", "base_request_exceed_number_limit", "base-user-request-exceed-limit"},
}
_HEADER_LIMITS = {
    "bybit": (("x-bapi-limit-status", "x-bapi-limit-reset-timestamp"),),
    "gate": (("x-gate-ratelimit-requests-remain", "x-gate-ratelimit-reset-timestamp"),),
    "htx": (("ratelimit-remaining", "ratelimit-reset"), ("x-hb-ratelimit-requests-remain", "x-hb-ratelimit-requests-expire")),
}
_FALLBACK_SECONDS = {"okx": 2, "bybit": 1, "bitget": 1, "gate": 10, "htx": 3}


def venue_for_url(url):
    host = (urlsplit(url).hostname or "").lower()
    return next((venue for venue, domains in _DOMAINS.items()
                 if any(host == domain or host.endswith("." + domain) for domain in domains)), "")


def _number(value):
    try:
        result = float(value)
        return result if math.isfinite(result) else None
    except (TypeError, ValueError):
        return None


def _endpoint(path):
    path = re.sub(r"/(orders|accounts)/[^/]+(?=/|$)", r"/\1/*", path)
    path = re.sub(r"/stock/market/[^/]+(?=/)", "/stock/market/*", path)
    return re.sub(r"/(contracts|currency_pairs)/[^/]+(?=/|$)", r"/\1/*", path)


@dataclass(frozen=True)
class RequestScope:
    venue: str
    ip: str
    endpoint: str
    lane: str
    limit: int | None
    order_budget: str = ""
    sublimit: tuple[str, int] | None = None
    quotas: tuple[RequestQuota, ...] = ()


class ExchangeRequestGuard:
    def __init__(self):
        self.budgets = {venue: SharedRequestBudget(exchange=venue) for venue in _DOMAINS}

    def scope(self, url, method="GET", *, headers=None, params=None):
        venue = venue_for_url(url)
        if not venue:
            return None
        parts = urlsplit(url)
        host = (parts.hostname or "").lower()
        headers = {str(k).lower(): str(v) for k, v in (headers or {}).items()}
        query = parse_qs(parts.query)
        params = params or {}
        key = headers.get(_KEY_HEADERS.get(venue, ""), "")
        if venue == "htx":
            key = str(params.get("AccessKeyId") or (query.get("AccessKeyId") or [""])[0])
        separate_demo_host = any(token in host for token in ("testnet", "demo", "test"))
        demo = separate_demo_host or (
            headers.get("x-simulated-trading") == "1" or headers.get("paptrading") == "1"
        )
        environment = f"{venue}:{'demo' if demo else 'live'}"
        ip = f"{venue}:{'demo' if separate_demo_host else 'live'}"
        # A high-entropy API key keys a domain-separated MAC, not a password hash.
        # Keep the identifier stable across workers without storing the credential.
        owner = hmac.new(key.encode(), b"quantdinger:exchange-rest:account:v1", hashlib.sha256).hexdigest() if key else "public"
        method = method.upper()
        read = method in {"GET", "HEAD"}
        # HTX swap reads also use POST. Match known read operations, never arbitrary POSTs.
        if venue == "htx" and method == "POST":
            read = bool(re.search(r"(?:account_info|position_info|order_info|order_detail|matchresults|openorders|hisorders|query|balance|positions|position_all|order_opens|order_history|order_trades)$", parts.path))
        public = is_public_read(venue, parts.path, bool(key))
        if read and public:
            owner = "public"
        lane = "public" if public else "account"
        if not read:
            lane = "write"
        endpoint = f"{ip if read and public else environment}:{owner}:{method}:{_endpoint(parts.path)}"
        # HTX derivatives publish shared read/trade budgets for each contract family.
        derivatives = host == "hbdm.com" or host.endswith(".hbdm.com")
        if venue == "htx" and derivatives and key and not public and not parts.path.startswith("/v5/"):
            family = "linear" if "linear" in parts.path else ("inverse" if "swap" in parts.path else "delivery")
            endpoint = f"{ip}:{owner}:{family}:{'read' if read else 'trade'}"
        limit = legacy_read_limit(venue)
        sublimit = None
        if venue == "okx" and read and parts.path == "/api/v5/account/config":
            sublimit = ("account:config", 2)
        order_budget = ""
        if venue == "okx" and method == "POST" and parts.path in {
            "/api/v5/trade/order", "/api/v5/trade/batch-orders",
            "/api/v5/trade/amend-order", "/api/v5/trade/amend-batch-orders",
        }:
            order_budget = f"{ip}:{owner}:new-amend-orders"
        quotas = read_quotas(venue, parts.path, endpoint, public=public, derivatives=derivatives) if read else write_ip_quotas(venue)
        return RequestScope(venue, ip, endpoint, lane, limit, order_budget, sublimit, quotas)

    def before_request(self, url, method="GET", *, headers=None, params=None):
        scope = self.scope(url, method, headers=headers, params=params)
        if scope is None:
            return None
        if is_manual_exchange_request():
            return scope
        budget = self.budgets[scope.venue]
        if scope.limit is not None:
            budget.admit(
                scope.ip, scope.lane, scope.limit,
                cooldown_scopes=(scope.endpoint, scope.order_budget), sublimit=scope.sublimit,
            )
        else:
            budget.admit_quotas(scope.ip, scope.lane, scope.quotas,
                                cooldown_scopes=(scope.endpoint, scope.order_budget))
        return scope

    def _observe_endpoint_remaining(self, scope, remaining, *, reset_after=None):
        if (scope.limit is not None or scope.lane == "write" or not scope.quotas
                or scope.quotas[0].key != scope.endpoint):
            return
        try:
            self.budgets[scope.venue].observe_remaining(
                scope.ip, scope.quotas[0], remaining, reset_after=reset_after,
            )
        except ExchangeRateLimitError:
            # A successful exchange result stays successful during a storage outage.
            pass

    def observe(self, scope, status, headers, text="", payload=None):
        if scope is None:
            return
        if payload is None:
            try:
                payload = json.loads(text)
            except (TypeError, ValueError):
                payload = {}
        body = payload if isinstance(payload, dict) else {}
        headers = {str(k).lower(): str(v) for k, v in (headers or {}).items()}
        code = next((str(body[key]) for key in ("retCode", "code", "err_code", "err-code", "label")
                     if body.get(key) is not None), "")
        limited = status == 429 or code in _CODES[scope.venue]
        ip_banned = scope.venue == "bybit" and status == 403 and "access too frequent" in text.lower()
        global_limit = ip_banned or (scope.venue == "bybit" and status == 429)
        delays = []
        retry = headers.get("retry-after", "")
        value = _number(retry)
        if value is not None:
            delays.append(value)
        elif retry:
            try:
                delays.append(parsedate_to_datetime(retry).timestamp() - time.time())
            except (ValueError, TypeError, OverflowError):
                pass
        remaining_values = []
        for remaining, reset in _HEADER_LIMITS.get(scope.venue, ()):
            available = _number(headers.get(remaining))
            if available is not None:
                remaining_values.append(available)
            if limited or (available is not None and available <= 0):
                stamp = _number(headers.get(reset))
                if stamp is not None:
                    delays.append((stamp / 1000 if stamp > 10**11 else stamp) - time.time())
        available = min(remaining_values, default=None)
        if not (limited or ip_banned) and (available is None or available > 0):
            if available is not None:
                self._observe_endpoint_remaining(scope, available)
            return
        seconds = max([v for v in delays if v > 0] or [_FALLBACK_SECONDS[scope.venue]]) + 0.1
        if ip_banned:
            seconds = max(seconds, 600.1)
        target = scope.ip if global_limit else scope.endpoint
        if scope.venue == "okx" and code == "50061" and scope.order_budget:
            target = scope.order_budget
        budget = self.budgets[scope.venue]
        try:
            budget._extend(target, "ban", seconds)
        except ExchangeRateLimitError:
            if limited or ip_banned:
                raise
            # A success must stay successful, even when its last quota was consumed.
        if target == scope.endpoint and scope.venue in _HEADER_LIMITS:
            self._observe_endpoint_remaining(scope, 0, reset_after=seconds)
        if limited or ip_banned:
            logger.warning("Exchange REST cooldown: venue=%s status=%s code=%s retry_after_sec=%s",
                           scope.venue, status, code, math.ceil(seconds))
            raise budget._limit(seconds, "IP cooldown" if global_limit else "endpoint cooldown")


exchange_request_guard = ExchangeRequestGuard()


def guarded_exchange_request(request, url, *, method="GET", **kwargs):
    scope = exchange_request_guard.before_request(url, method, headers=kwargs.get("headers"), params=kwargs.get("params"))
    response = request(url, **kwargs)
    if scope is not None:
        try:
            exchange_request_guard.observe(scope, response.status_code, getattr(response, "headers", {}), response.text)
        except Exception:
            response.close()
            raise
    return response

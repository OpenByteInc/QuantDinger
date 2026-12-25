"""Rolling quotas, scope isolation, HTTP behavior and real Redis contention."""

import multiprocessing
import os
import threading
import time
import uuid
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import Mock

import pytest

from app.utils import exchange_request_budget as module
from app.utils.binance_request_guard import BinanceRequestGuard
from app.utils.exchange_request_budget import ExchangeRateLimitError, RequestQuota, SharedRequestBudget
from app.utils.exchange_request_policy import binance_read_weight
from app.utils.request_priority import Priority, request_priority


@pytest.fixture
def automatic(monkeypatch, isolated_exchange_request_guard):
    for venue in ("okx", "bybit", "bitget", "gate", "htx", "binance"):
        monkeypatch.setenv(f"{venue.upper()}_REST_READS_PER_SECOND", "auto")
    return isolated_exchange_request_guard


class Clock:
    now = 100.0
    time = staticmethod(time.time)

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


@pytest.fixture
def clock(monkeypatch):
    value = Clock()
    monkeypatch.setattr(module, "time", value)
    return value


@pytest.mark.parametrize("path,limit,window", [
    ("market/candles", 40, 2), ("market/history-candles", 20, 2),
    ("market/books", 40, 2), ("market/tickers", 20, 2),
    ("account/balance", 10, 2), ("account/positions", 10, 2), ("account/config", 5, 2),
])
def test_okx_endpoint_windows(automatic, path, limit, window):
    scope = automatic.scope("https://www.okx.com/api/v5/" + path, headers={"OK-ACCESS-KEY": "a"})
    assert (scope.quotas[0].limit, scope.quotas[0].window) == (limit, window)


def test_market_burst_no_longer_blocks_unrelated_endpoint_or_account(automatic, clock):
    for _ in range(30):
        automatic.before_request("https://www.okx.com/api/v5/market/candles")
    for endpoint in ("balance", "positions"):
        for owner in ("a", "b"):
            for _ in range(8):
                automatic.before_request("https://www.okx.com/api/v5/account/" + endpoint,
                                         headers={"OK-ACCESS-KEY": owner})
    assert clock.now == 100


@pytest.mark.parametrize("mode,host,elapsed", [
    ("auto", "www.okx.com", 0),
    ("auto", "custom.example", .04),
    ("5", "www.okx.com", .04),
])
def test_native_candle_requests_are_paced_only_once(automatic, clock, monkeypatch, mode, host, elapsed):
    from app.data_sources import native_crypto

    monkeypatch.setenv("OKX_REST_READS_PER_SECOND", mode)
    monkeypatch.setattr(native_crypto, "time", clock)
    client = native_crypto.NativeCryptoPublicClient("okx", "swap", okx_host=host)
    session = Mock()
    client._http_session = Mock(return_value=session)
    response = session.get.return_value
    response.status_code, response.headers, response.text = 200, {}, '{"code":"0","data":[]}'
    response.json.return_value = {"code": "0", "data": []}
    for symbol in ("BTC/USDT", "ETH/USDT"):
        client.fetch_ohlcv(symbol, "1m", limit=1)
    assert session.get.call_count == 2
    assert clock.now == pytest.approx(100 + elapsed)
    if elapsed == 0:
        with request_priority():
            for _ in range(38):
                client.fetch_ohlcv("BTC/USDT", "1m", limit=1)
        assert clock.now == 100
        client.fetch_ohlcv("BTC/USDT", "1m", limit=1)
        assert clock.now == 102


def test_public_quota_and_cooldown_are_shared_even_with_api_key(automatic):
    url = "https://www.okx.com/api/v5/market/ticker"
    first = automatic.scope(url, headers={"OK-ACCESS-KEY": "a"})
    assert first.endpoint == automatic.scope(url, headers={"OK-ACCESS-KEY": "b"}).endpoint
    assert first.quotas == automatic.scope(url).quotas
    with pytest.raises(ExchangeRateLimitError):
        automatic.observe(first, 429, {"Retry-After": "20"})
    with pytest.raises(ExchangeRateLimitError):
        automatic.before_request(url)
    automatic.before_request("https://www.okx.com/api/v5/account/positions", headers={"OK-ACCESS-KEY": "a"})


def test_paper_headers_share_ip_capacity_but_keep_private_environment_isolated(automatic):
    url = "https://api.bitget.com/api/v3/account/settings"
    live = automatic.scope(url, headers={"ACCESS-KEY": "a"})
    paper = automatic.scope(url, headers={"ACCESS-KEY": "a", "paptrading": "1"})
    assert live.ip == paper.ip
    assert live.endpoint != paper.endpoint
    assert live.quotas[1] == paper.quotas[1]
    public_url = "https://www.okx.com/api/v5/market/ticker"
    assert automatic.scope(public_url).quotas == automatic.scope(public_url, headers={"x-simulated-trading": "1"}).quotas


def test_gate_stock_books_cannot_multiply_quota_by_changing_symbol(automatic):
    first = automatic.scope("https://api.gateio.ws/api/v4/stock/market/AAPL/orderbook")
    second = automatic.scope("https://api.gateio.ws/api/v4/stock/market/MSFT/orderbook")
    assert first.quotas == second.quotas


def test_htx_authenticated_public_requests_share_the_public_budget(automatic):
    url = "https://api.hbdm.com/linear-swap-ex/market/history/kline"
    assert automatic.scope(url).quotas == automatic.scope(url, params={"AccessKeyId": "a"}).quotas


@pytest.mark.parametrize("url,headers,limit,window", [
    ("https://api.bybit.com/v5/market/kline", {}, 600, 5),
    ("https://api.bybit.com/v5/order/realtime", {"X-BAPI-API-KEY": "a"}, 10, 1),
    ("https://api.bybit.com/v5/account/wallet-balance", {"X-BAPI-API-KEY": "a"}, 10, 1),
    ("https://api.bybit.com/v5/account/fee-rate", {"X-BAPI-API-KEY": "a"}, 5, 1),
    ("https://api.bybit.com/v5/unknown", {"X-BAPI-API-KEY": "a"}, 5, 1),
    ("https://api.bitget.com/api/v3/market/candles", {}, 20, 1),
    ("https://api.gateio.ws/api/v4/futures/usdt/candlesticks", {}, 200, 10),
    ("https://api.gateio.ws/api/v4/stock/positions", {"KEY": "a"}, 5, 1),
    ("https://api.hbdm.com/linear-swap-ex/market/history/kline", {}, 240, 3),
    ("https://api.huobi.pro/market/history/kline", {}, 10, 1),
])
def test_other_venues_keep_their_documented_quota_domains(automatic, url, headers, limit, window):
    scope = automatic.scope(url, headers=headers)
    assert (scope.quotas[0].limit, scope.quotas[0].window) == (limit, window)


def test_htx_post_reads_share_contract_family_budget(automatic):
    def scope(path):
        return automatic.scope("https://api.hbdm.com/linear-swap-api/v1/" + path, "POST",
                               params={"AccessKeyId": "a"})
    a, b = scope("swap_position_info"), scope("swap_account_info")
    assert a.quotas == b.quotas
    assert (a.quotas[0].limit, a.quotas[0].window) == (72, 3)


@pytest.fixture
def quota_store(request, monkeypatch):
    mode = getattr(request, "param", "memory")
    namespace = "qd-test-quota:" + uuid.uuid4().hex
    monkeypatch.setenv("EXCHANGE_REST_NAMESPACE", namespace)
    if mode == "redis":
        url = os.getenv("BINANCE_GUARD_TEST_REDIS_URL")
        if not url:
            pytest.skip("isolated Redis not supplied")
        monkeypatch.setenv("EXCHANGE_REST_REDIS_URL", url)
        a, b = SharedRequestBudget(), SharedRequestBudget()
    else:
        a = b = SharedRequestBudget()
        a._redis_url = ""
    yield a, b
    if mode == "redis":
        connection = a._connection()
        keys = list(connection.scan_iter(match=namespace + ":*"))
        if keys:
            connection.delete(*keys)
        connection.close()
        if b._redis is not None:
            b._redis.close()


@pytest.mark.parametrize("quota_store", ["memory", "redis"], indirect=True)
def test_concurrent_admission_obeys_every_overlapping_quota(quota_store):
    a, b = quota_store
    quotas = (RequestQuota("endpoint", 13, 10), RequestQuota("ip", 20, 10))
    with ThreadPoolExecutor(max_workers=24) as pool:
        results = list(pool.map(lambda i: (a, b)[i % 2]._reserve_quotas("okx", "account", quotas), range(60)))
    assert sum(delay == 0 for delay, _, _ in results) == 13
    other = (RequestQuota("other-endpoint", 20, 10), quotas[1])
    results = [b._reserve_quotas("okx", "account", other) for _ in range(10)]
    assert sum(delay == 0 for delay, _, _ in results) == 7


@pytest.mark.parametrize("quota_store", ["memory", "redis"], indirect=True)
def test_feedback_is_shared_consumed_and_never_replenished_by_late_response(quota_store):
    a, b = quota_store
    quota = RequestQuota("account:endpoint", 50, 2)
    a.observe_remaining("bybit", quota, 2)
    assert b._reserve_quotas("bybit", "account", (quota,))[0] == 0
    a.observe_remaining("bybit", quota, 40)
    assert a._reserve_quotas("bybit", "account", (quota,))[0] == 0
    assert b._reserve_quotas("bybit", "account", (quota,))[0] > 0
    assert b._reserve_quotas("bybit", "account", (RequestQuota("other:endpoint", 50, 2),))[0] == 0


@pytest.mark.parametrize("quota_store", ["memory", "redis"], indirect=True)
def test_exchange_reset_replaces_estimated_feedback_deadline(automatic, quota_store):
    first, second = quota_store
    url = "https://api.gateio.ws/api/v4/spot/tickers"
    automatic.budgets["gate"] = first
    scope = automatic.before_request(url)
    automatic.observe(scope, 200, {"X-Gate-RateLimit-Requests-Remain": "1"})
    automatic.before_request(url)
    automatic.observe(scope, 200, {
        "X-Gate-RateLimit-Requests-Remain": "0",
        "X-Gate-RateLimit-Reset-Timestamp": str(time.time() + .3),
    })
    automatic.budgets["gate"] = second
    with pytest.raises(ExchangeRateLimitError, match="active endpoint cooldown"):
        automatic.before_request(url)
    time.sleep(.45)
    automatic.before_request(url)


@pytest.mark.parametrize("quota_store", ["memory", "redis"], indirect=True)
@pytest.mark.parametrize("venue", ["bybit", "bitget"])
def test_busy_shared_ip_still_allows_trade_and_cancel(automatic, quota_store, venue):
    first, second = quota_store
    url = {"bybit": "https://api.bybit.com/v5/order/create",
           "bitget": "https://api.bitget.com/api/v2/mix/order/place-order"}[venue]
    scope = automatic.scope(url, "POST")
    total, = scope.quotas
    # Fill the shared window without needing thousands of HTTP calls.
    busy = RequestQuota(total.key, total.limit, total.window, cost=total.limit - 2)
    assert first._reserve_quotas(scope.ip, "public", (busy,))[0] == 0
    for priority in (Priority.NORMAL, Priority.LIVE_DATA):
        delay = second._reserve_quotas(scope.ip, "public", (total,), priority=priority)[0]
        assert delay > 2
    automatic.budgets[venue] = second
    automatic.before_request(url, "POST")
    automatic.before_request(url.rsplit("/", 1)[0] + "/cancel", "POST")
    with pytest.raises(ExchangeRateLimitError, match="local IP budget"):
        automatic.before_request(url, "POST")


@pytest.mark.parametrize("quota_store", ["redis"], indirect=True)
@pytest.mark.parametrize("lost_key", ["events", "used"])
def test_partial_redis_key_loss_does_not_release_consumed_capacity(quota_store, lost_key):
    a, b = quota_store
    quota = RequestQuota("weight", 10, 2, 5)
    for _ in range(2):
        assert a._reserve_quotas("binance", "account", (quota,))[0] == 0
    a._connection().delete(a._quota_key("binance", quota, lost_key))
    assert b._reserve_quotas("binance", "account", (quota,))[0] > 0


def test_shared_coordinator_outage_defers_auto_admission(automatic, monkeypatch):
    budget = automatic.budgets["okx"]
    budget._redis = Mock()
    budget._redis.eval.side_effect = ConnectionError("offline")
    for _ in range(2):
        with pytest.raises(ExchangeRateLimitError, match="coordinator unavailable"):
            automatic.before_request("https://www.okx.com/api/v5/market/candles")
    assert budget._redis.eval.call_count == 1


@pytest.mark.parametrize("quota_store", ["memory", "redis"], indirect=True)
def test_weighted_requests_keep_a_rolling_window(quota_store):
    a, b = quota_store
    quota = RequestQuota("weight", 10, .3, 4)
    assert a._reserve_quotas("binance", "account", (quota,))[0] == 0
    time.sleep(.1)
    assert b._reserve_quotas("binance", "account", (quota,))[0] == 0
    assert a._reserve_quotas("binance", "account", (quota,))[0] > .1
    time.sleep(.22)
    assert b._reserve_quotas("binance", "account", (quota,))[0] == 0
    assert a._reserve_quotas("binance", "account", (quota,))[0] > 0


@pytest.mark.parametrize("quota_store", ["memory", "redis"], indirect=True)
def test_normal_reads_leave_capacity_for_risk_and_fills(quota_store):
    a, b = quota_store
    quotas = (RequestQuota("positions", 5, 2),)
    for _ in range(3):
        assert a._reserve_quotas("okx", "account", quotas, priority=Priority.NORMAL)[0] == 0
    assert a._reserve_quotas("okx", "account", quotas, priority=Priority.NORMAL)[0] > 0
    assert b._reserve_quotas("okx", "account", quotas, priority=Priority.LIVE_DATA)[0] == 0
    assert a._reserve_quotas("okx", "account", quotas, priority=Priority.CRITICAL)[0] == 0
    assert b._reserve_quotas("okx", "account", quotas, priority=Priority.CRITICAL)[0] > 0


def test_exchange_ban_is_rechecked_after_local_wait(automatic, clock, monkeypatch):
    url = "https://www.okx.com/api/v5/account/config"
    scope = automatic.scope(url)
    budget = automatic.budgets["okx"]
    with request_priority():
        for _ in range(5):
            automatic.before_request(url)
        def sleep(delay):
            clock.now += delay
            budget._extend(scope.endpoint, "ban", 30)
        monkeypatch.setattr(clock, "sleep", sleep)
        with pytest.raises(ExchangeRateLimitError, match="active endpoint cooldown"):
            automatic.before_request(url)


def test_local_timeout_has_distinct_origin(automatic, clock, monkeypatch, caplog):
    budget = automatic.budgets["okx"]
    monkeypatch.setattr(budget, "_reserve_quotas", lambda *a, **kw: (1, False, 1))
    with pytest.raises(ExchangeRateLimitError) as error:
        automatic.before_request("https://www.okx.com/api/v5/market/candles")
    assert error.value.origin == "local"
    assert "window_sec=2" in caplog.text
    assert "waited_ms=2000" in caplog.text


@pytest.mark.parametrize("count,weight", [(99, 1), (100, 2), (499, 2), (500, 5), (1000, 5), (1500, 10)])
def test_binance_kline_weights_depend_on_page_size(count, weight):
    assert binance_read_weight("/fapi/v1/klines", {"limit": count}) == weight


def test_binance_uses_weight_instead_of_five_request_ceiling(automatic, clock, monkeypatch):
    monkeypatch.setenv("BINANCE_REST_WEIGHT_SOFT_LIMIT", "1800")
    guard = BinanceRequestGuard()
    guard._redis_url = ""
    with request_priority():
        for _ in range(20):
            guard.before_request("https://fapi.binance.com/fapi/v1/klines?limit=1500", public=True)
        guard.before_request("https://fapi.binance.com/fapi/v2/positionRisk")
    assert clock.now == 100
    assert guard._rolling[("live", "ip:read-weight")][2] == 205


def test_binance_market_burst_leaves_weight_for_position_and_fill_checks(automatic, clock, monkeypatch):
    monkeypatch.setenv("BINANCE_REST_WEIGHT_SOFT_LIMIT", "1800")
    guard = BinanceRequestGuard()
    guard._redis_url = ""
    base = "https://fapi.binance.com/fapi/"
    for _ in range(178):
        guard.before_request(base + "v1/klines", public=True, params={"limit": 1500})
        clock.now += .02
    with pytest.raises(ExchangeRateLimitError, match="local read budget"):
        guard.before_request(base + "v1/time", public=True)
    with request_priority():
        for path in ("v2/positionRisk", "v1/userTrades", "v2/account", "v2/balance"):
            guard.before_request(base + path)
        with pytest.raises(ExchangeRateLimitError, match="local read budget"):
            guard.before_request(base + "v1/order")
    guard.before_request(base + "v1/order", "DELETE")


def _process_reserve(arguments):
    url, namespace = arguments
    os.environ["EXCHANGE_REST_REDIS_URL"] = url
    os.environ["EXCHANGE_REST_NAMESPACE"] = namespace
    budget = SharedRequestBudget()
    quota = RequestQuota("worker-shared", 17, 30)
    return sum(budget._reserve_quotas("okx", "public", (quota,))[0] == 0 for _ in range(15))


def test_real_redis_budget_is_shared_across_processes():
    url = os.getenv("BINANCE_GUARD_TEST_REDIS_URL")
    if not url:
        pytest.skip("isolated Redis not supplied")
    import redis
    namespace = "qd-test-process-quota:" + uuid.uuid4().hex
    connection = redis.Redis.from_url(url)
    try:
        with ProcessPoolExecutor(max_workers=4, mp_context=multiprocessing.get_context("spawn")) as pool:
            counts = list(pool.map(_process_reserve, [(url, namespace)] * 4))
        assert sum(counts) == 17
    finally:
        keys = list(connection.scan_iter(match=namespace + ":*"))
        if keys:
            connection.delete(*keys)
        connection.close()


def test_actual_http_limit_is_not_retried_and_other_endpoint_stays_available(automatic):
    from app.utils.exchange_request_guard import guarded_exchange_request
    import requests

    class Handler(BaseHTTPRequestHandler):
        calls = []

        def do_GET(self):
            self.calls.append(self.path)
            self.send_response(429 if self.path == "/limited" else 200)
            self.send_header("Retry-After", "20")
            self.end_headers()
            self.wfile.write(b'{}')

        def log_message(self, *_args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    session = requests.Session()
    session.trust_env = False
    try:
        def request(_url, **kwargs):
            return session.get(f"http://127.0.0.1:{server.server_port}/limited", timeout=2)
        for _ in range(2):
            with pytest.raises(ExchangeRateLimitError):
                guarded_exchange_request(request, "https://www.okx.com/api/v5/market/candles")
        assert Handler.calls == ["/limited"]
        with guarded_exchange_request(
            lambda _url: session.get(f"http://127.0.0.1:{server.server_port}/ok", timeout=2),
            "https://www.okx.com/api/v5/account/positions",
        ) as response:
            assert response.status_code == 200
        assert Handler.calls == ["/limited", "/ok"]
    finally:
        session.close()
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)

"""Contention, priority propagation and hard limits, without exchange traffic."""

import os
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from app.services.execution_streams.processor import ExecutionEventProcessor
from app.services.ibkr_trading import session
from app.services.live_trading import factory
from app.services.live_trading.position_query import _read_position_snapshot
from app.services.openapi_brokers import forthright
from app.services.trading_executor import TradingExecutor
from app.utils import exchange_request_budget as budgets
from app.utils.binance_request_guard import BinanceRequestGuard
from app.utils.exchange_request_guard import ExchangeRequestGuard
from app.utils.manual_exchange_request import manual_exchange_request
from app.utils.request_priority import Priority, current_priority, request_priority


class Clock:
    now = 100.0

    def monotonic(self):
        return self.now

    def sleep(self, delay):
        assert delay > 0
        self.now += delay


@pytest.fixture
def clock(monkeypatch):
    timer = Clock()
    monkeypatch.setattr(budgets, "time", timer)
    return timer


def local_budget():
    budget = budgets.SharedRequestBudget(exchange="okx")
    budget._redis_url = ""
    return budget


@pytest.mark.parametrize("venue,url", [
    ("binance", "https://fapi.binance.com/fapi/v1/klines"),
    ("okx", "https://www.okx.com/api/v5/market/candles"),
    ("bybit", "https://api.bybit.com/v5/market/kline"),
    ("bitget", "https://api.bitget.com/api/v2/mix/market/candles"),
    ("gate", "https://api.gateio.ws/api/v4/spot/candlesticks"),
    ("htx", "https://api.huobi.pro/market/history/kline"),
])
def test_public_burst_leaves_room_for_live_strategy_and_risk(venue, url, clock, monkeypatch):
    monkeypatch.setenv(f"{venue.upper()}_REST_READS_PER_SECOND", "5")
    if venue == "binance":
        guard = BinanceRequestGuard()
        guard._redis_url = ""
        options = {"public": True}
    else:
        guard = ExchangeRequestGuard()
        guard.budgets[venue]._redis_url = ""
        options = {}
    for _ in range(3):
        guard.before_request(url, **options)
    with request_priority(Priority.LIVE_DATA):
        guard.before_request(url, **options)
        with request_priority():
            guard.before_request(url, **options)
        assert current_priority() == Priority.LIVE_DATA
    assert current_priority() == Priority.NORMAL
    assert clock.now == 100
    guard.before_request(url, **options)
    assert clock.now == 101


@pytest.mark.parametrize("limit,expected", [
    (1, [0, 1]),
    (2, [0, .8, 1]),
    (3, [0, .35, .8, 1]),
    (5, [0, 0, 0, .35, .8, 1]),
])
def test_unused_slots_return_to_background_without_raising_cap(clock, limit, expected):
    budget = local_budget()
    for at in expected:
        budget.admit("okx:live", "account", limit)
        assert clock.now - 100 == pytest.approx(at)


def test_critical_reads_and_writes_still_obey_hard_limits(clock):
    budget = local_budget()
    with request_priority():
        for _ in range(5):
            budget.admit("live", "public", 5)
        budget.admit("live", "write", 5)
        budget.admit("live", "account", 5)
        assert clock.now == 100
        budget.admit("live", "public", 5)
        assert clock.now == 101
        budget._extend("live", "ban", 15)
        for lane in ("public", "write", "account"):
            with pytest.raises(budgets.ExchangeRateLimitError, match="active venue cooldown"):
                budget.admit("live", lane, 5)
        assert clock.now == 101


def test_waiting_read_rechecks_new_endpoint_ban_before_consuming_slot(clock, monkeypatch):
    budget = local_budget()
    budget.admit("okx", "account", 1)

    def delay(seconds):
        clock.now += seconds
        budget._extend("balance", "ban", 5)

    monkeypatch.setattr(clock, "sleep", delay)
    with request_priority(), pytest.raises(budgets.ExchangeRateLimitError, match="active endpoint"):
        budget.admit("okx", "account", 1, cooldown_scopes=("balance",))
    budget.admit("okx", "account", 1, cooldown_scopes=("orders",))
    assert clock.now == 101


def test_position_check_preserves_guard_deadline_without_issuing_a_second_read():
    cooldown = budgets.ExchangeRateLimitError(12, "active endpoint cooldown", exchange="okx")
    fetch = Mock(side_effect=cooldown)
    with pytest.raises(budgets.ExchangeRateLimitError) as error:
        _read_position_snapshot(
            fetch, client=object(), exchange_config={"exchange_id": "okx"}, symbol="BTC/USDT", side="short",
        )
    assert error.value is cooldown
    fetch.assert_called_once_with()


@pytest.mark.parametrize("host", [
    "data.alpaca.markets", "api.alpaca.markets", "localhost", "openapi-gw.techfx88.com",
    "openapi.itiger.com", "api.webull.com",
])
def test_broker_traffic_does_not_compete_for_crypto_windows(host):
    url = f"https://{host}/v1/quote"
    assert ExchangeRequestGuard().before_request(url) is None
    binance = BinanceRequestGuard()
    binance.admit = Mock()
    binance.before_request(url)
    binance.admit.assert_not_called()


def test_equity_quotes_stay_batched_and_preserve_feed_metadata(monkeypatch):
    from app.services.trading_executor import DataSourceFactory

    seen = []

    def quotes(market, symbols, **kwargs):
        seen.append((market, symbols, current_priority()))
        return {symbol: {"last": 100, "timestamp": 1234} for symbol in symbols}

    monkeypatch.setattr(DataSourceFactory, "get_tickers", quotes)
    members = [
        {"market": market, "key": symbol, "symbol": symbol}
        for market, symbol in (("USStock", "NVDA"), ("USStock", "AAPL"), ("HKStock", "00700"),
                               ("CNStock", "600519"))
    ]
    metadata = {}
    prices = TradingExecutor._execution_account_prices(members, {}, {}, equity_quotes=metadata)
    assert prices == {"NVDA": 100, "AAPL": 100, "00700": 100, "600519": 100}
    assert seen == [
        ("USStock", ["NVDA", "AAPL"], Priority.CRITICAL),
        ("HKStock", ["00700"], Priority.CRITICAL),
        ("CNStock", ["600519"], Priority.CRITICAL),
    ]
    assert all(metadata[symbol]["timestamp"] == 1234 for symbol in prices)


@pytest.mark.parametrize("priority,wait", [(Priority.NORMAL, 2), (Priority.CRITICAL, 2), (Priority.LIVE_DATA, 6)])
def test_sustained_local_pressure_is_bounded_and_identifiable(clock, monkeypatch, priority, wait):
    budget = local_budget()
    monkeypatch.setattr(budget, "_reserve", lambda *args, **kwargs: (1, False))
    with request_priority(priority), pytest.raises(budgets.ExchangeRateLimitError, match="local read budget"):
        budget.admit("live", "account", 1)
    assert clock.now == 100 + wait
    assert current_priority() == Priority.NORMAL


def test_okx_config_cap_and_total_are_charged_atomically(clock, monkeypatch):
    guard = ExchangeRequestGuard()
    guard.budgets["okx"]._redis_url = ""
    monkeypatch.setenv("OKX_REST_READS_PER_SECOND", "5")

    def get(path):
        return guard.before_request("https://www.okx.com/api/v5/account/" + path,
                                    headers={"OK-ACCESS-KEY": "placeholder"})

    with request_priority():
        for path in ("balance", "positions", "config", "config", "positions"):
            get(path)
        assert clock.now == 100
        get("balance")
        assert clock.now == 101
        for _ in range(3):
            get("config")
        assert clock.now == 102


def test_projection_uses_reserved_account_slot_and_keeps_failed_events_retryable(clock):
    budget = local_budget()
    for _ in range(4):
        budget.admit("okx", "account", 5)
    repo = Mock()
    repo.pending.return_value = [{"id": 17767}, {"id": 17768}]
    repo.resolve_binding.return_value = {"owner_type": "pending_order"}
    processor = ExecutionEventProcessor(repository=repo, grid_actors=object())
    processor._already_projected = lambda _: False

    def project(event, _binding):
        budget.admit("okx", "account", 5)
        budget._extend("okx", "ban", 7)

    processor._process_pending_order = project
    assert processor.process_pending() == 1
    assert clock.now == pytest.approx(100.35)
    repo.mark_processed.assert_called_once_with(17767)
    assert repo.mark_failed.call_args.args[0] == 17768
    assert current_priority() == Priority.NORMAL


def test_price_fallback_only_for_missing_standard_instruments(monkeypatch):
    seen = []

    def ticker(*, inst_id):
        seen.append((inst_id, current_priority()))
        if inst_id.startswith("SOL"):
            raise budgets.ExchangeRateLimitError(5)
        return {"last": "45100" if inst_id.startswith("BTC") else "nan"}

    monkeypatch.setattr(factory, "create_client", lambda *a, **kw: SimpleNamespace(get_ticker=ticker))
    fallback = Mock(return_value={"ETH": 1234})
    monkeypatch.setattr(TradingExecutor, "_live_prices", staticmethod(fallback))
    members = [
        {"market": "Crypto", "symbol": f"{symbol}/USDT", "key": symbol, "market_type": "swap"}
        for symbol in ("BTC", "ETH", "SOL", "XRP")
    ]
    members[-1]["api_family"] = "delivery"
    prices = TradingExecutor._execution_account_prices(members, {"exchange_id": "okx"}, {})
    assert prices == {"BTC": 45100, "ETH": 1234}
    fallback.assert_called_once_with([members[1]])
    assert [priority for _, priority in seen] == [Priority.CRITICAL] * 4
    assert current_priority() == Priority.NORMAL


def test_nested_priority_is_restored_on_exception_and_cannot_grant_manual_access():
    from app.utils.manual_exchange_request import is_manual_exchange_request

    with pytest.raises(ValueError), request_priority(), request_priority(Priority.LIVE_DATA):
        assert current_priority() == Priority.CRITICAL
        assert not is_manual_exchange_request()
        raise ValueError
    assert current_priority() == Priority.NORMAL
    with manual_exchange_request():
        assert current_priority() == Priority.CRITICAL
    assert current_priority() == Priority.NORMAL


def test_real_redis_coordinates_reserved_slots_across_workers(monkeypatch):
    url = os.getenv("BINANCE_GUARD_TEST_REDIS_URL")
    if not url:
        pytest.skip("isolated Redis not supplied")
    monkeypatch.setenv("EXCHANGE_REST_REDIS_URL", url)
    monkeypatch.setenv("EXCHANGE_REST_NAMESPACE", "qd-test-priority:" + uuid.uuid4().hex)
    a, b = (budgets.SharedRequestBudget(exchange="okx") for _ in range(2))
    for worker in (a, b):
        worker._connection().ping()
    barrier = threading.Barrier(12)

    def compete(index):
        barrier.wait(timeout=5)
        return (a, b)[index % 2]._reserve("okx", "public", 5, priority=Priority.NORMAL)

    with ThreadPoolExecutor(max_workers=12) as pool:
        assert list(pool.map(compete, range(12))).count((0, False)) == 3
    assert b._reserve("okx", "public", 5, priority=Priority.LIVE_DATA) == (0, False)
    assert a._reserve("okx", "public", 5, priority=Priority.CRITICAL) == (0, False)
    assert b._reserve("okx", "public", 5, priority=Priority.CRITICAL)[0] > 0
    for worker in (a, b):
        assert worker._reserve("okx", "account", 3, sublimit=("config", 2)) == (0, False)
    assert a._reserve("okx", "account", 3, sublimit=("config", 2))[0] > 0
    assert b._reserve("okx", "account", 3) == (0, False)
    assert a._reserve("okx", "account", 3)[0] > 0
    a._extend("okx", "ban", 5)
    with request_priority(), pytest.raises(budgets.ExchangeRateLimitError, match="active venue"):
        b.admit("okx", "write", 5)


def wait_until(predicate):
    deadline = time.monotonic() + 3
    while not predicate():
        assert time.monotonic() < deadline
        time.sleep(.005)


def test_ibkr_order_and_cancel_pass_queued_quote_on_same_owner_thread(monkeypatch):
    monkeypatch.setattr(session, "require_local_desktop_brokers_allowed", lambda _: None)
    active, release = threading.Event(), threading.Event()
    calls = []

    class Client:
        connected = False

        def __init__(self, config):
            pass

        def get_quote(self, symbol):
            calls.append((symbol, threading.get_ident()))
            if symbol == "first":
                active.set()
                assert release.wait(5)

        def place_market_order(self):
            calls.append(("order", threading.get_ident()))

        def cancel_order(self):
            calls.append(("cancel", threading.get_ident()))

        def disconnect(self):
            pass

    owner = session.OwnedSession(SimpleNamespace(owner_user_id=53), Client)
    try:
        with ThreadPoolExecutor(max_workers=4) as pool:
            try:
                first = pool.submit(owner.get_quote, "first")
                assert active.wait(2)
                quote = pool.submit(owner.get_quote, "queued")
                wait_until(lambda: owner._queue.qsize() == 1)
                order = pool.submit(owner.place_market_order)
                wait_until(lambda: owner._queue.qsize() == 2)
                cancel = pool.submit(owner.cancel_order)
                wait_until(lambda: owner._queue.qsize() == 3)
            finally:
                release.set()
            for future in (first, quote, order, cancel):
                future.result(3)
        assert calls == [(name, owner._thread.ident) for name in ("first", "order", "cancel", "queued")]
    finally:
        owner._closed = True
        owner._thread.join(2)


@pytest.mark.parametrize("protective", [False, True])
def test_forthright_order_takes_next_slot_without_shortening_interval(monkeypatch, protective):
    from contextlib import nullcontext
    active, release = threading.Event(), threading.Event()
    timer = Clock()
    calls = []

    def sleep(delay):
        if not active.is_set():
            active.set()
            assert release.wait(5)
        timer.sleep(delay)

    monkeypatch.setattr(forthright, "time", SimpleNamespace(monotonic=timer.monotonic, sleep=sleep))
    pacer = forthright._RequestPacer()
    pacer.wait()

    def request(critical):
        with request_priority(Priority.CRITICAL if critical or protective else Priority.NORMAL):
            with forthright.protective_dispatch() if protective and critical else nullcontext():
                pacer.wait()
        assert not forthright._protective_dispatch.get()
        calls.append((critical, timer.now))

    with ThreadPoolExecutor(max_workers=2) as pool:
        try:
            quote = pool.submit(request, False)
            assert active.wait(2)
            order = pool.submit(request, True)
            wait_until(lambda: len(pacer._waiting) == 2)
        finally:
            release.set()
        order.result(3)
        quote.result(3)
    assert calls == [(True, pytest.approx(101.05)), (False, pytest.approx(102.1))]


@pytest.mark.parametrize("method", ["place_order", "cancel_order"])
def test_forthright_submission_and_authorization_use_critical_priority(method):
    checks = []
    client = SimpleNamespace(
        authorization_guard=lambda: checks.append(current_priority()),
        _query=Mock(side_effect=lambda _: current_priority()),
    )
    assert forthright.ForthrightClient._trade(client, method) == Priority.CRITICAL
    assert checks == [Priority.CRITICAL]
    client._query.assert_called_once_with(method)
    assert current_priority() == Priority.NORMAL

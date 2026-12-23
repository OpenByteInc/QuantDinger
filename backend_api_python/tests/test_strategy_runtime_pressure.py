"""Regression cases for stale signals, finality waits and unmatched account events."""
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock

import pandas as pd
import pytest

from app.services import shared_market_price_feed as shared
from app.services.execution_streams import processor
from app.services.market_price_stream import SignalTickerFeed
from app.services.strategy_runtime import candle_readiness
from app.services.strategy_runtime.prices import RuntimePrices, acquire_runtime_feed


def pair(venue="okx", product="swap", symbol="BTC/USDT"):
    return dict(key=symbol, market="Crypto", exchange_id=venue, market_type=product, symbol=symbol)


@pytest.fixture
def signals(monkeypatch):
    monkeypatch.setenv("SHARED_PUBLIC_MARKET_FEED_ENABLED", "1")
    opened = []
    monkeypatch.setattr(SignalTickerFeed, "start", lambda feed: opened.append(feed))
    registry = shared.SharedPublicMarketPriceFeedRegistry(SignalTickerFeed)
    monkeypatch.setattr(shared, "_signal_feeds", registry)
    yield opened
    assert registry.snapshot() == {"feeds": 0, "references": 0}


@pytest.mark.parametrize("venue", ["okx", "binance"])
@pytest.mark.parametrize("product", ["spot", "swap"])
def test_signal_tickers_share_last_trade_without_sharing_live_marks(signals, venue, product):
    import time
    stamp = int(time.time() * 1000)
    loader = Mock(return_value={"BTC/USDT": 99.0})
    members = [pair(venue, product)]
    live_before = shared.shared_public_market_price_feed_registry.snapshot()
    handles = [shared.acquire_signal_ticker_feed(members, loader) for _ in range(36)]
    try:
        assert len(signals) == 1
        feed = signals[0]
        if venue == "binance":
            assert "btcusdt@ticker" in feed._url()
            data = {"s": "BTCUSDT", "c": "123", "p": "11", "E": stamp}
        else:
            instrument = "BTC-USDT-SWAP" if product == "swap" else "BTC-USDT"
            assert feed._subscribe_messages()[0]["args"][0]["instId"] == instrument
            data = [{"instId": instrument, "last": "123", "markPx": "11", "ts": str(stamp)}]
        feed._handle_message(Mock(), {"data": data})
        for handle in handles:
            snapshot = handle.snapshot()
            assert snapshot.prices == {"BTC/USDT": 123.0}
            assert snapshot.source == "public_websocket"
        loader.assert_not_called()
        assert shared.shared_public_market_price_feed_registry.snapshot() == live_before
    finally:
        for handle in handles:
            handle.release()


def test_no_timestamp_old_tick_and_bad_prices_cannot_replace_rest(signals):
    import time

    handle = shared.acquire_signal_ticker_feed([pair()], lambda: {"BTC/USDT": 88.0})
    try:
        signals[0]._handle_message(Mock(), {"data": [
            {"instId": "BTC-USDT", "last": "1234", "ts": int(time.time() * 1000)},
        ]})
        for ts, value in ((None, "10"), (int(time.time() * 1000) - 30000, "11"),
                          (int(time.time() * 1000), "nan")):
            signals[0]._handle_message(Mock(), {"data": [{"instId": "BTC-USDT-SWAP", "last": value, "ts": ts}]})
            snap = handle.snapshot(max_age_seconds=2)
            assert snap.prices == {"BTC/USDT": 88.0}
            assert snap.source == "rest_fallback"
    finally:
        handle.release()


def test_unrelated_and_custom_routes_stay_on_configured_data_source(signals, monkeypatch):
    from app.services.market_data_service import market_data

    for members in ([], [pair(symbol=f"A{i}/USDT") for i in range(30)],
                    [pair(), pair("binance")], [pair(), pair(product="spot")],
                    [dict(pair(), instrument_id="OTHER")], [dict(pair(), api_family="options")],
                    [dict(pair(), market="Futures")], [pair("unsupported")], [pair(symbol="BTC/USD")]):
        assert shared.acquire_signal_ticker_feed(members, Mock()) is None
    monkeypatch.setattr(market_data, "prefix", lambda *a: "custom:")
    assert shared.acquire_signal_ticker_feed([pair()], Mock()) is None
    assert not signals


def test_dynamic_pool_quotes_refresh_and_forget_removed_symbols(signals):
    first, second = pair(), pair(symbol="ETH/USDT")
    for mode in ("signal", "live"):
        assert acquire_runtime_feed(mode=mode, venue="okx", static=False,
                                    instruments=[first], rest_fallback=Mock()) is None
        book = RuntimePrices(mode)
        book.update({first["key"]: 100}, now=10, max_age=10, members={first["key"]})
        result = book.update({first["key"]: 150, second["key"]: 120}, now=11, max_age=10,
                             members={second["key"]})
        assert result == book.last == {second["key"]: 120}
        assert book.seen == {second["key"]: 11}


def test_live_feeds_do_not_mix_products_or_special_routes():
    for instruments in (
        [pair(), pair(product="spot", symbol="ETH/USDT")],
        [pair("binance")], [dict(pair(), market="HKStock")], [dict(pair(), api_family="stock")],
    ):
        assert acquire_runtime_feed(mode="live", venue="okx", static=True,
                                    instruments=instruments, rest_fallback=Mock()) is None


def test_late_or_invalid_ticks_never_refresh_a_cached_mark():
    book = RuntimePrices("live")
    assert book.update({"key": 14}, now=2, max_age=3) == {"key": 14}
    for stamp, value in ((1, 999), (4, 999), (3, float("inf")), (3, -1), (float("nan"), 999)):
        assert book.update({"key": value}, now=3, max_age=3, observed_at={"key": stamp}) == {"key": 14}
    assert book.seen == {"key": 2}
    assert not book.update({}, now=6, max_age=3)
    assert book.last == {"key": 14}


def test_slow_fallback_expires_before_returning_to_grid(monkeypatch):
    from app.services import market_price_stream

    clock = Mock()
    clock.monotonic.side_effect = [10.0, 21.0]
    monkeypatch.setattr(market_price_stream, "time", clock)
    feed = market_price_stream.PublicMarketPriceFeed(
        exchange_id="okx", market_type="swap", instruments=[pair()],
        rest_fallback=lambda: {"BTC/USDT": 123},
    )
    snapshot = feed.snapshot(max_age_seconds=10)
    assert snapshot.prices == {} and snapshot.source == "unavailable"


def test_retry_targets_missing_symbol_and_secondary_frequency():
    primary, missing = pair(), pair("binance", symbol="ETH/USDT")
    now = datetime(2026, 12, 11, 12, 1, 5, tzinfo=timezone.utc)
    frame = pd.DataFrame({"close": [123.]}, index=[pd.Timestamp("2026-12-11T12:00:00Z")])
    failure = candle_readiness.missing_bar_failure(
        {"1m": {primary["key"]: frame}}, [primary, missing], primary, "1h", now,
    )
    assert failure.code == "incomplete_market_data"
    assert (failure.exchange_id, failure.symbol, failure.timeframe) == ("binance", "ETH/USDT", "1m")
    retry = candle_readiness.BarRetry()
    assert [retry.delay(1, 5, "Crypto") for _ in range(5)] == [1, 2, 4, 5, 5]
    assert retry.delay(2, 5, "Crypto") == 1
    assert [retry.delay(3, 5, "Forex") for _ in range(5)] == [5, 10, 20, 30, 30]
    retry.reset()
    assert retry.delay(3, 5, "Futures") == 5


def test_unmatched_events_yield_slots_without_counting_as_failures(monkeypatch):
    repo = Mock()
    worker = processor.ExecutionEventProcessor(repo, grid_actors=Mock())
    monkeypatch.setattr(worker, "_already_projected", lambda event_id: False)
    timing = Mock()
    monkeypatch.setattr(processor, "observe_projection", timing)
    now = datetime.now(timezone.utc)
    repo.pending.return_value = [
        {"id": age, "received_at": now - timedelta(seconds=age)} for age in (0, 5, 40, 119, 121)
    ]
    repo.resolve_binding.return_value = None
    assert worker.process_pending() == 1
    repo.mark_processed.assert_called_once_with(121)
    assert repo.defer_binding_lookup.call_count == 3
    repo.defer_binding_lookup.assert_any_call(5, 1.0)
    repo.defer_binding_lookup.assert_any_call(40, 3.0)
    assert 0 < repo.defer_binding_lookup.call_args.args[1] <= 1
    assert timing.call_count == 1 and timing.call_args.kwargs["unbound"]
    repo.pending.return_value = repo.pending.return_value[1:2]
    repo.resolve_binding.return_value = {"owner_type": "pending_order"}
    submit = Mock()
    monkeypatch.setattr(worker, "_process_pending_order", submit)
    assert worker.process_pending() == 1
    submit.assert_called_once()
    repo.mark_processed.assert_called_with(5)
    repo.mark_failed.assert_not_called()
    assert not timing.call_args.kwargs["unbound"]

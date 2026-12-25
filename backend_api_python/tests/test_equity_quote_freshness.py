"""Provider timestamps, cache replays, and live equity protection boundaries."""

from types import SimpleNamespace

import pandas as pd
import pytest

from app.data_sources.quote_time import quote_timestamp
from app.data_sources.us_stock import USStockDataSource
from app.services.strategy_runtime.price_freshness import filter_execution_prices
from app.services.strategy_runtime.price_freshness import daily_signal_wait_reason
from app.services.strategy_runtime.price_freshness import execution_price_age_limit, equity_quote_max_age_seconds
from app.services.trading_executor import TradingExecutor


NOW = pd.Timestamp("2026-11-25T15:00:30Z")
KEY = "USStock:WDAY"


@pytest.fixture(autouse=True)
def default_quote_age(monkeypatch):
    monkeypatch.delenv("EQUITY_QUOTE_MAX_AGE_MINUTES", raising=False)


def test_held_quote_uses_last_mature_tick_and_keeps_the_new_tick_for_next_cycle():
    from app.services.strategy_runtime.price_freshness import align_position_quotes

    now, previous = NOW.timestamp(), {}

    def tick(price, stamp, clock, max_age=10):
        prices = {KEY: price}
        quotes = {KEY: dict(source="forthright", last=price, quote_time=stamp)}
        align_position_quotes(prices, quotes, previous, clock, max_age=max_age)
        return filter_execution_prices(prices, quotes, now=pd.Timestamp(round(clock * 1000), unit="ms", tz="UTC"),
                                       execution_mode="live"), quotes[KEY]["quote_time"]

    assert tick(40, now - 1, now) == ({KEY: 40}, now - 1)
    assert tick(41, now + 1, now + .72) == ({KEY: 40}, now - 1)
    assert tick(42, now + 2, now + 1.72) == ({KEY: 41}, now + 1)
    assert tick(42, now + 2, now + 2.1) == ({KEY: 42}, now + 2)
    assert tick(43, now + 9, now + 8.9) == ({KEY: 42}, now + 2)
    assert tick(44, now + 16, now + 15.9, max_age=5)[0] == {}
    assert tick(45, now + 27, now + 26.9)[0] == {}
    assert tick(46, now + 35, now + 28)[0] == {}


@pytest.mark.parametrize("changed", [{"source": "other"}, {"stale": True}, {"session": "pre"}, {"last": 19}])
def test_position_clock_alignment_cannot_bridge_missing_or_incompatible_quotes(changed):
    from app.services.strategy_runtime.price_freshness import align_position_quotes

    now, previous = NOW.timestamp(), {}
    prior = dict(source="forthright", last=40, quote_time=now - 1)
    align_position_quotes({KEY: 40}, {KEY: prior}, previous, now, max_age=10)
    early = dict(source="forthright", last=41, quote_time=now + 1)
    prices, quotes = {KEY: 41}, {KEY: {**early, **changed}}
    align_position_quotes(prices, quotes, previous, now + .9, max_age=10)
    assert prices[KEY] == 41
    assert filter_execution_prices(prices, quotes, now=NOW, execution_mode="live") == {}
    align_position_quotes({}, {}, previous, now + 2, max_age=10)
    assert not previous


def test_hk_clock_skew_can_only_use_a_mature_tick():
    from app.services.strategy_runtime.price_freshness import align_position_quotes, batch_quote_delay

    hk = "HKStock:01044.HK"
    now = pd.Timestamp("2026-12-23T03:59:22.455Z")
    quote = dict(source="forthright", last=22.50, quote_time=now.timestamp() + 1.545)
    assert batch_quote_delay({hk: quote}, now.timestamp()) == pytest.approx(1.545)
    assert batch_quote_delay({"CNStock:600000": quote}, now.timestamp()) == 0
    assert batch_quote_delay({hk: quote}, now.timestamp() - 1) == 0
    quotes, prices = {hk: quote}, {hk: 22.5}
    assert not filter_execution_prices(prices, quotes, now=now, execution_mode="live")
    previous = {hk: (22.4, dict(quote, last=22.4, quote_time=now.timestamp() - 3))}
    align_position_quotes(prices, quotes, previous, now.timestamp(), max_age=5)
    assert filter_execution_prices(prices, quotes, now=now, execution_mode="live") == {hk: 22.4}
    assert previous[hk][0][1] == quote
    assert filter_execution_prices({hk: 22.5}, {hk: quote}, now=now + pd.Timedelta(seconds=2),
                                   execution_mode="live") == {hk: 22.5}


@pytest.mark.parametrize("lead", [1.866, 1.882, 1.915, 2.0])
def test_us_forthright_open_buffers_early_tick_without_using_future_price(lead):
    from app.services.strategy_runtime.price_freshness import align_position_quotes, batch_quote_delay

    stamp = pd.Timestamp("2026-12-24T14:31:03Z")
    now = stamp - pd.Timedelta(seconds=lead)
    early = dict(last=42, quote_time=stamp.timestamp(), source="forthright", session="regular")
    previous = {}
    assert batch_quote_delay({KEY: early}, now.timestamp()) == pytest.approx(lead)
    assert batch_quote_delay({KEY: early}, stamp.timestamp() - 2.001) == 0
    prices, quotes = {KEY: 42}, {KEY: early}
    align_position_quotes(prices, quotes, previous, now.timestamp(), max_age=10)
    assert not filter_execution_prices(prices, quotes, now=now, execution_mode="live")
    for offset in range(1, 6):
        current = stamp + pd.Timedelta(seconds=offset-1)
        prices = {KEY: 42 + offset}
        quotes = {KEY: dict(early, last=42 + offset, quote_time=stamp.timestamp()+offset)}
        align_position_quotes(prices, quotes, previous, current.timestamp(), max_age=10)
        assert quotes[KEY]["quote_time"] == current.timestamp()
        assert filter_execution_prices(prices, quotes, now=current, execution_mode="live") == {KEY: 41 + offset}


@pytest.mark.parametrize("key", [KEY, "HKStock:01044.HK"])
def test_native_receipt_skew_does_not_flush_a_mature_tick(key):
    from app.services.strategy_runtime.price_freshness import align_position_quotes, batch_quote_delay

    origin = pd.Timestamp("2026-12-24T15:03:00Z" if key == KEY else "2026-12-24T02:03:00Z")
    previous = {}
    for i in range(14):
        stamp = origin.timestamp() + i
        lead = (2.606, 2.303, 1.866)[i % 3]
        current = origin + pd.Timedelta(seconds=i) - pd.Timedelta(milliseconds=round(lead * 1000))
        now = current.timestamp()
        quote = dict(source="forthright", session="newprice", last=100 + i, quote_time=stamp,
                     received_at_ms=round(now * 1000) - 1)
        prices, quotes = {key: 100 + i}, {key: quote}
        assert batch_quote_delay(quotes, now) == pytest.approx(lead)
        align_position_quotes(prices, quotes, previous, now, max_age=10)
        available = filter_execution_prices(prices, quotes, now=current, execution_mode="live")
        if i < 2:
            assert not available
        else:
            index = int(now - origin.timestamp())
            assert available == {key: 100 + index}
            assert quotes[key]["quote_time"] == origin.timestamp() + index
        assert len(previous[key]) <= 6


def test_measured_skew_does_not_accept_invalid_receipts_or_future_prices():
    from app.services.strategy_runtime.price_freshness import align_position_quotes, batch_quote_delay

    now = NOW.timestamp()
    for lead, receipt in [(3, None), (3, "bad"), (3, 0.1), (3, -3), (3.5, 0), (6, 0)]:
        quote = dict(source="forthright", last=41, quote_time=now + lead,
                     received_at_ms=receipt if isinstance(receipt, str) or receipt is None else round((now + receipt) * 1000))
        prices, quotes = {KEY: 41}, {KEY: quote}
        assert not batch_quote_delay(quotes, now)
        prior = {KEY: (40, dict(quote, last=40, quote_time=now - 1))}
        align_position_quotes(prices, quotes, prior, now, max_age=10)
        assert not prior
        assert not filter_execution_prices(prices, quotes, now=NOW, execution_mode="live")


def test_millisecond_quote_cannot_round_across_session_open():
    hk = "HKStock:01044.HK"
    now = pd.Timestamp("2026-12-23T05:00:00.123456789Z")
    for timestamp, valid in [("04:59:59.999", False), ("05:00:00.010", True), ("05:00:00.124", False)]:
        seen = pd.Timestamp("2026-12-23T" + timestamp + "Z").timestamp()
        quote = {hk: dict(source="forthright", last=22.5, quote_time=seen)}
        assert bool(filter_execution_prices({hk: 22.5}, quote, now=now, execution_mode="live")) == valid


def test_whole_second_batch_wait_does_not_change_order_freshness():
    from app.services.strategy_runtime.price_freshness import batch_quote_delay

    now = NOW.timestamp() - 0.28
    quotes = {KEY: dict(source="forthright", last=42, quote_time=NOW.timestamp()),
              "other": dict(source="forthright", quote_time=now + 30),
              "foreign": dict(source="other", quote_time=now + 0.7),
              "stale": dict(source="forthright", quote_time=now + 0.6, stale=True)}
    assert batch_quote_delay(quotes, now) == pytest.approx(0.28)
    assert batch_quote_delay(quotes, NOW.timestamp()) == 0
    early = NOW - pd.Timedelta(milliseconds=280)
    assert not filter_execution_prices({KEY: 42}, quotes, now=early, execution_mode="live")
    assert filter_execution_prices({KEY: 42}, quotes, now=NOW, execution_mode="live") == {KEY: 42}
    reason = daily_signal_wait_reason([{"key": KEY}], {}, {}, clock=0, max_age=90, quotes=quotes, now=early)
    assert "ahead_by_0.280s" in reason


def test_us_chart_fallback_waits_in_background_without_backdating_or_accumulating_delays():
    from app.services.strategy_runtime.price_freshness import batch_quote_delay

    key = "USStock:BRK.B"
    now = NOW - pd.Timedelta(milliseconds=1215)
    quote = dict(quote_source="yahoo:chart", last=42, quote_time=NOW.timestamp())
    quotes = {key: quote, KEY: dict(source="forthright", last=41, quote_time=NOW.timestamp() - 1)}
    assert batch_quote_delay(quotes, now.timestamp()) == pytest.approx(1.215)
    assert not filter_execution_prices({key: 42}, quotes, now=now, execution_mode="live")
    assert batch_quote_delay(quotes, NOW.timestamp()) == 0
    assert filter_execution_prices({key: 42}, quotes, now=NOW, execution_mode="live") == {key: 42}
    for invalid in [dict(stale=True), dict(quote_time=NOW.timestamp()+5),
                    dict(quote_time=NOW.timestamp()+.1), dict(quote_time=None)]:
        assert batch_quote_delay({key: {**quote, **invalid}}, now.timestamp()) == 0


def test_daily_wait_diagnostic_tracks_missing_quotes_and_recovery():
    members = [{"key": KEY}, {"key": "USStock:AAPL"}]
    quotes = {KEY: {"quote_source": "yahoo", "quote_time": NOW.timestamp() - 600}}
    reason = daily_signal_wait_reason(members, {"USStock:AAPL": 100}, {"USStock:AAPL": 10},
                                     clock=10, max_age=90, quotes=quotes, now=NOW)
    assert "1/2" in reason
    assert f"{KEY}[source=yahoo,age=600s]" in reason
    prices = {KEY: 171.17, "USStock:AAPL": 100}
    seen = {KEY: 10, "USStock:AAPL": 10}
    assert daily_signal_wait_reason(members, prices, seen, clock=10, max_age=90, quotes={}, now=NOW) == ""
    assert daily_signal_wait_reason(members, prices, seen, clock=101, max_age=10, quotes={}, now=NOW) == ""
    assert "2/2" in daily_signal_wait_reason(members, prices, seen, clock=971, max_age=10, quotes={}, now=NOW)


def filtered(observed, now=NOW, *, market="USStock", mode="live"):
    key = f"{market}:WDAY"
    return filter_execution_prices(
        {key: 171.17}, {key: {"last": 171.17, "quote_time": observed}},
        now=now, execution_mode=mode,
    )


@pytest.mark.parametrize("value", [None, "", "bad-time", False, float("nan"), float("inf"), -1])
def test_unknown_or_invalid_time_is_not_request_time(value):
    assert quote_timestamp(value) == 0


def test_provider_times_have_explicit_timezone_and_seconds():
    assert quote_timestamp(NOW.timestamp()) == NOW.timestamp()
    assert quote_timestamp(NOW.timestamp() * 1000) == NOW.timestamp()
    assert quote_timestamp("2026-11-25 10:00:30") == 0
    assert quote_timestamp("2026-11-25 10:00:30", timezone="America/New_York") == NOW.timestamp()
    assert quote_timestamp(NOW.isoformat()) == NOW.timestamp()


@pytest.mark.parametrize("age,valid", [(0, True), (60, True), (90, True), (91, True), (300, True), (900, True), (960, True), (961, False), (-1, False)])
def test_quote_age_is_based_on_provider_time(age, valid):
    assert bool(filtered(NOW.timestamp() - age)) is valid


@pytest.mark.parametrize("market", ["USStock", "HKStock", "CNStock", "AStock"])
def test_configured_age_applies_to_observation_and_receipt_clocks(monkeypatch, market):
    monkeypatch.setenv("EQUITY_QUOTE_MAX_AGE_MINUTES", "5")
    now = pd.Timestamp("2026-11-25T06:00:00Z") if market != "USStock" else NOW
    assert filtered(now.timestamp() - 300, now, market=market)
    assert not filtered(now.timestamp() - 301, now, market=market)
    assert execution_price_age_limit(f"{market}:TEST", 10) == 300
    assert execution_price_age_limit(f"{market}:TEST", 10, "signal") == 10
    assert execution_price_age_limit("Crypto:BTC/USDT", 10) == 10


@pytest.mark.parametrize("value", ["", "nan", "inf", "-1", "0", "61", "1.5", "bad"])
def test_invalid_environment_age_uses_bounded_default(monkeypatch, value):
    monkeypatch.setenv("EQUITY_QUOTE_MAX_AGE_MINUTES", value)
    assert equity_quote_max_age_seconds() == 960


@pytest.mark.parametrize("observed", [None, 0, "broken", float("nan")])
def test_missing_observation_time_cannot_trigger_equity_exit(observed):
    assert filtered(observed) == {}


@pytest.mark.parametrize("price", [None, 0, "bad-price", 172.])
def test_fresh_timestamp_cannot_validate_a_different_cached_price(price):
    assert filter_execution_prices(
        {KEY: 171.17}, {KEY: {"last": price, "quote_time": NOW.timestamp()}},
        now=NOW, execution_mode="live",
    ) == {}


@pytest.mark.parametrize("market,now,observed", [
    ("USStock", "2026-11-25T14:30:10Z", "2026-11-25T14:29:59Z"),
    ("USStock", "2026-11-25T21:00:01Z", "2026-11-25T20:59:59Z"),
    ("USStock", "2026-11-27T18:00:01Z", "2026-11-27T17:59:59Z"),
    ("USStock", "2026-11-26T15:00:00Z", "2026-11-26T15:00:00Z"),
    ("HKStock", "2026-11-25T05:00:10Z", "2026-11-25T04:59:59Z"),
    ("CNStock", "2026-11-25T05:00:10Z", "2026-11-25T04:59:59Z"),
])
def test_recent_price_must_belong_to_current_regular_session(market, now, observed):
    assert filtered(pd.Timestamp(observed).timestamp(), pd.Timestamp(now), market=market) == {}


def test_asian_equity_quotes_and_crypto_signal_behavior():
    clock = pd.Timestamp("2026-11-25T05:01:00Z")
    for market in ("HKStock", "CNStock", "AStock"):
        assert filtered(clock.timestamp(), clock, market=market)
    assert filtered(None, market="Crypto")
    assert filtered(None, mode="signal")


def test_expired_quote_cannot_be_revived_by_cache_hit_or_receipt_clock(monkeypatch):
    from app.services import trading_executor

    source = USStockDataSource.__new__(USStockDataSource)
    source.clear_quote_cache()
    monkeypatch.setenv("US_STOCK_QUOTE_BATCH_WINDOW_MS", "0")
    monkeypatch.setenv("US_STOCK_QUOTE_CACHE_TTL_SEC", "3600")
    monkeypatch.setattr(source, "_fetch_ticker", lambda _: {
        "last": 171.17, "quote_time": NOW.timestamp(), "quote_source": "test",
    })
    monkeypatch.setattr(trading_executor.DataSourceFactory, "get_tickers", lambda _market, symbols, **kw: source.get_tickers(symbols))
    quotes = {}
    candidates = [{"market": "USStock", "symbol": "WDAY", "key": KEY}]
    try:
        first = TradingExecutor._execution_account_prices(candidates, {}, {}, equity_quotes=quotes)
        assert filter_execution_prices(first, quotes, now=NOW, execution_mode="live") == first
        again = TradingExecutor._execution_account_prices(candidates, {}, {}, equity_quotes=quotes)
        assert again == first
        assert quotes[KEY]["quote_time"] == NOW.timestamp()
        assert filter_execution_prices(again, quotes, now=NOW + pd.Timedelta(seconds=961), execution_mode="live") == {}
    finally:
        source.clear_quote_cache()


def test_finnhub_preserves_trade_timestamp(monkeypatch):
    source = USStockDataSource.__new__(USStockDataSource)
    monkeypatch.setattr(source, "_fetch_finnhub_quote", lambda _: {"c": 171.17, "t": NOW.timestamp()})
    assert source._fetch_ticker("WDAY")["quote_time"] == NOW.timestamp()


def test_yahoo_batch_keeps_last_non_null_bar_timestamp(monkeypatch):
    from app.data_sources import us_stock

    index = pd.DatetimeIndex([NOW - pd.Timedelta(minutes=1), NOW])
    frame = pd.DataFrame({("WDAY", field): [171., float("nan")] for field in ("Open", "High", "Low", "Close")}, index=index)
    monkeypatch.setattr(us_stock.yf, "download", lambda *a, **kw: frame)
    quote = USStockDataSource.__new__(USStockDataSource)._fetch_yfinance_batch_quotes(["WDAY"])["WDAY"]
    assert quote["quote_time"] == index[0].timestamp()


@pytest.mark.parametrize("meta,closes,expected_time", [
    ({"regularMarketPrice": 171., "regularMarketTime": NOW.timestamp() - 600}, [170., 172.], NOW.timestamp() - 600),
    ({"regularMarketPrice": 171.}, [170., 172.], 0),
    ({}, [170., None], NOW.timestamp() - 60),
])
def test_yahoo_price_and_time_are_from_same_observation(monkeypatch, meta, closes, expected_time):
    from app.data_sources import us_stock

    result = {"meta": meta, "timestamp": [NOW.timestamp() - 60, NOW.timestamp()], "indicators": {"quote": [{"close": closes}]}}
    response = SimpleNamespace(raise_for_status=lambda: None, json=lambda: {"chart": {"result": [result]}})
    monkeypatch.setattr(us_stock, "public_get", lambda *a, **kw: response)
    quote = USStockDataSource.__new__(USStockDataSource)._fetch_yahoo_chart_quote("WDAY")
    assert quote["quote_time"] == expected_time


def test_nasdaq_time_is_market_time_not_server_timezone(monkeypatch):
    from app.data_sources import us_stock

    primary = {"lastSalePrice": "$171.17", "lastTradeTimestamp": "Nov 25, 2026 10:00 AM ET"}
    response = SimpleNamespace(raise_for_status=lambda: None, json=lambda: {"data": {"primaryData": primary}})
    monkeypatch.setattr(us_stock, "public_get", lambda *a, **kw: response)
    quote = USStockDataSource.__new__(USStockDataSource)._fetch_nasdaq_quote("WDAY")
    assert quote["quote_time"] == NOW.timestamp() - 30


@pytest.mark.parametrize("module_name,code", [("hk_stock", "00700"), ("cn_stock", "600519")])
def test_tencent_adapters_retain_original_quote_time(monkeypatch, module_name, code):
    from importlib import import_module

    module = import_module("app.data_sources." + module_name)
    parts = [""] * 35
    parts[3], parts[30] = "100", "20261125100030"
    monkeypatch.setattr(module, "fetch_quote", lambda _: parts)
    cls = module.HKStockDataSource if module_name == "hk_stock" else module.CNStockDataSource
    quote = cls().get_ticker(code)
    assert quote["quote_time"] == pd.Timestamp("2026-11-25T02:00:30Z").timestamp()

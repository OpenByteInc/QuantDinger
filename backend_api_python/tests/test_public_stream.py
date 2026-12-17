import asyncio
import json
from concurrent.futures import Future
from unittest.mock import AsyncMock, Mock

from app.services.market import entitlements, public_stream, quote_stream
from app.services.market.chart_relay import ChartRelay
from app.services.market.public_relay import PublicGrant, PublicRelay
from app.services.market.quote_collector import WatchlistQuoteCollector


def test_venue_config_is_cached_and_reloadable(tmp_path, monkeypatch):
    from app.services.settings import env_file
    from app.utils import trading_venue_visibility as venues
    path = tmp_path / "venue-config"
    path.write_text("ENABLED_TRADING_VENUES=okx")
    monkeypatch.setattr(env_file, "ENV_FILE_PATH", str(path))
    read = env_file.read_env_file
    load = Mock(side_effect=lambda: read(str(path)))
    monkeypatch.setattr(env_file, "read_env_file", load)
    assert not venues.is_trading_venue_enabled("forthright")
    assert not venues.is_trading_venue_enabled("forthright")
    assert load.call_count == 1
    path.write_text("ENABLED_TRADING_VENUES=okx,forthright")
    assert venues.is_trading_venue_enabled("forthright")
    assert load.call_count == 2
    assert not venues.is_trading_venue_enabled("forthright", {"ENABLED_TRADING_VENUES": ""})


def test_access_cache_is_scoped_and_revoked_on_commit_or_eviction(monkeypatch):
    from app.utils import trading_venue_visibility
    monkeypatch.setattr(trading_venue_visibility, "is_trading_venue_enabled", lambda *_: True)
    versions = {}
    redis = Mock()
    redis.getex.side_effect = lambda k, ex: versions.get(k)
    redis.get.side_effect = versions.get
    redis.set.side_effect = lambda k, v, **kw: versions.setdefault(k, v.encode())
    redis.delete.side_effect = lambda k: versions.pop(k, None)
    monkeypatch.setattr(entitlements, "_versions", lambda: redis)
    db = {1: {}, 2: {"securities": "B"}}
    load = Mock(side_effect=lambda uid, *args: db[uid])
    monkeypatch.setattr(entitlements, "_read_bindings", load)
    assert not entitlements._bindings(1)
    assert not entitlements._bindings(1)
    assert entitlements._bindings(2)["securities"] == "B"
    assert load.call_count == 2
    db[1] = {"securities": "A"}
    entitlements.invalidate_bindings(1)
    assert entitlements._bindings(1)["securities"] == "A"
    db[1] = {}
    versions.clear()
    assert not entitlements._bindings(1)
    redis.getex.side_effect = ConnectionError()
    assert entitlements._bindings(2)["securities"] == "B"
    assert load.call_count == 5


def test_expired_grant_cannot_forward_private_bars():
    async def run():
        client = AsyncMock()
        relay = ChartRelay(client)
        queue = asyncio.Queue()
        relay.listeners[("live", "bar", "version", "old")] = {queue}
        client.mget.return_value = [b"x", f"x|{int(quote_stream.time.time()*1000)}|bar".encode(), b"new"]
        await relay.distribute()
        assert queue.empty()
    asyncio.run(run())


def test_public_grants_never_register_any_broker_asset(monkeypatch):
    from app.services.market import watchlist
    rows = [{"market": "Crypto"}, {"market": "USStock"}]
    monkeypatch.setattr(watchlist, "get_user_watchlist_pairs", lambda uid: rows)
    monkeypatch.setattr(entitlements, "binding", lambda market: market == "USStock")
    store = Mock()
    monkeypatch.setattr(public_stream, "QuoteSnapshotStore", lambda: store)
    assert public_stream.watchlist_ticket(7) is None
    store.touch.assert_not_called()
    assert not public_stream.public_chart("USStock", "AAPL", "1m", "fd:7:")
    assert not public_stream.public_chart("Crypto", "X", "1m", "")
    assert not public_stream.public_chart("USStock", "AAPL", "1m", "", "123")
    assert public_stream.public_chart("USStock", "AAPL", "1m", "")


def test_fanout_coalesces_redis_reads_preserves_latest_and_releases_slots():
    async def run():
        cache = AsyncMock()
        relay = PublicRelay(cache)
        first, second = asyncio.Queue(1), asyncio.Queue(1)
        a = PublicGrant(1, "quotes", ("a"*32, "b"*32))
        b = PublicGrant(2, "quotes", ("b"*32,))
        assert relay.add(a, first) and relay.add(b, second)
        relay.limit = 2
        assert not relay.add(a, asyncio.Queue())
        now = int(quote_stream.time.time()*1000)
        def row(price, dt=0):
            return json.dumps(dict(price=price, received_at_ms=now+dt)).encode()
        cache.mget.return_value = [row(10), row(20)]
        await relay.distribute()
        assert len(cache.mget.call_args.args[0]) == 2
        assert len(json.loads(first.get_nowait())) == 2
        await relay.distribute()
        assert first.empty()
        cache.mget.return_value = [row(11, -20000), row(22)]
        await relay.distribute()
        assert [r["price"] for r in json.loads(first.get_nowait())] == [22]
        assert json.loads(second.get_nowait())[0]["price"] == 22
        relay.remove(a, first)
        relay.remove(b, second)
        assert not relay.connections and not relay.groups and not relay.last
    asyncio.run(run())


def test_minute_snapshot_is_labelled_and_never_treated_as_a_fresh_tick():
    from app.services.market.public_relay import _decode
    quote = dict(market="USStock", source="yahoo:minute", price=22, event_at_ms=60000, received_at_ms=120000)
    def decode(**kwargs):
        return _decode("quotes", json.dumps({**quote, **kwargs}).encode(), 122000)
    snapshot = json.loads(decode())
    assert snapshot["snapshot_only"] and snapshot["stale"] and snapshot["event_at_ms"] == 60000
    assert decode(stale=True) is None
    assert decode(source="public_websocket") is None
    assert decode(event_at_ms=0) is None
    assert decode(event_at_ms=20000) is None
    assert decode(received_at_ms=99000) is None


def test_rotation_includes_all_30000_and_expires_old_pages(monkeypatch):
    client = Mock()
    monkeypatch.setattr(quote_stream.time, "time", lambda: 10)
    client.zrangebyscore.side_effect = lambda *a, start, num, **kw: [
        (str(i), 60) for i in range(start, min(start+num, 30000))]
    client.mget.side_effect = lambda keys: [
        json.dumps(dict(asset_id=key, symbol=key, market="USStock", preferred_exchange_id=""))
        for key in keys]
    store = quote_stream.QuoteSnapshotStore(client)
    for i in range(15):
        assert len(store.active()) == (i+1)*2000
    monkeypatch.setattr(quote_stream.time, "time", lambda: 61)
    assert not store.active()


def test_equities_do_not_starve_after_refresh_deadline():
    store = Mock()
    store.active.return_value = {str(i): dict(market="USStock", symbol=str(i)) for i in range(2501)}
    collector = WatchlistQuoteCollector(store=store)
    collector._pools = {"other": Mock()}
    collector._pools["other"].submit.side_effect = lambda *a: Future()
    collector._next_fetch = {str(i): 1 for i in range(2500)}
    collector.tick()
    assert "2500" in collector._pending


def test_candles_keep_provider_volume_and_share_http_cache_key(monkeypatch):
    from app.utils import request_guard
    from app.services.market_data_service import market_data
    monkeypatch.setattr(market_data, "prefix", lambda *a: "")
    provider = Mock(return_value=[dict(time=1700000000, open=20, close=21, high=23, low=19, volume=725)])
    monkeypatch.setattr(request_guard, "guarded_cached", provider)
    result = public_stream._load_bar("USStock", "AAPL", "1m")
    assert result["timestamp"] == 1700000000000 and result["volume"] == 725
    assert provider.call_args.args[0] == "indicator_kline_history_v3:USStock:AAPL:1m:3::::"
    provider.return_value[0]["volume"] = -1
    assert public_stream._load_bar("USStock", "AAPL", "1m") is None


def test_bar_display_price_rejects_other_symbols_and_expires_separately():
    from app.services.market.public_relay import _decode
    store = Mock()
    item = json.dumps(["USStock", "AAPL", "1m"])
    bar = dict(timestamp=100000, observed=105000, close=20, volume=85, max_age_ms=30000)
    quote = dict(market="USStock", symbol="AAPL", price=22, event_at_ms=104000)
    for invalid in (dict(symbol="MSFT"), dict(stale=True), dict(event_at_ms=90000)):
        store.read.return_value = [{**quote, **invalid}]
        public_stream._attach_quote(store, item, bar)
        assert "display_price" not in bar
    store.read.return_value = [quote]
    public_stream._attach_quote(store, item, bar)
    assert bar["display_price"] == 22 and bar["close"] == 20 and bar["volume"] == 85
    raw = json.dumps(bar).encode()
    assert _decode("bars", raw, 106000) == raw
    assert "display_price" not in json.loads(_decode("bars", raw, 120000))
    assert _decode("bars", raw, 140000) is None


def test_multiple_batches_share_slots_with_smaller_markets_and_single_quotes():
    collector = WatchlistQuoteCollector(store=Mock())
    pool = Mock()
    pool.submit.side_effect = lambda *a: Future()
    collector._pools = {"other": pool}
    rows = {str(i): dict(market="USStock", symbol=str(i)) for i in range(501)}
    rows["hk"] = dict(market="HKStock", symbol="00700")
    rows["fx"] = dict(market="Forex", symbol="EURUSD")
    assert collector._schedule_equities(rows, 1, 0) == 3
    assert [len(call.args[2]) for call in pool.submit.call_args_list] == [100, 1, 100]
    assert len(collector._pending) == 201 and "hk" in collector._pending


def test_public_minute_tick_does_not_append_each_second_or_erase_volume():
    start = 1797528900
    candle = dict(time=start, open=21, high=22, low=19, close=20, volume=640)
    tick = dict(time=start+53, open=23, high=23, low=23, close=23, volume=0)
    raw = [candle, tick]
    assert public_stream.chart_rows(raw, "USStock", "1m") == [dict(candle, high=23, close=23)]
    assert public_stream.chart_rows(raw, "USStock", "5m") == [dict(candle, high=23, close=23)]
    assert public_stream.chart_rows(raw, "HKStock", "1m") is raw
    assert public_stream.chart_rows(raw, "USStock", "1D") is raw
    assert raw[0]["close"] == 20 and raw[1]["time"] == start+53
    for delta in (61, 74, 119):
        next_tick = dict(tick, time=start+delta)
        assert public_stream.chart_rows([candle, next_tick], "USStock", "1m")[-1]["time"] == start+60

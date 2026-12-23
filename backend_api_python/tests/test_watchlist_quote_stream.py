import json
import time
from concurrent.futures import Future

import pytest

from app.services.market.watchlist_ticker import WatchlistTickerFeed
from app.services.market.quote_stream import QuoteSnapshotStore, stream_watchlist_quotes
from app.services.market.quote_collector import WatchlistQuoteCollector


def feed(exchange="binance", market="spot"):
    return WatchlistTickerFeed(exchange_id=exchange, market_type=market,
        instruments=[{"key": "btc", "symbol": "BTC/USDT"}])


def test_futures_watchlist_uses_last_trade_not_mark_price():
    ticker = feed(market="swap")
    assert "@ticker" in ticker._url() and "markPrice" not in ticker._url()
    ticker._parse({"data": {"s": "BTCUSDT", "c": "105", "o": "100", "p": "5", "E": 200}})
    assert ticker.quotes()["btc"]["price"] == 105
    assert ticker.quotes()["btc"]["changePercent"] == pytest.approx(5)
    ticker._parse({"data": {"s": "BTCUSDT", "c": "90", "o": "100", "E": 100}})
    assert ticker.quotes()["btc"]["price"] == 105


def test_spot_watchlist_uses_binance_public_market_data_endpoint():
    assert feed()._url() == "wss://data-stream.binance.vision/stream?streams=btcusdt@ticker"


def test_okx_keeps_price_change_and_timestamp_together():
    ticker = feed("okx", "swap")
    ticker._parse({"data": [{"instId": "BTC-USDT-SWAP", "last": "95", "open24h": "100", "ts": "123"}]})
    quote = ticker.quotes()["btc"]
    assert quote["change"] == -5
    assert quote["changePercent"] == pytest.approx(-5)
    assert quote["event_at_ms"] == 123


@pytest.mark.parametrize("price", ["NaN", "Infinity", "0", "-1", "oops"])
def test_bad_ticks_never_overwrite_valid_quote(price):
    ticker = feed()
    ticker._parse({"s": "BTCUSDT", "c": "100", "o": "90"})
    ticker._parse({"s": "BTCUSDT", "c": price, "o": "90"})
    assert ticker.quotes()["btc"]["price"] == 100


def test_malformed_and_overflow_ticks_are_ignored():
    ticker = feed()
    ticker._parse({"data": []})
    ticker._parse({"s": "BTCUSDT", "c": "1e308", "o": "1e-300"})
    assert ticker.quotes() == {}


def test_delayed_exchange_event_cannot_be_marked_fresh_on_arrival(monkeypatch):
    monkeypatch.setattr(time, "time", lambda: 30)
    ticker = feed()
    ticker._parse({"s": "BTCUSDT", "c": "100", "o": "90", "E": 1000})
    assert ticker.quotes()["btc"]["stale"]
    ticker._parse({"s": "BTCUSDT", "c": "105", "o": "90", "E": 29000})
    assert not ticker.quotes()["btc"]["stale"]


def test_future_timestamp_cannot_freeze_subsequent_valid_ticks(monkeypatch):
    monkeypatch.setattr(time, "time", lambda: 30)
    ticker = feed()
    ticker._parse({"s": "BTCUSDT", "c": "100", "o": "90", "E": 29000})
    ticker._parse({"s": "BTCUSDT", "c": "999", "o": "90", "E": 999999999})
    assert ticker.quotes()["btc"]["price"] == 100
    ticker._parse({"s": "BTCUSDT", "c": "105", "o": "90", "E": 30000})
    assert ticker.quotes()["btc"]["price"] == 105


def test_quote_expiry_uses_exchange_time_as_well_as_receive_time(monkeypatch):
    monkeypatch.setattr(time, "time", lambda: 30)
    class Client:
        def mget(self, keys):
            return [json.dumps({"asset_id": 1, "price": 100, "received_at_ms": 29000,
                                "event_at_ms": 1000, "source": "public_websocket"})]
    result = QuoteSnapshotStore(Client()).read([{"asset_id": 1}])
    assert result[0]["stale"] and result[0]["age_ms"] == 29000


def test_fast_quote_is_published_without_waiting_for_slow_source(monkeypatch):
    rows = {"btc": {"asset_id": 1, "market": "Crypto", "symbol": "BTC/USDT"},
            "stock": {"asset_id": 2, "market": "USStock", "symbol": "AAPL"}}
    written = []
    class Store:
        def active(self): return rows
        def write(self, key, quote): written.append((key, quote))
    collector = WatchlistQuoteCollector(store=Store())
    monkeypatch.setattr(collector, "_reconcile_feeds", lambda active: None)
    completed, slow = Future(), Future()
    completed.set_result(({}, {"asset_id": 1, "price": 100, "received_at_ms": 1000}))
    collector._pending = {"btc": ("Crypto", completed), "stock": ("other", slow)}
    collector.tick()
    assert written == [("btc", {"asset_id": 1, "price": 100, "received_at_ms": 1000})]
    assert not slow.done()


@pytest.mark.parametrize("invalid", [{"price": float("inf")}, {"price": 100, "changePercent": float("nan")}])
def test_invalid_rest_quote_does_not_block_other_asset_publication(monkeypatch, invalid):
    rows = {key: {"asset_id": index, "market": "USStock", "symbol": key}
            for index, key in enumerate(("bad", "good"), 1)}
    written = []
    class Store:
        def active(self): return rows
        def write(self, key, quote):
            json.dumps(quote, allow_nan=False)
            written.append(key)
    collector = WatchlistQuoteCollector(store=Store())
    monkeypatch.setattr(collector, "_reconcile_feeds", lambda active: None)
    for key, quote in (("bad", invalid), ("good", {"price": 110})):
        future = Future()
        future.set_result(({}, quote))
        collector._pending[key] = ("other", future)
    collector.tick()
    assert written == ["good"]
    assert "bad" not in collector._quotes


def test_delayed_rest_and_stream_cannot_reverse_newer_market_events(monkeypatch):
    collector = WatchlistQuoteCollector(store=object())
    monkeypatch.setattr(time, "time", lambda: 30)
    latest = {"price": 102, "received_at_ms": 26000, "event_at_ms": 25000, "source": "public_websocket"}
    collector._record("btc", latest)
    collector._record("btc", {"price": 98, "received_at_ms": 26500})
    assert collector._quotes["btc"] == latest
    collector._record("btc", {"price": 100, "received_at_ms": 27000, "event_at_ms": 23000})
    collector._record("btc", {"price": 99, "received_at_ms": 28000, "event_at_ms": 90000})
    assert collector._quotes["btc"] == latest
    collector._record("btc", {"price": 103, "received_at_ms": 29000, "event_at_ms": 28000})
    collector._record("btc", latest)
    assert collector._quotes["btc"]["price"] == 103


def test_isolated_invalid_snapshot_does_not_drop_other_assets(monkeypatch):
    class Client:
        def mget(self, keys):
            return ["{", "[]", '{"price":1,"received_at_ms":"bad"}', '{"price":NaN}',
                    '{"price":1,"source":NaN}', '{"price":1,"changePercent":Infinity}',
                    b'{"price":120,"received_at_ms":24000}']

    monkeypatch.setattr(time, "time", lambda: 30)
    rows = [{"asset_id": i, "market": "USStock", "symbol": str(i)} for i in range(7)]
    assert QuoteSnapshotStore(Client()).read(rows) == [
        {"price": 120, "received_at_ms": 24000, "age_ms": 6000, "stale": False}
    ]


def test_shared_snapshot_marks_old_quotes_stale_and_reads_only_requested_assets(monkeypatch):
    requested = []
    class Client:
        def mget(self, keys):
            requested.extend(keys)
            return [json.dumps({"asset_id": 1, "price": 100, "received_at_ms": 1000})]
    monkeypatch.setattr(time, "time", lambda: 30)
    store = QuoteSnapshotStore(Client())
    rows = [{"asset_id": 1, "market": "Crypto", "symbol": "BTC/USDT"}]
    result = store.read(rows)
    assert len(requested) == 1
    assert result[0]["stale"] and result[0]["age_ms"] == 29000


def test_stream_sends_initial_snapshot_then_only_changes():
    class Store:
        def touch(self, rows): pass
        def read(self, rows): return [{"asset_id": 1, "price": 100}]
    stream = stream_watchlist_quotes([], Store(), lifetime=1)
    assert next(stream).startswith('event: snapshot\n')
    assert next(stream) == ': heartbeat\n\n'
    stream.close()


def test_watchlist_stream_requires_login():
    from flask import Flask
    from app.routes.market import market_blp
    app = Flask(__name__)
    app.register_blueprint(market_blp, url_prefix='/api/market')
    assert app.test_client().get('/api/market/watchlist/stream').status_code == 401


@pytest.fixture
def authenticated_stream(monkeypatch):
    from flask import Flask
    from app.routes import market
    from app.utils import auth
    from app.services.market import quote_stream
    import threading

    app = Flask(__name__)
    app.register_blueprint(market.market_blp, url_prefix='/api/market')
    monkeypatch.setattr(auth, "verify_token", lambda token: {
        "user_id": int(token), "_verified_username": "test", "_verified_user_role": "user",
    })
    monkeypatch.setattr(market, "get_user_watchlist_pairs", lambda user: [{"asset_id": user}])
    monkeypatch.setattr(quote_stream, "_stream_slots", threading.BoundedSemaphore(1))
    calls = []
    class Store:
        def touch(self, rows): calls.append(("touch", rows))
        def acquire_stream(self, user): return ("lease", user)
        def release_stream(self, lease): calls.append(("release", lease))
        def read(self, rows): return [{"asset_id": row["asset_id"], "price": 100} for row in rows]
    monkeypatch.setattr(quote_stream, "QuoteSnapshotStore", Store)
    return app.test_client(), quote_stream, calls


def test_authenticated_snapshot_is_scoped_and_reserved_slots_do_not_block_commands(authenticated_stream):
    client, module, calls = authenticated_stream
    first = client.get('/api/market/watchlist/stream', headers={"Authorization": "Bearer 1"})
    assert first.status_code == 200
    assert first.headers["X-Quote-Reconnect-Ms"] == "500"
    started = time.monotonic()
    second = client.get('/api/market/watchlist/stream?user_id=1&asset_id=1', headers={"Authorization": "Bearer 2"})
    assert json.loads(second.data.decode().split('data: ')[1]) == [{"asset_id": 2, "price": 100}]
    assert second.headers["X-Quote-Reconnect-Ms"] == "1000"
    assert time.monotonic() - started < 1
    first.close()
    assert ("release", ("lease", 1)) in calls
    assert module.acquire_stream_slot()
    module.release_stream_slot()


def test_redis_outage_releases_local_slot_and_returns_fallback_status(authenticated_stream, monkeypatch):
    client, module, _ = authenticated_stream
    def unavailable(self, rows): raise ConnectionError("offline")
    monkeypatch.setattr(module.QuoteSnapshotStore, "touch", unavailable)
    assert client.get('/api/market/watchlist/stream', headers={"Authorization": "Bearer 1"}).status_code == 503
    assert module.acquire_stream_slot()
    module.release_stream_slot()


def test_disconnect_before_first_frame_releases_capacity_once(authenticated_stream):
    client, module, calls = authenticated_stream
    from app.routes.market import stream_watchlist_prices
    with client.application.test_request_context(headers={"Authorization": "Bearer 1"}):
        response = stream_watchlist_prices()
        response.close()
        response.close()
    assert calls.count(("release", ("lease", 1))) == 1
    assert module.acquire_stream_slot()
    module.release_stream_slot()

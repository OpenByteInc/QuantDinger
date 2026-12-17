import time
from unittest.mock import Mock

import pytest

from app.services.market import entitlements, forthright_stream as stream
from app.services.market.forthright_feed import ForthrightFeed, order_book
from app.services.market.forthright_wire import QuoteError, QuoteWire, Subscriptions, _HEADER, pb


def snapshot(code="00700", value=31220, clock=100000):
    packet = pb("Snap", key=pb("Key", code=code, marketid=102, precise=2))
    packet.hq.date, packet.hq.time, packet.hq.newprice = 20250401, clock, value
    packet.hq.book.buy.add(price=value, volume=100)
    packet.hq.book.sell.add(price=value + 1, volume=200)
    return packet


def subscription():
    wire = QuoteWire(Mock(), 0)
    wire._receive = Mock()
    sub = Subscriptions(wire)
    sub.send({"HKStock|00700": (201, pb("Req", key=pb("Key", marketid=102, code="00700"),
                                         pushflag=True, level=1))})
    return sub


def test_push_updates_keep_levels_ordered_without_appending_deleted_levels():
    sub = subscription()
    delta = pb("Snap")
    delta.hq.time = 100001
    delta.hq.book.buy.add(price=31210, volume=500)
    sub.wire._receive.side_effect = [
        (1, 201, 0, snapshot().SerializeToString()),
        (1, 201, 4, delta.SerializeToString()),
        (1, 201, 0, snapshot(clock=95959).SerializeToString()),
        (1, 201, 0, snapshot(code="09988").SerializeToString()),
    ]
    assert sub.receive()[1].hq.book.sell
    _, merged = sub.receive()
    assert merged.hq.newprice == 31220
    assert [entry.volume for entry in merged.hq.book.buy] == [500]
    assert not merged.hq.book.sell
    assert not sub.receive()
    with pytest.raises(QuoteError):
        sub.receive()


def test_heartbeat_does_not_consume_data_and_retirement_reuses_original_id():
    sub = subscription()
    request = sub.wire.sock.sendall.call_args.args[0]
    sub.maintain(sub.beat_at)
    sub.wire._receive.side_effect = [
        (1, 201, 8, pb("Snap", key=snapshot().key).SerializeToString()),
        (2, 91, 0, b""),
        (1, 201, 0, pb("Snap", hq=snapshot().hq).SerializeToString()),
        (1, 201, 0, snapshot().SerializeToString()),
    ]
    assert sub.receive() is None
    assert sub.receive() is None and sub.heartbeat is None
    assert sub.receive()[1].hq.newprice == 31220
    sub.cancel(set())
    retired = sub.wire.sock.sendall.call_args.args[0]
    fields = list(_HEADER.unpack(request[:_HEADER.size]))
    fields[4] = 32
    assert retired == _HEADER.pack(*fields) + request[_HEADER.size:]
    assert not sub.receive()
    assert not sub.latest and not sub.active and not sub.pending


def test_timeout_reset_and_rate_limit_force_new_session():
    sub = subscription()
    sub.pending.clear()
    sub.maintain(sub.beat_at)
    with pytest.raises(TimeoutError):
        sub.maintain(sub.beat_at)
    sub.wire._receive.return_value = (1, 99, 1, pb("Err", code=1001).SerializeToString())
    with pytest.raises(QuoteError) as limited:
        sub.receive()
    assert limited.value.code == 1001
    wire = QuoteWire(Mock(), 0)
    wire._read = Mock(return_value=_HEADER.pack(0, 0, 95, 100, 0, 0, 0, 0, 0))
    with pytest.raises(QuoteError):
        wire._receive()


def cache(monkeypatch, token=b"current", age=0, code="00700"):
    client = Mock()
    received = int(time.time() * 1000) - age
    raw = b"|".join([token, str(received).encode(), snapshot(code=code).SerializeToString()])
    pipe = client.pipeline.return_value
    pipe.execute.return_value = [[b"current", raw]]
    monkeypatch.setattr(stream, "_redis", lambda: client)
    return pipe, received


def linked():
    return entitlements.Binding("fd:private:", ("test", 1234), "secret", 7, 123)


def test_quotes_and_selected_depth_share_one_stream_preserving_event_and_receive_time(monkeypatch):
    pipe, received = cache(monkeypatch, age=1200)
    monkeypatch.setattr(entitlements, "_bindings", lambda uid: {("securities", 123): linked()})
    feed = ForthrightFeed(linked(), "HKStock", Mock())
    feed.connection = Mock()
    quotes = feed.get_tickers(["700", "00700.HK"])
    with entitlements.market_owner(7):
        book = order_book("HKStock", "00700.HK", 123)
    assert book["streaming"] and book["stale"] and book["bids"][0][0] == quotes["700"]["last"]
    assert book["timestamp"] == quotes["00700.HK"]["timestamp"]
    assert book["received_at_ms"] == received == quotes["700"]["received_at_ms"]
    assert len(pipe.mget.call_args.args[0]) == 2
    assert "secret" not in str(pipe.mock_calls)
    feed.connection.connect.assert_not_called()
    feed.fallback.assert_not_called()


@pytest.mark.parametrize("kwargs", [{"age": 16000}, {"token": b"old"}, {"code": "09988"}])
def test_mismatched_or_expired_snapshot_does_not_cross_epochs_or_symbols(monkeypatch, kwargs):
    cache(monkeypatch, **kwargs)
    assert not stream.read(linked(), "HKStock", ["00700"])


def test_large_screens_read_existing_symbols_without_displacing_interactive_demand(monkeypatch):
    pipe, _ = cache(monkeypatch)
    assert stream.read(linked(), "HKStock", ["00700"] + [str(x) for x in range(1, 700)])
    pipe.zadd.assert_not_called()
    pipe.execute.side_effect = ConnectionError
    assert not stream.read(linked(), "HKStock", ["00700"])


def test_recheck_binding_stops_stream_after_credential_replacement(monkeypatch):
    cache(monkeypatch)
    new = entitlements.Binding("fd:changed:", ("test", 1234), "secret", 7, 123)
    lookup = Mock(side_effect=[{"securities": linked()}, {"securities": new}])
    monkeypatch.setattr(entitlements, "_bindings", lookup)
    consumer = stream.AccountStream("7|123|fd:private:")
    assert consumer._authorized() == linked()
    consumer.check_at = 0
    assert consumer._authorized() is None

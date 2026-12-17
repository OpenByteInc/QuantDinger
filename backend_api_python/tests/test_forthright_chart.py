import asyncio
import json
import time
from unittest.mock import AsyncMock, Mock

from aiohttp import web, WSMsgType
from aiohttp.test_utils import TestClient, TestServer

from app.services.market import entitlements, forthright_stream as stream
from app.services.market.chart_relay import ChartRelay, fresh_payload
from app.services.market.forthright_wire import QuoteWire, Subscriptions, pb


def bar(close=1498550, stamp=2612171109, volume=113932):
    packet = pb("Bars", key=pb("Key", code="SPCX", marketid=106, precise=4), period=0)
    packet.data.add(time=stamp, open=1499700, high=1499700, low=1498100, close=close, volume=volume)
    return packet


def test_701_replaces_volume_and_rejects_mismatched_or_rewound_frames():
    wire = QuoteWire(Mock(), 0)
    sub = Subscriptions(wire)
    sub.send({"bar|0|USStock|SPCX": (701, pb("Reg", key=bar().key, period=0, num=2))})
    wrong = bar()
    wrong.period = 4
    wire._receive = Mock(side_effect=[
        (1, 701, 0, bar().SerializeToString()),
        (1, 701, 4, bar(1498599, volume=114000).SerializeToString()),
        (1, 701, 4, bar(stamp=2612171108).SerializeToString()),
        (1, 701, 4, wrong.SerializeToString()),
    ])
    first = json.loads(stream._encode_chart(sub.receive()[1]))
    last = json.loads(stream._encode_chart(sub.receive()[1]))
    assert first["timestamp"] == last["timestamp"] and first["close"] == 149.855
    assert last["volume"] == 114000 and last["close"] == 149.8599 and last["precision"] == 4
    assert sub.receive() is None
    assert sub.receive() is None
    assert stream._encode_chart(bar(close=0)) is None


def test_authorized_symbol_demand_reuses_socket_and_market_specific_period(monkeypatch):
    client = Mock()
    monkeypatch.setattr(stream, "_redis", lambda: client)
    binding = entitlements.Binding("fd:private:", ("test", 1), "private-credential", 7, 11)
    monkeypatch.setattr(entitlements, "binding", lambda m: binding if m == "HKStock" else None)
    assert stream.chart_ticket("USStock", "SPCX", "1m") is None
    assert stream.chart_ticket("HKStock", "700", "1s") is None
    assert stream.chart_ticket("HKStock", "700|evil", "1m") is None
    ticket = stream.chart_ticket("HKStock", "700.HK", "1H")
    pipe = client.pipeline.return_value
    assert len(ticket) == 43 and "private-credential" not in repr(pipe.mock_calls)
    assert pipe.set.call_args.args[0].endswith(ticket)
    assert json.loads(pipe.set.call_args.args[1])[1].endswith("fd:private:bar|4|HKStock|00700")
    account = stream.AccountStream("7|11|fd:private:")
    sub = Subscriptions(QuoteWire(Mock(), 0))
    wanted = {"HKStock|00700", "bar|4|HKStock|00700", "bar|0|HKStock|00700"}
    account._update(sub, wanted, None)
    account._update(sub, wanted, None)
    assert sorted(entry[1] for entry in sub.active.values()) == [201, 701, 701]
    assert sorted(req.period for _, mid, req in sub.active.values() if mid == 701) == [0, 4]
    assert sub.wire.sock.sendall.call_count == 1
    account._update(sub, {"HKStock|00700"}, None)
    assert len(sub.active) == 1


def test_websocket_ticket_is_single_use_and_cannot_switch_account():
    async def run():
        cache = AsyncMock()
        cache.getdel.side_effect = [b'["A:live","A:bar"]', None, b'["B:live","B:bar"]']
        relay = ChartRelay(cache)
        app = web.Application()
        app.router.add_get("/ws", relay.connect)
        async with TestClient(TestServer(app)) as client:
            ws = await client.ws_connect("/ws")
            await ws.send_str("A" * 43)
            for _ in range(100):
                if relay.listeners:
                    break
                await asyncio.sleep(0.005)
            token = str(int(time.time()*1000)).encode()
            cache.mget.return_value = [b"gen", b"gen|" + token + b'|{"close":1}']
            await relay.distribute()
            assert await ws.receive_json(timeout=1) == {"close": 1}
            replay = await client.ws_connect("/ws")
            await replay.send_str("A" * 43)
            assert (await replay.receive(timeout=1)).type == WSMsgType.CLOSE
            await ws.send_str("B" * 43)
            assert (await ws.receive(timeout=1)).type == WSMsgType.CLOSE
        assert not relay.listeners and relay.connections == 0
    asyncio.run(run())


def test_heartbeat_cannot_extend_authorization_without_ticket(monkeypatch):
    from app.services.market import chart_relay

    async def run():
        cache = AsyncMock()
        cache.getdel.return_value = b'["A:live","A:bar"]'
        relay = ChartRelay(cache)
        app = web.Application()
        app.router.add_get("/ws", relay.connect)
        async with TestClient(TestServer(app)) as client:
            ws = await client.ws_connect("/ws")
            await ws.send_str("A" * 43)
            for _ in range(100):
                if relay.listeners:
                    break
                await asyncio.sleep(0.005)
            assert relay.listeners
            for _ in range(25):
                await ws.ping()
                try:
                    frame = await ws.receive(timeout=0.025)
                except asyncio.TimeoutError:
                    continue
                assert frame.type == WSMsgType.CLOSE and frame.data == 1008
                break
            else:
                raise AssertionError("heartbeat extended expired chart authorization")
        assert not relay.listeners and relay.connections == 0

    monkeypatch.setattr(chart_relay, "_RENEW_SECONDS", 0.2)
    asyncio.run(run())


def test_stale_or_disconnected_bars_are_not_forwarded():
    assert fresh_payload(b"current", b"previous|1000|{}", 1001) is None
    assert fresh_payload(None, b"current|1000|{}", 1001) is None
    assert fresh_payload(b"current", b"current|1000|{}", 16000) is None
    assert fresh_payload(b"current", b"current|1000|{}", 1100) == b"{}"

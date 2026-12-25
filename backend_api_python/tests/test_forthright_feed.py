import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import pytest
from flask import Flask, g

from app.services.market import entitlements as access
from app.services.market import forthright_feed as feed
from app.services.market.forthright_wire import QuoteError, QuoteWire, _HEADER, pb
from app.services.market_data_service import market_data
from app.utils.request_guard import guarded_cached


def link(uid):
    return access.Binding(f"fd:{uid}:", ("test", 1234), "secret")


def test_entitlement_stays_in_one_job_and_cannot_be_selected_by_url(monkeypatch):
    calls = []

    def lookup(uid):
        calls.append(uid)
        return {"securities": link(uid)} if uid in (1, 2) else {}

    monkeypatch.setattr(access, "_bindings", lookup)
    app = Flask("feed")
    with app.test_request_context("/?user_id=1&credential_id=1"):
        assert access.binding("USStock") is None
    with app.test_request_context("/?user_id=2"):
        g.user_id = 1
        assert "secret" not in repr(access.binding("HKStock"))
        assert not access.binding("Crypto")
        assert not access.binding("Futures")
        with ThreadPoolExecutor(8) as pool:
            jobs = [access.submit_market(pool, market_data.prefix, "CNStock") for _ in range(32)]
            assert {task.result() for task in jobs} == {"fd:1:"}
            assert pool.submit(access.binding, "CNStock").result() is None
        assert calls == [1]
        with access.market_owner(2):
            assert market_data.prefix("USStock") == "fd:2:"
        assert market_data.prefix("USStock") == "fd:1:"
    with access.market_owner(3):
        assert market_data.resolve("USStock", "", "", lambda route: "native") == "native"
    assert not access.binding("USStock")


def test_public_chart_only_honors_verified_identity_and_never_shares_private_response(monkeypatch):
    from app.utils import auth
    app = Flask("chart")
    monkeypatch.setattr(access, "_bindings", lambda uid: {"securities": link(uid)})
    claims = {"user_id": 7, "_verified_user_role": "user"}
    monkeypatch.setattr(auth, "verify_token", lambda token: claims if token == "valid" else {"user_id": 7})

    @app.get("/chart")
    def chart():
        return market_data.prefix("USStock")

    with app.test_client() as client:
        public = client.get("/chart?user_id=7")
        assert public.data == b"" and "Authorization" in public.vary
        assert client.get("/chart", headers={"Authorization": "Bearer bad"}).data == b""
        private = client.get("/chart", headers={"Authorization": "Bearer valid"})
        assert private.data == b"fd:7:" and "Authorization" in private.vary
        assert private.cache_control.private and private.cache_control.no_store
        assert client.get("/chart").data == b""


@pytest.mark.parametrize("path", ["indicator_kline", "watchlist_prices", "single_quote_fetch"])
def test_guard_threads_keep_private_feed_and_do_not_leak(monkeypatch, path):
    monkeypatch.setattr(access, "_bindings", lambda uid: {"futures": link(uid)})
    for uid in (4, None, 7):
        with access.market_owner(uid):
            assert guarded_cached(uuid4().hex, lambda: market_data.prefix("Futures"),
                                  ttl_sec=1, namespace=path) == (f"fd:{uid}:" if uid else "")


def test_735_quotes_use_one_connection_bounded_pipelines_and_one_fallback():
    provider = feed.ForthrightFeed(link(12), "HKStock", Mock())
    symbols = [str(i).zfill(5) for i in range(1, 736)]
    sizes = []

    def batch(requests):
        sizes.append(len(requests))
        return {s: pb("Snap", key=pb("Key", marketid=102, code=s, precise=2),
                      hq=pb("HQ", date=20251215, time=160000, newprice=12345, yclose=12000))
                for s in requests if s not in ("00010", "00012")}

    wire = SimpleNamespace(batch=batch)
    provider.connection = Mock()
    provider.connection.connect.return_value = nullcontext(wire)
    provider.fallback.return_value.get_tickers.return_value = {
        "00010": {"last": 4}, "00001": {"last": 1}
    }
    result = provider.get_tickers(symbols)
    assert len(result) == 734
    assert result["00001"]["last"] == 123.45
    assert result["00010"]["last"] == 4
    provider.connection.connect.assert_called_once()
    provider.fallback.return_value.get_tickers.assert_called_once_with(["00010", "00012"])
    assert sizes == [32] * 22 + [31]


def test_partial_snapshot_survives_bad_instrument_and_unreachable_secondary():
    provider = feed.ForthrightFeed(link(19), "HKStock", Mock(side_effect=TimeoutError()))
    wire = Mock()
    wire.batch.return_value = {
        s: pb("Snap", key=pb("Key", marketid=102, code=s, precise=2),
              hq=pb("HQ", date=date, time=160000, newprice=12345, yclose=12000))
        for s, date in [("00001", 20259999), ("00002", 20251215)]
    }
    provider.connection = Mock()
    provider.connection.connect.return_value = nullcontext(wire)
    assert list(provider.get_tickers(["00001", "00002"])) == ["00002"]


def test_protocol_demux_consumes_fragments_and_unsubscribes():
    wire = QuoteWire(Mock(), time.monotonic() + 3)
    body = pb("Snap", key=pb("Key", code="00700", marketid=102)).SerializeToString()
    wire._receive = Mock(side_effect=[
        (2, 99, 0, pb("Err", code=7, message="sensitive").SerializeToString()),
        (1, 201, 8, body), (1, 201, 0, pb("Snap", hq=pb("HQ", newprice=123)).SerializeToString()),
    ])
    result = wire.batch({"HK": (201, pb("Req")), "other": (201, pb("Req"))})
    assert list(result) == ["HK"]
    assert result["HK"].hq.newprice == 123
    assert result["HK"].key.code == "00700"
    assert wire.sock.sendall.call_count == 2
    assert _HEADER.unpack_from(wire.sock.sendall.call_args.args[0])[4] == 32


def test_wire_limits_invalid_data_and_does_not_report_token():
    sock = Mock()
    sock.recv.return_value = _HEADER.pack(9000000, 1, 100, 100, 0, 0, 0, 0, 0)
    wire = QuoteWire(sock, time.monotonic() + 1)
    with pytest.raises(QuoteError):
        wire._receive()
    wire._receive = Mock(return_value=(1, 99, 0, pb("Err", code=1001, message="secret").SerializeToString()))
    with pytest.raises(QuoteError, match="1001") as error:
        wire.authenticate("app", "secret")
    assert "secret" not in str(error.value)


@pytest.mark.parametrize("day,hour", [(20251128, 18), (20250707, 20), (20251215, 21)])
def test_regular_us_marks_use_actual_session_close_not_postmarket(day, hour):
    key = pb("Key", marketid=106, code="AAPL", precise=2)
    packet = pb("USnap", key=key, hq=pb("Combo", today=pb(
        "US", date=day, time=195959, session=3, newprice=10900, yclose=10400, post=10800)))
    regular = feed._ticker(packet, key, "AAPL", regular=True)
    extended = feed._ticker(packet, key, "AAPL")
    assert regular["last"] == 109
    assert datetime.fromtimestamp(regular["timestamp"], timezone.utc).hour == hour
    assert extended["last"] == 108 and extended["previousClose"] == 109
    assert extended["timestamp"] > regular["timestamp"]


def test_candles_keep_exchange_wall_time_and_validate_identity():
    key = pb("Key", marketid=106, code="AAPL", precise=2)
    data = [pb("Bar", time=t, open=101, close=102, high=104, low=99)
            for t in (2512150935, 2507070935, 2512150935, 2512140935)]
    packet = pb("Bars", key=key, period=1, data=data)
    bars = feed._bars(packet, key, 1)
    assert [datetime.fromtimestamp(r["time"], timezone.utc).strftime("%H:%M") for r in bars] == ["13:30", "14:30"]
    assert bars[0]["close"] == 1.02
    with pytest.raises(QuoteError):
        feed._bars(packet, pb("Key", marketid=106, code="AMD"), 1)
    with pytest.raises(QuoteError):
        feed._bars(packet, key, 6)


@pytest.mark.parametrize("label,period,expected", [
    (2612211600, 4, "2026-12-21T20:30:00+00:00"),
    (2607061600, 4, "2026-07-06T19:30:00+00:00"),
    (2611271300, 4, "2026-11-27T17:30:00+00:00"),
    (2612211600, 12, "2026-12-21T18:30:00+00:00"),
    (2612211600, 3, "2026-12-21T20:30:00+00:00"),
    (2612211530, 4, "2026-12-21T19:30:00+00:00"),
])
def test_us_intraday_tail_uses_exchange_open_grid(label, period, expected):
    stamp = feed._bar_time(label, period, True)
    assert datetime.fromtimestamp(stamp, timezone.utc).isoformat() == expected


def test_previous_close_is_current_during_first_us_hour():
    import pandas as pd
    from app.services.strategy_runtime.candle_readiness import frame_is_current

    key = pb("Key", marketid=106, code="INTC", precise=2)
    bars = feed._bars(pb("Bars", key=key, period=4, data=[
        pb("Bar", time=t, open=101, close=102, high=104, low=99)
        for t in (2612211530, 2612211600)]), key, 4)
    frame = pd.DataFrame(bars, index=pd.to_datetime([r["time"] for r in bars], unit="s"))
    member = {"market": "USStock", "symbol": "INTC"}
    assert frame_is_current(frame, member, "1h", pd.Timestamp("2026-12-22T14:49:57Z"))
    assert not frame_is_current(frame.iloc[:-1], member, "1h", pd.Timestamp("2026-12-22T14:49:57Z"))
    assert not frame_is_current(frame, member, "1h", pd.Timestamp("2026-12-22T15:30:03Z"))


def test_no_unbound_access_even_for_detail_queries():
    with access.market_owner(None):
        with pytest.raises(ValueError, match="quoteDenied"):
            feed.market_detail({"market_id": 102, "symbol": "00700", "kind": "ticks"})
        with pytest.raises(ValueError, match="unsupportedMarket"):
            feed.market_detail({"market_id": 999, "symbol": "00700", "kind": "ticks"})


def test_expired_contract_never_uses_latest_or_a_different_month(monkeypatch):
    from app.services.market import dated_futures
    from app.services.market.quotes import get_single_price
    from app.services.kline import KlineService
    monkeypatch.setattr(access, "_bindings", lambda uid: {"futures": link(uid)})
    monkeypatch.setattr(dated_futures, "_last_trade_dates", lambda: {"6AZ19": "20191201"})
    with access.market_owner(7):
        assert get_single_price("Futures", "6AZ19")["stale"]
        assert KlineService().get_realtime_price("Futures", "6AZ19")["source"] == "expired"
        provider = feed.ForthrightFeed(link(7), "Futures", lambda: pytest.fail("no substitution"))
        assert provider.get_tickers(["6AZ19"]) == {}


@pytest.mark.parametrize("code,market_id", [
    ("6AZ26", 128), ("MYMH27", 105), ("YMZ26", 105), ("GCG27", 103),
    ("MCAF7", 125), ("HSIZ6", 120), ("CLF27", 111), ("GFF27", 127), ("ZCH27", 129),
])
def test_gateway_contract_dictionary(code, market_id):
    assert feed._future_markets(code) == (market_id,)
    assert feed._future_markets("ES") == ()


def test_depth_uses_current_us_session_and_ignores_zero_padding():
    key = pb("Key", marketid=106, code="NVDA", precise=4)
    packet = pb("USnap", key=key)
    today = packet.hq.today
    today.date, today.time = 20261217, 100000
    today.book.buy.add(price=1336700, volume=492)
    today.book.buy.add(price=0, volume=0)
    today.book.sell.add(price=1336900, volume=88)
    today.book.sell.add(price=1400000, volume=0)
    today.before.buy.add(price=1320000, volume=20)
    today.after.sell.add(price=1350000, volume=8)
    regular = feed._book_snapshot(packet, key)
    assert regular["bids"] == [[133.67, 492]] and regular["asks"] == [[133.69, 88]]
    assert regular["timestamp"] == datetime(2026, 12, 17, 15, tzinfo=timezone.utc).timestamp()
    today.session = 1
    assert feed._book_snapshot(packet, key)["bids"] == [[132, 20]]
    assert not feed._book_snapshot(packet, key)["asks"]
    today.session = 3
    assert feed._book_snapshot(packet, key)["asks"] == [[135, 8]]
    assert not feed._book_snapshot(packet, key)["bids"]
    today.ClearField("after")
    assert not feed._book_snapshot(packet, key)["asks"]


def test_depth_is_best_first_and_does_not_scale_share_count_by_board_lot():
    key = pb("Key", marketid=102, code="00700", precise=3, unit=100)
    packet = pb("Snap", key=key)
    packet.hq.date, packet.hq.time = 20210104, 161000
    for i in range(7):
        packet.hq.book.buy.add(price=341400 + i * 100, volume=29100)
        packet.hq.book.sell.add(price=342800 - i * 100, volume=96400)
    result = feed._book_snapshot(packet, key)
    assert result["bids"][0] == [342, 29100] and result["asks"][0] == [342.2, 96400]
    assert len(result["asks"]) == len(result["bids"]) == 5
    assert result["stale"]
    with pytest.raises(QuoteError):
        feed._book_snapshot(packet, pb("Key", marketid=102, code="00001"))


def test_depth_requires_own_credential_and_market_never_uses_default_or_public(monkeypatch):
    other = link(2)
    monkeypatch.setattr(access, "_bindings", lambda uid: {
        "securities": link(1), ("securities", 21): other,
    } if uid == 1 else {})
    conn = Mock()
    wire = Mock()
    wire.query.return_value = pb("Snap", key=pb("Key", marketid=102, code="00700", precise=3))
    conn.connect.return_value = nullcontext(wire)
    sessions = Mock(return_value=conn)
    monkeypatch.setattr(feed, "session", sessions)
    for uid, cid, market in ((None, 21, "HKStock"), (1, 22, "HKStock"), (1, None, "HKStock"),
                             (1, 21, "Futures"), (3, 21, "HKStock"), (1, 21, "Crypto")):
        with access.market_owner(uid), pytest.raises(ValueError):
            feed.order_book(market, "00700.HK", cid)
    sessions.assert_not_called()
    with access.market_owner(1):
        assert feed.order_book("HKStock", "00700.HK", 21)["bids"] == []
        sessions.assert_called_once_with(other.prefix)
        conn.connect.assert_called_once_with(other)
        assert wire.query.call_args.args[1].level == 1
        assert market_data.prefix("HKStock") == "fd:1:"
    with access.market_owner(3):
        assert market_data.prefix("HKStock") == ""
        assert market_data.resolve("HKStock", "", "", lambda route: "public") == "public"
    sessions.assert_called_once()

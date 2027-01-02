"""Exercise strategy quote routing with fixed clocks and isolated transports."""
from contextlib import nullcontext
from datetime import datetime, timedelta
from unittest.mock import Mock

import pytest

from app.data_sources import DataSourceFactory
from app.services.alpaca_trading import market_quotes as alpaca
from app.services.market import entitlements, execution_quotes as routing, forthright_feed as fd
from app.services.market.forthright_wire import pb
from app.services.strategy_runtime.price_freshness import filter_execution_prices
from app.services.trading_executor import TradingExecutor

NOW = datetime.fromisoformat("2027-01-01T01:37:19+08:00")
NAMES = ["AMZN", "META", "RTX", "V", "BRK.B"]
ALPACA = dict(exchange_id="alpaca", credential_id=3, api_key="paper-test", secret_key="dummy")
FD = dict(exchange_id="forthright", credential_id=8)


def quote(symbol, age=10, **extra):
    return dict(symbol=symbol, last=120., quote_time=NOW.timestamp() - age, quote_source="test", **extra)


def packet(symbol, old=False, previous=False):
    key = pb("Key", marketid=106, code=symbol, precise=2)
    stale = pb("US", date=20261230, time=160000, newprice=10000)
    today = pb("US", date=20261231, time=123710, newprice=10200)
    combo = pb("Combo", today=stale if old else today)
    if previous:
        combo = pb("Combo", today=pb("US", date=20261231), prev=[stale])
    return pb("USnap", key=key, hq=combo)


def price_batch(symbols, account, market="USStock"):
    members = [dict(key=f"{market}:{s}", market=market, symbol=s, market_type="spot") for s in symbols]
    quotes = {}
    with entitlements.market_owner(7):
        prices = TradingExecutor._execution_account_prices(members, account, {}, equity_quotes=quotes)
    result = filter_execution_prices(prices, quotes, now=routing._now(), execution_mode="live")
    return result, quotes


@pytest.fixture
def feeds(monkeypatch):
    monkeypatch.setenv("EQUITY_QUOTE_MAX_AGE_MINUTES", "30")
    monkeypatch.setattr(routing, "_now", lambda: NOW)
    monkeypatch.setattr(fd, "time", Mock(time=lambda: NOW.timestamp()))
    primary = entitlements.Binding("fd:default:", ("test", 1), "test", 7, 9)
    selected = entitlements.Binding("fd:selected:", ("test", 1), "test", 7, 8)
    bindings = Mock(return_value={"securities": primary, ("securities", 8): selected})
    monkeypatch.setattr(entitlements, "_bindings", bindings)
    wire = Mock()
    wire.batch.side_effect = lambda requests: {s: packet(s, old=True) for s in requests}
    conn = Mock()
    conn.connect.return_value = nullcontext(wire)
    conn.listings.return_value = dict.fromkeys(NAMES + ["COST", "EXC", "MDLZ", "PCAR"], 106)
    monkeypatch.setattr(fd, "session", lambda prefix: conn)
    shared = Mock(side_effect=lambda b, m, symbols: {
        s: (packet(s, previous=s != "BRK.B"), int(NOW.timestamp() * 1000)) for s in symbols
    })
    monkeypatch.setattr(fd, "shared_quotes", shared)
    backup = Mock()
    backup.get_tickers.side_effect = lambda symbols: {s: quote(s) for s in symbols}
    monkeypatch.setattr(DataSourceFactory, "_native_source", staticmethod(lambda route: backup))
    alpaca._budget.cache_clear()
    routing._single_reads.cache_clear()
    http = Mock(side_effect=TimeoutError())
    monkeypatch.setattr(alpaca, "public_get", http)
    yield Mock(bindings=bindings, wire=wire, conn=conn, shared=shared, http=http, backup=backup)
    alpaca._budget.cache_clear()
    routing._single_reads.cache_clear()


def trades(feeds, rows, status=200):
    feeds.http.side_effect = None
    feeds.http.return_value = Mock(status_code=status, json=lambda: {"trades": rows})


def trade(age=9):
    return {"p": 115.5, "t": (NOW - timedelta(seconds=age)).isoformat()}


def test_alpaca_bound_next_to_forthright_uses_one_own_trade_batch(feeds):
    trades(feeds, {s: trade() for s in NAMES})
    prices, quotes = price_batch(NAMES, ALPACA)
    assert len(prices) == 5 and set(prices.values()) == {115.5}
    assert {q["quote_source"] for q in quotes.values()} == {"alpaca"}
    feeds.bindings.assert_not_called()
    feeds.shared.assert_not_called()
    feeds.backup.get_tickers.assert_not_called()
    feeds.http.assert_called_once()
    args, kwargs = feeds.http.call_args
    assert args == ("https://data.alpaca.markets/v2/stocks/trades/latest",)
    assert kwargs["params"] == {"symbols": "AMZN,META,RTX,V,BRK.B"}
    assert kwargs["allow_redirects"] is False and kwargs["timeout"]
    assert kwargs["headers"]["APCA-API-KEY-ID"] == "paper-test"


def test_resolved_paper_account_only_dispatches_intents_with_valid_marks(feeds, monkeypatch):
    from types import SimpleNamespace

    from app.services import exchange_execution, trading_executor
    from app.services.strategy_runtime.quote_notices import quote_summary

    load = Mock(return_value=dict(exchange_id="alpaca", api_key="paper-key", secret_key="test", paper_trading=True))
    monkeypatch.setattr(exchange_execution, "_load_credential_config", load)
    strategy = dict(execution_mode="live", exchange_config={"credential_id": 3, "exchange_id": "forthright"})
    account, _, venue, credential = TradingExecutor._runtime_account(strategy, 7)
    load.assert_called_once_with(3, user_id=7)
    assert venue == "alpaca" and credential == 3
    trades(feeds, {"AMZN": trade(), "META": trade(74239)})
    feeds.backup.get_tickers.side_effect = lambda symbols: {"RTX": quote("RTX"), "META": quote("META", 74239)}
    prices, quotes = price_batch(["AMZN", "META", "RTX"], account)
    assert quote_summary(quotes, prices, quotes) == "priced=2/3, fallback=1"
    assert feeds.http.call_args.kwargs["headers"]["APCA-API-KEY-ID"] == "paper-key"
    feeds.shared.assert_not_called()
    intents = [SimpleNamespace(symbol=k, client_order_id=k) for k in quotes]
    context = Mock()
    log = Mock()
    monkeypatch.setattr(trading_executor, "append_strategy_log", log)
    allowed = trading_executor._filter_daily_intents(42, context, intents, prices=prices, ready=None)
    assert {item.symbol for item in allowed} == {"USStock:AMZN", "USStock:RTX"}
    assert context.update_order_statuses.call_args.args[0] == {
        "USStock:META": dict(client_order_id="USStock:META", status="rejected", reason="marketData.incomplete_market_data"),
    }
    log.assert_called_once_with(42, "warning", "Daily signal skipped 1 order intent(s) without fresh quotes: USStock:META")


def test_only_expired_shared_symbols_are_requeried_then_missing_subset_replaced(feeds):
    feeds.wire.batch.side_effect = lambda requests: {"META": packet("META"), "V": packet("V", old=True)}
    prices, quotes = price_batch(NAMES, FD)
    assert feeds.shared.call_args.args[0].credential_id == 8
    assert list(feeds.wire.batch.call_args.args[0]) == NAMES[:4]
    feeds.backup.get_tickers.assert_called_once_with(["AMZN", "RTX", "V"])
    assert prices == {"USStock:" + s: (102 if s in {"META", "BRK.B"} else 120) for s in NAMES}
    assert quotes["USStock:AMZN"]["fallback_from"] == "forthright"
    assert "fallback_from" not in quotes["USStock:BRK.B"]
    feeds.http.assert_not_called()


def test_whole_position_batch_stale_and_backup_down_keeps_broker_diagnostics(feeds):
    feeds.backup.get_tickers.side_effect = TimeoutError()
    prices, quotes = price_batch(["COST", "EXC", "MDLZ", "META", "PCAR"], FD)
    assert not prices and len(quotes) == 5
    assert all(q["stale"] and q["quote_source"] == "forthright"
               and NOW.timestamp() - q["quote_time"] == 74239 for q in quotes.values())
    feeds.wire.batch.assert_called_once()
    feeds.backup.get_tickers.assert_called_once()


def test_full_scan_recovers_only_usable_members_without_individual_requests(feeds):
    names = [f"S{i}" for i in range(99)]
    feeds.conn.listings.return_value = dict.fromkeys(names, 106)
    feeds.backup.get_tickers.side_effect = lambda names: {s: quote(s, 7 if s == "S55" else 74239) for s in names}
    prices, quotes = price_batch(names, FD)
    assert prices == {"USStock:S55": 120}
    assert len(quotes) == 99
    assert [len(c.args[0]) for c in feeds.wire.batch.call_args_list] == [32, 32, 32, 3]
    feeds.backup.get_tickers.assert_called_once_with(names)


def test_failed_direct_refresh_backs_off_only_for_the_same_stale_push(feeds, monkeypatch):
    connection = fd.Session()
    connection.connect = feeds.conn.connect
    connection.listings = feeds.conn.listings
    monkeypatch.setattr(fd, "session", lambda prefix: connection)
    fd.time.monotonic.return_value = 100.
    for _ in range(3):
        assert price_batch(["META"], FD)[0] == {"USStock:META": 120}
    feeds.wire.batch.assert_called_once()
    fd.time.monotonic.return_value = 105.
    price_batch(["META"], FD)
    assert feeds.wire.batch.call_count == 2
    newer = packet("META")
    newer.hq.today.time = 100000
    feeds.shared.side_effect = lambda *a: {"META": (newer, int(NOW.timestamp() * 1000))}
    price_batch(["META"], FD)
    assert feeds.wire.batch.call_count == 3
    newer.hq.today.time = 123711
    assert price_batch(["META"], FD)[0] == {"USStock:META": 102}
    assert feeds.wire.batch.call_count == 3


def test_single_quote_fallback_rotates_and_rechecks_age_and_account(feeds, monkeypatch):
    feeds.backup.get_tickers = None
    feeds.backup.get_ticker.side_effect = quote
    symbols = ["A", "B", "C", "D", "E"]
    account = dict(exchange_id="alpaca", credential_id=1)
    assert len(price_batch(symbols, account)[0]) == 4
    assert len(price_batch(symbols, account)[0]) == 5
    assert [call.args[0] for call in feeds.backup.get_ticker.call_args_list] == list("ABCDEABC")
    assert len(price_batch(symbols, dict(account, credential_id=2))[0]) == 4
    monkeypatch.setattr(routing, "_now", lambda: NOW + timedelta(minutes=31))
    assert not price_batch(symbols, account)[0]


def test_single_quote_error_does_not_discard_valid_siblings(feeds):
    feeds.backup.get_tickers.side_effect = NotImplementedError()
    feeds.backup.get_ticker.side_effect = [quote("A"), ValueError(), quote("C")]
    result, _ = price_batch(["A", "B", "C"], dict(exchange_id="alpaca"))
    assert result == {"USStock:A": 120, "USStock:C": 120}


def test_only_single_quote_provider_does_not_consult_default_entitlement(feeds):
    feeds.backup.get_tickers = None
    feeds.backup.get_ticker.side_effect = quote
    result, _ = price_batch(["META"], dict(exchange_id="tiger"))
    assert result == {"USStock:META": 120}
    feeds.bindings.assert_not_called()


@pytest.mark.parametrize("row", [None, trade(74239), trade(-60), {"p": 105}, {"p": False, "t": NOW},
                                  {"p": float("inf"), "t": NOW}, {"p": 100, "t": "bad"}])
def test_alpaca_partial_bad_trade_keeps_valid_sibling(feeds, row):
    trades(feeds, {"AMZN": row, "META": trade(), "UNREQUESTED": trade()})
    prices, quotes = price_batch(["AMZN", "META"], ALPACA)
    assert prices == {"USStock:AMZN": 120., "USStock:META": 115.5}
    assert quotes["USStock:AMZN"]["fallback_from"] == "alpaca"
    feeds.backup.get_tickers.assert_called_once_with(["AMZN"])


@pytest.mark.parametrize("bad", [quote("AMZN", 1801), quote("AMZN", -1), quote("MSFT"),
                                 quote("AMZN", stale=True), quote("AMZN", session="pre"),
                                 {"last": 12, "received_at_ms": int(NOW.timestamp() * 1000)}])
def test_bad_backup_never_reaches_positions_or_orders(feeds, bad):
    feeds.backup.get_tickers.side_effect = lambda symbols: {"AMZN": bad}
    prices, quotes = price_batch(["AMZN"], FD)
    assert not prices
    assert quotes["USStock:AMZN"]["stale"]


@pytest.mark.parametrize("status", [401, 403, 429, 503, None])
def test_failed_alpaca_request_backs_off_per_key_and_never_uses_other_broker(feeds, status):
    if status:
        trades(feeds, {}, status)
    for _ in range(2):
        assert price_batch(["META"], ALPACA)[0] == {"USStock:META": 120}
    feeds.http.assert_called_once()
    trades(feeds, {"META": trade()})
    assert price_batch(["META"], {**ALPACA, "api_key": "other"})[0] == {"USStock:META": 115.5}
    feeds.shared.assert_not_called()


def test_unbound_and_other_brokers_never_inherit_default_forthright(feeds):
    for cfg in [dict(exchange_id="forthright", credential_id=17), dict(exchange_id="tiger"),
                dict(exchange_id="alpaca"), dict(exchange_id="ibkr")]:
        assert price_batch(["META"], cfg)[0] == {"USStock:META": 120}
    feeds.shared.assert_not_called()
    feeds.http.assert_not_called()
    with entitlements.market_owner(7):
        assert DataSourceFactory._resolve_source("USStock").binding.credential_id == 9


def test_off_hours_does_not_retry_or_emit_tradable_prices(feeds, monkeypatch):
    monkeypatch.setattr(routing, "_now", lambda: NOW + timedelta(hours=5))
    for cfg in [ALPACA, FD]:
        assert not price_batch(NAMES, cfg)[0]
    feeds.http.assert_not_called()
    feeds.shared.assert_not_called()
    feeds.backup.get_tickers.assert_not_called()


def test_scopes_are_account_specific_and_do_not_contain_credentials(feeds):
    def scope(account):
        return routing.execution_source("USStock", None, "spot", account, Mock())[1]
    with entitlements.market_owner(7):
        a = scope(ALPACA)
        assert a != scope({**ALPACA, "secret_key": "rotated"})
        assert a != scope(FD)
        assert "paper-test" not in a and "dummy" not in a
    with entitlements.market_owner(8):
        assert a != scope(ALPACA)


def test_primary_restore_and_degraded_failover_are_coalesced(feeds):
    from app.services.strategy_runtime.quote_notices import EquityQuoteNotices, quote_summary

    state = EquityQuoteNotices()
    available, ticks = price_batch(NAMES, FD)
    assert quote_summary(ticks, available, ticks) == "priced=5/5, fallback=4"

    def event(clock):
        ready, value = state.update(candidates=[], positions={k: {"amount": 1} for k in ticks},
                                    prices=available, quotes=ticks, daily=True, market_closed=False,
                                    now=NOW, clock=clock)
        assert ready
        return value

    level, summary = event(0)
    assert level == "info" and "4/5" in summary and "forthright->test,reason=stale" in summary
    assert event(300) is None
    feeds.shared.side_effect = lambda b, m, symbols: {
        s: (packet(s), int(NOW.timestamp() * 1000)) for s in symbols
    }
    available, ticks = price_batch(NAMES, FD)
    assert event(301) is None and event(360) is None
    assert "restored" in event(361)[1] and event(400) is None
    assert quote_summary(ticks, available, ticks) == "priced=5/5, fallback=0"
    feeds.backup.get_tickers.assert_called_once()


def test_hk_lunch_break_rejects_old_segment_and_recognizes_tencent_code(feeds, monkeypatch):
    at = datetime.fromisoformat("2026-12-30T13:02:00+08:00")
    monkeypatch.setattr(routing, "_now", lambda: at)
    symbol = "00700.HK"
    key = pb("Key", marketid=102, code="00700", precise=2)
    snap = pb("Snap", key=key, hq=pb("HQ", date=20261230, time=115959, newprice=30000))
    feeds.shared.side_effect = lambda *a: {symbol: (snap, int(at.timestamp() * 1000))}
    feeds.wire.batch.side_effect = TimeoutError()
    tick = dict(symbol="HK00700", last=310, quote_source="tencent:quote", quote_time=at.timestamp() - 30)
    feeds.backup.get_tickers.side_effect = lambda names: {symbol: tick}
    result, quotes = price_batch([symbol], FD, "HKStock")
    assert result == {"HKStock:00700.HK": 310}
    assert quotes["HKStock:00700.HK"]["fallback_from"] == "forthright"
    tick["quote_time"] = at.timestamp() - 70 * 60
    assert not price_batch([symbol], FD, "HKStock")[0]
    monkeypatch.setattr(routing, "_now", lambda: at - timedelta(minutes=15))
    assert not price_batch([symbol], FD, "HKStock")[0]
    monkeypatch.setattr(routing, "_now", lambda: at + timedelta(days=1))
    assert not price_batch([symbol], FD, "HKStock")[0]
    assert feeds.shared.call_count == 2


def test_recheck_old_forthright_push_preserves_early_tick_buffer(feeds):
    tick = packet("META")
    tick.hq.today.time = 123720
    feeds.shared.side_effect = lambda *a: {"META": (tick, int(NOW.timestamp() * 1000))}
    result, quotes = price_batch(["META"], FD)
    assert not result
    feeds.wire.batch.assert_not_called()
    feeds.backup.get_tickers.assert_not_called()
    assert filter_execution_prices({"USStock:META": 102}, quotes,
                                   now=NOW + timedelta(seconds=1), execution_mode="live")


def test_quote_age_limit_is_inclusive_and_missing_timestamp_cannot_be_replaced_by_receipt(feeds):
    trades(feeds, {"AMZN": trade(1800), "V": trade(1801)})
    prices, quotes = price_batch(["V", "AMZN"], ALPACA)
    assert prices == {"USStock:AMZN": 115.5, "USStock:V": 120}
    assert quotes["USStock:AMZN"]["quote_time"] == NOW.timestamp() - 1800
    feeds.backup.get_tickers.assert_called_once_with(["V"])


def test_configured_fallback_never_reapplies_the_account_default(feeds, monkeypatch):
    from app.services.market_data_service import FeedRoute, MarketDataService

    service = MarketDataService()
    custom = Mock()
    custom.get_tickers.return_value = {"META": quote("META")}
    service.register(FeedRoute.of("USStock"), "configured", lambda: custom)
    monkeypatch.setattr(routing, "market_data", service)
    prices, _ = price_batch(["META"], FD)
    assert prices == {"USStock:META": 120}
    feeds.backup.get_tickers.assert_not_called()
    custom.get_tickers.assert_called_once_with(["META"])


def test_concurrent_accounts_do_not_join_identical_stock_batches(feeds):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    both = Barrier(2)

    def read(url, **kwargs):
        both.wait(timeout=3)
        key = kwargs["headers"]["APCA-API-KEY-ID"]
        price = 105 if key == "user-one" else 110
        return Mock(status_code=200, json=lambda: {"trades": {"META": {**trade(), "p": price}}})

    feeds.http.side_effect = read
    with ThreadPoolExecutor(2) as pool:
        tasks = [pool.submit(price_batch, ["META"], dict(ALPACA, api_key=key)) for key in ("user-one", "user-two")]
    assert [job.result()[0]["USStock:META"] for job in tasks] == [105, 110]
    feeds.backup.get_tickers.assert_not_called()


def test_tiger_uses_exact_account_then_public_only_for_failed_symbols(feeds, monkeypatch):
    from app.services.market import tiger_feed

    selected = entitlements.Binding("tg:chosen:", (), "test", 7, 11, provider="tiger")
    feeds.bindings.return_value["securities", 11] = selected
    native = Mock(return_value={"META": dict(quote("META"), quote_source="tiger"),
                                "AAPL": quote("AAPL", age=6000)})
    monkeypatch.setattr(tiger_feed.TigerFeed, "snapshots", native)
    prices, quotes = price_batch(["META", "AAPL"], dict(exchange_id="tiger", credential_id=11))
    assert len(prices) == 2
    assert "fallback_from" not in quotes["USStock:META"]
    assert quotes["USStock:AAPL"]["fallback_from"] == "tiger"
    feeds.backup.get_tickers.assert_called_once_with(["AAPL"])
    feeds.shared.assert_not_called()


def test_selected_quick_price_verifies_ownership_venue_and_freshness(feeds, monkeypatch):
    from app.services import exchange_execution

    config = Mock(return_value=dict(exchange_id="webull", credential_id=18))
    monkeypatch.setattr(exchange_execution, "resolve_exchange_config", config)
    with entitlements.market_owner(None):
        assert routing.selected_price("USStock", "META", "18") is None
    config.assert_not_called()
    with entitlements.market_owner(7):
        assert routing.selected_price("USStock", "META", "18", "tiger") is None
        config.assert_called_with({"credential_id": 18}, user_id=7)
        result = routing.selected_price("USStock", "META", "18", "webull")
        assert result["price"] == 120 and result["fallback_from"] == "webull"
        feeds.backup.get_tickers.side_effect = lambda symbols: {s: quote(s, age=7200) for s in symbols}
        result = routing.selected_price("USStock", "AAPL", "18", "webull")
        assert result["stale"] is True and result["price"] == 0
    feeds.shared.assert_not_called()


def test_quick_price_route_never_retries_a_denied_credential_as_a_chart(monkeypatch):
    from flask import Flask
    from app.routes import market

    app = Flask(__name__)
    selected = Mock(return_value=None)
    chart = Mock(return_value={"price": 100})
    monkeypatch.setattr(routing, "selected_price", selected)
    monkeypatch.setattr(market, "get_single_price", chart)
    url = "/api/market/price?market=USStock&symbol=META"
    with app.test_request_context(url + "&credential_id=12&exchange_id=tiger"):
        response = app.make_response(market.get_price())
        assert response.status_code == 403 and response.get_json()["data"] is None
        selected.assert_called_once_with("USStock", "META", "12", "tiger")
        chart.assert_not_called()
    with app.test_request_context(url):
        assert market.get_price().get_json()["data"]["price"] == 100
        chart.assert_called_once()

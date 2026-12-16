from datetime import datetime
from threading import Event
from unittest.mock import Mock

import pytest

from app.services.asset_overview import book, sources, storage, valuation, insights

fetch_rates = sources.rates


def test_failed_snapshot_releases_only_owned_lease_and_allows_manual_retry(monkeypatch):
    from contextlib import nullcontext

    db = Mock()
    cur = db.cursor.return_value
    current = dict(config=book.empty(), version=1, snapshot={})
    cur.fetchone.side_effect = [current, current]
    monkeypatch.setattr(storage, "get_db_transaction", lambda: nullcontext(db))
    monkeypatch.setattr(storage, "time", Mock(time=Mock(return_value=1000)))
    monkeypatch.setattr(storage, "credentials", lambda *_: [])
    monkeypatch.setattr(storage, "legacy_rows", lambda *_: [])
    monkeypatch.setattr(storage, "snapshot", Mock(side_effect=TimeoutError("quote")))
    with pytest.raises(TimeoutError, match="quote"):
        storage.refresh(42, force=True)
    sql, params = cur.execute.call_args.args
    assert "SET lease=0" in sql
    assert "WHERE user_id=%s AND lease=%s" in sql
    assert params == (1020, 42, 1240)


@pytest.mark.parametrize("scope,before", [("all", None), ("live", "-1"), ("paper", "0"),
                                           ("live", "1.2"), ("paper", str(2**63)), ("live", "")])
def test_journal_rejects_bad_pagination(scope, before):
    with pytest.raises(book.Invalid):
        storage.journal_page(5, scope, before)


def test_journal_cursor_and_scope(monkeypatch):
    from contextlib import nullcontext
    db = Mock()
    monkeypatch.setattr(storage, "get_db_connection", lambda: nullcontext(db))
    cur = db.cursor.return_value
    cur.fetchone.return_value = {"accounts": [{"id": "p", "paper": True}, {"id": "r"}]}
    cur.fetchall.return_value = [dict(id=2**60-i, recorded=99, details={"op": "save", "paper": True})
                                 for i in range(21)]
    result = storage.journal_page(5, "paper")
    assert len(result["events"]) == 20
    assert result["nextCursor"] == str(2**60-19)
    assert cur.execute.call_args.args[1] == (5, 2**63-1, True, True, ["p"])
    cur.fetchall.return_value = []
    assert storage.journal_page(5, "live", result["nextCursor"]) == {"events": [], "nextCursor": None}
    assert cur.execute.call_args.args[1] == (5, 2**60-20, False, False, ["r"])


def account(state, name, **options):
    return book.edit(state, {"op": "account", "kind": "manual", "name": name, **options}, {7})[0]


def apply(state, op, **values):
    return book.edit(state, dict(op=op, **values), {7})


def test_first_import_uses_current_quotes_and_parallel_fx(monkeypatch):
    quote_requested = Event()
    fx_started = Event()

    def rates():
        fx_started.set()
        assert quote_requested.wait(2)
        return {"USD": 1, "HKD": 0.125}

    def quotes(keys, **kwargs):
        assert fx_started.wait(2)
        quote_requested.set()
        return {("HKStock", "00700"): {"price": 300}}

    monkeypatch.setattr(sources, "rates", rates)
    monkeypatch.setattr(sources, "quotes", quotes)
    row = dict(market="HKStock", symbol="00700", quantity=4, currency="HKD", cost=260, last=500)
    state, _ = apply(book.empty(), "import", newAccount="First", paper=False, rows=[row])
    snap = valuation.snapshot(1, state, [], {})
    assert not snap["missing"]
    assert snap["total"] == 150 and snap["pnl"] == 20
    assert snap["accounts"][0]["rows"][0]["mark"] == 300


@pytest.mark.parametrize("paper", [True, False])
def test_first_batch_creates_one_account_atomically(paper):
    original = book.empty()
    item = dict(account="", market="USStock", symbol="ABC", currency="USD", quantity=1, last=99)
    fields = dict(newAccount="First", paper=paper)
    state, event = apply(original, "import", **fields, rows=[item, dict(item, symbol="XYZ")])
    assert len(state["accounts"]) == 1
    assert state["accounts"][0]["paper"] is event["paper"] is paper
    assert {r["account"] for r in state["positions"]} == {event["account"]}
    assert all(r["price"] is None and "last" not in r for r in state["positions"])
    for other in (item, dict(item, account="other"), dict(item, quantity=-1), None):
        with pytest.raises(book.Invalid):
            apply(original, "import", **fields, rows=[item, other])
    assert original == book.empty()


def test_extract_only_keeps_instrument_quantity_and_unit_cost(monkeypatch):
    image = "data:image/png;base64,iVBORw0KGgo="
    reply = ('```json\n[{"symbol":"00700","market":"HKStock","quantity":-5,"cost":30,"last":35,'
             '"currency":"USD","price":1,"account":"secret","side":"long"}]\n```')
    monkeypatch.setattr(insights, "ask", lambda *_: reply)
    row, = insights.extract(1, image)
    assert row == dict(symbol="00700", market="HKStock", quantity="5", cost=30, currency="HKD", side="short")
    for reply in ("[]", "invalid", "[0]"):
        with pytest.raises(book.Invalid, match="noHoldings"):
            insights.extract(1, image)


@pytest.fixture(autouse=True)
def quotes(monkeypatch):
    monkeypatch.setattr(sources, "rates", lambda: {"USD": 1, "HKD": 0.125})
    monkeypatch.setattr(sources, "quotes", lambda keys, **kwargs: {("HKStock", "00700"): {"price": 210}})


def test_reconcile_bindings_respects_manual_exclusions_and_unlinks():
    creds = [dict(id=7, name="Primary", exchange_id="alpaca"), dict(id=8, name="Primary", exchange_id="okx")]
    state = account(book.empty(), "Primary")
    state["accounts"] = book.linked_accounts(state, creds)
    assert len({a["name"] for a in state["accounts"]}) == 3
    assert book.linked_accounts(state, creds) == state["accounts"]
    state, _ = apply(state, "toggle", id="api-8")
    state, _ = apply(state, "removeAccount", id="api-7")
    assert book.linked_accounts(state, creds) == state["accounts"]
    state = account(state, "Restored", kind="api", credential=7)
    assert not state["dismissed"]
    state["accounts"] = book.linked_accounts(state, creds[:1])
    assert [a["name"] for a in state["accounts"]] == ["Primary", "Restored"]


def test_slow_accounts_share_one_deadline_and_fast_accounts_still_load(monkeypatch):
    state = book.empty()
    state["accounts"] = book.linked_accounts(state, [
        dict(id=i, name=str(i), exchange_id="alpaca") for i in (7, 8, 9)])
    first, second, ready, fx = Mock(), Mock(), Mock(), Mock()
    first.result.side_effect = second.result.side_effect = TimeoutError
    ready.result.return_value = ([], 100, "USD", False)
    fx.result.return_value = {"USD": 1}
    pool = Mock()
    pool.submit.side_effect = [first, second, ready, fx]
    monkeypatch.setattr(sources, "connections", pool)
    timer = Mock()
    timer.monotonic.side_effect = [0, 0, 1, 25, 25, 25]
    monkeypatch.setattr(valuation, "time", timer)
    snap = valuation.snapshot(42, state, [], {}, now=500)
    first.result.assert_called_once_with(timeout=24)
    second.result.assert_called_once_with(timeout=0)
    second.cancel.assert_called_once()
    assert snap["accounts"][0]["stale"]
    assert snap["accounts"][2]["total"] == 100


def test_paper_totals_and_failed_connection_are_isolated(monkeypatch):
    state = book.empty()
    state["accounts"] = book.linked_accounts(state, [
        dict(id=i, name=str(i), exchange_id="alpaca") for i in (7, 8, 9)])

    def read(uid, cfg, lock):
        assert uid == 42
        if cfg["credential"] == 9:
            raise sources.SourceUnavailable(True, "regionBlocked")
        return [], cfg["credential"] * 100, "USD", cfg["credential"] == 7

    monkeypatch.setattr(sources, "external", read)
    snap = valuation.snapshot(42, state, [], {})
    assert snap["total"] == 800 and not snap["missing"]
    assert snap["paper"]["total"] == 700 and snap["paper"]["missing"] == ["api-9"]
    assert snap["accounts"][-1]["reason"] == "regionBlocked"


def test_forthright_actual_gateway_and_contract_equity(monkeypatch):
    from app.services import exchange_execution
    monkeypatch.setattr(exchange_execution, "resolve_exchange_config", lambda *args, **kwargs: {
        "exchange_id": "forthright", "environment": "live", "gateway_environment": "sandbox"})
    client = Mock()
    client.get_account_summary.return_value = dict(currency="USD", equity=500, cash=300)
    client.get_positions.return_value = [dict(market="Futures", symbol="ES", quantity=2)]
    monkeypatch.setattr(sources, "read_connection", lambda uid, cid, cfg, venue, paper:
                        (*sources.stock_rows(client)[:3], paper))
    state = account(book.empty(), "Futures", kind="api", credential=7)
    snap = valuation.snapshot(1, state, [], {})
    assert snap["paper"]["total"] == 500 and snap["paper"]["cash"] == 300
    assert snap["accounts"][0]["rows"][0]["contract"] and not snap["total"]


def test_broker_instruments_do_not_duplicate_equity(monkeypatch):
    client = Mock()
    client.get_account_summary.return_value = dict(equity=800, currency="USD", cash=300)
    client.get_positions.return_value = [
        dict(symbol="ES", quantity=2, secType="FUT", currency="USD", current_price=5100, unrealized_pnl=12),
        dict(symbol="EUR", ib_symbol="EUR", secType="CASH", quantity=1000, currency="USD"),
        dict(symbol="XYZ", secType="OPT", quantity=1, currency="USD"),
    ]
    state = account(book.empty(), "Broker", kind="api", credential=7)
    monkeypatch.setattr(sources, "external", lambda *_: (*sources.stock_rows(client)[:3], False))
    snap = valuation.snapshot(1, state, [], {})
    rows = snap["accounts"][0]["rows"]
    assert [r["market"] for r in rows] == ["Futures", "Forex", "Other", "Cash"]
    assert rows[1]["symbol"] == "EUR/USD"
    assert rows[0]["mark"] == 5100 and rows[0]["value"] is None
    assert snap["total"] == 800 and snap["pnl"] == 12 and not snap["missing"]


def test_contract_marks_do_not_inflate_balances(monkeypatch):
    from app.services.live_trading import account_snapshot as api, factory
    monkeypatch.setattr(factory, "exchange_market_scope", lambda _: "all")
    monkeypatch.setattr(sources, "rates", lambda: {"USD": 1, "USDT": 0.99})
    data = api._parse_swap_position_items([dict(symbol="BTCUSDT", size=2, markPrice="105",
                                                 openPriceAvg="100", unrealizedPL="0", marginCoin="USDT")])
    assert data[0]["valuation"]["upl"] == 0
    monkeypatch.setattr(api, "fetch_crypto_holdings", lambda *_: dict(
        spot_positions=[dict(symbol="USDT", size=1000)], swap_positions=data))
    state = account(book.empty(), "Swap", kind="api", credential=7)
    monkeypatch.setattr(sources, "external", lambda *_: sources.read_connection(1, 7, {}, "bitget", False))
    snap = valuation.snapshot(1, state, [], {})
    assert snap["exposure"] == pytest.approx(207.9)
    assert snap["pnl"] == 0 and snap["total"] == 990 and snap["missing"]
    assert api._position_valuation({"mark_price": "nan", "upl": "inf"}) == {}
    assert api._position_valuation({"mark_price": "2", "unrealised_pnl": "-3"})["valuation"]["upl"] == -3
    row = dict(quantity=2, price=105, side="short", cost=100, linear=True)
    valuation.contract_metrics(row, 1)
    assert row["pnl"] == -10 and row["value"] is None
    valuation.contract_metrics(row, None)
    assert row["pnl"] is None and row["notional"] is None


def test_rate_retry_is_bounded_and_skips_http_denials(monkeypatch):
    reply = Mock()
    reply.json.return_value = {"data": {"rates": {"HKD": "8"}}}
    get = Mock(side_effect=[sources.requests.Timeout(), reply])
    monkeypatch.setattr(sources.requests, "get", get)
    monkeypatch.setattr(sources.time, "sleep", lambda _: None)
    assert fetch_rates()["HKD"] == 0.125 and get.call_count == 2
    get.side_effect = sources.requests.HTTPError(response=Mock(status_code=403))
    with pytest.raises(sources.requests.HTTPError):
        fetch_rates()
    assert get.call_count == 3


def test_contract_only_has_exposure_but_no_wallet_estimate():
    result = valuation.summarize([dict(id="a", paper=False, partial=True, total=None, rows=[
        dict(market="Crypto", symbol="BTC/USDT", value=None, notional=100, pnl=-12)])], 30, False)
    assert result["total"] is None and result["cash"] is None
    assert result["exposure"] == 100 and result["pnl"] == -12


def test_holdings_only_respects_scope_without_orders(monkeypatch):
    from app.services.live_trading import account_snapshot as api
    calls = []
    client = Mock(spec=["get_positions", "get_assets"])
    client.get_assets.return_value = {"accountEquity": "123", "data": [{"coin": "ETH", "available": "1"}]}
    client.get_positions.return_value = [dict(symbol="BTCUSDT", size=2, markPrice="105")]
    monkeypatch.setattr(api, "create_client", lambda cfg, market_type, user_id:
                        calls.append((market_type, user_id)) or client)
    monkeypatch.setattr(api, "list_spot_wallet_positions", lambda _: [dict(symbol="ETH/USDT", size=1)])
    swap = api.fetch_crypto_holdings({}, "bitget", "swap", 123)
    assert swap["swap_positions"][0]["valuation"]["mark"] == 105 and not swap["spot_positions"]
    assert calls == [("swap", 123)]
    spot = api.fetch_crypto_holdings({}, "bitget", "spot", 123)
    assert not spot["swap_positions"] and spot["spot_positions"] and calls[-1] == ("spot", 123)
    assert client.get_positions.call_count == 1
    assert spot["equityUSD"] == "123"


@pytest.mark.parametrize("venue,total", [("gate", 1090), ("okx", 700), ("bitget", 800)])
def test_crypto_equity_precedes_positions_and_keeps_wallets_separate(monkeypatch, venue, total):
    from app.services.live_trading import account_snapshot as api
    client = Mock()
    client.get_accounts.return_value = dict(margin_mode=0, currency="USDT", total="100", unrealised_pnl="-10")
    client.get_balance.return_value = {"data": [dict(totalEq="700", details=[dict(ccy="USDT", eq="1000")])]}
    client.get_assets.return_value = dict(accountEquity="800", data=[dict(coin="USDT", balance="1000")])
    monkeypatch.setattr(api, "create_client", lambda *args, **kwargs: client)
    monkeypatch.setattr(api, "list_spot_wallet_positions", lambda _: [dict(symbol="USDT", size=1000)])
    monkeypatch.setattr(api, "_fetch_swap_positions_snapshot", lambda *_: [
        dict(symbol="BTC/USDT", size=2, valuation=dict(mark=110, upl=-10))])
    monkeypatch.setattr(sources, "rates", lambda: {"USD": 1, "USDT": 1})
    monkeypatch.setattr(sources, "external", lambda *_: sources.read_connection(1, 7, {}, venue, True))
    state = account(book.empty(), "Test", kind="api", credential=7)
    snap = valuation.snapshot(1, state, [], {})
    assert snap["paper"]["total"] == total
    assert snap["paper"]["pnl"] == -10 and snap["paper"]["exposure"] == 220
    assert snap["paperDays"][0]["total"] == total and not snap["paper"]["missing"]
    if venue == "gate":
        client.get_accounts.return_value["margin_mode"] = 2
        incomplete = valuation.snapshot(1, state, [], {})
        assert incomplete["paper"]["total"] == 1000 and incomplete["paper"]["missing"]


@pytest.fixture
def binance_book(monkeypatch):
    from app.services import exchange_execution
    from app.services.live_trading import factory
    from app.services.live_trading.binance import BinanceFuturesClient
    from app.services.live_trading.binance_spot import BinanceSpotClient

    cfg = dict(exchange_id="binance", environment="demo", market_scope="both", api_key="test", secret_key="test")
    replies = {
        "/fapi/v2/positionRisk": [dict(symbol="BTCUSDT", positionAmt="2", markPrice="110",
                                       entryPrice="115", unRealizedProfit="-10")],
        "/fapi/v2/account": dict(multiAssetsMargin=False, totalMarginBalance="90", totalWalletBalance="100",
                                 totalUnrealizedProfit="-10", availableBalance="30"),
        "/api/v3/account": dict(balances=[dict(asset="USDT", free="800", locked="200")]),
    }
    calls = []

    def request(client, method, path, *, params):
        calls.append((client.base_url, method, path))
        reply = replies[path]
        if isinstance(reply, Exception):
            raise reply
        return reply

    monkeypatch.setattr(factory, "is_trading_venue_enabled", lambda _: True)
    monkeypatch.setattr(exchange_execution, "resolve_exchange_config", lambda ref, user_id: cfg)
    monkeypatch.setattr(BinanceFuturesClient, "_signed_request", request)
    monkeypatch.setattr(BinanceSpotClient, "_signed_request", request)
    monkeypatch.setattr(sources, "rates", lambda: {"USD": 1, "USDT": 0.99, "USDC": 1.01})
    state = account(book.empty(), "Binance", kind="api", credential=7)
    return cfg, replies, calls, state


def test_binance_single_asset_wallets_add_margin_once(binance_book):
    _, replies, calls, state = binance_book
    replies["/fapi/v2/account"]["assets"] = [dict(asset="USDT", marginBalance="90"),
                                             dict(asset="USDC", marginBalance="20")]
    snap = valuation.snapshot(1, state, [], {})
    acc = snap["accounts"][0]
    assert acc["marginUSDT"] == 90
    assert acc["marginUSD"] == pytest.approx(90 * 0.99 + 20 * 1.01)
    assert snap["paper"]["total"] == pytest.approx(990 + acc["marginUSD"])
    assert snap["paper"]["cash"] == 990 and snap["total"] == 0
    assert snap["paper"]["pnl"] == pytest.approx(-9.9)
    assert snap["paper"]["exposure"] == pytest.approx(217.8)
    assert not snap["paper"]["missing"] and not acc.get("marginMissing")
    assert snap["paperDays"][0]["total"] == snap["paper"]["total"]
    assert calls == [
        ("https://demo-fapi.binance.com", "GET", "/fapi/v2/positionRisk"),
        ("https://demo-fapi.binance.com", "GET", "/fapi/v2/account"),
        ("https://demo-api.binance.com", "GET", "/api/v3/account"),
    ]


def test_binance_multi_asset_usd_does_not_replace_spot_or_need_another_conversion(binance_book):
    cfg, replies, calls, state = binance_book
    cfg["environment"] = "live"
    replies["/fapi/v2/account"].update(multiAssetsMargin=True, assets=[dict(asset="USDT", marginBalance="75")])
    snap = valuation.snapshot(1, state, [], {})
    assert snap["total"] == 1080 and snap["accounts"][0]["marginUSD"] == 90
    assert not snap["missing"] and not snap["paperDays"]
    assert ("https://fapi.binance.com", "GET", "/fapi/v2/account") in calls


def test_binance_scopes_and_empty_futures_wallet(binance_book):
    cfg, replies, calls, state = binance_book
    cfg["market_scope"] = "spot"
    assert valuation.snapshot(1, state, [], {})["paper"]["total"] == 990
    assert calls == [("https://demo-api.binance.com", "GET", "/api/v3/account")]
    calls.clear()
    cfg["market_scope"] = "swap"
    replies["/fapi/v2/positionRisk"] = []
    previous = valuation.snapshot(1, state, [], {})
    assert previous["paper"]["total"] == pytest.approx(89.1)
    replies["/fapi/v2/account"]["totalMarginBalance"] = "0"
    snap = valuation.snapshot(1, state, [], previous)
    assert snap["paper"]["total"] == 0 and not snap["paper"]["missing"]
    assert all(path.startswith("/fapi/") for _, _, path in calls)


@pytest.mark.parametrize("response", [
    RuntimeError("HTTP 451"), {}, dict(multiAssetsMargin=False, totalMarginBalance="NaN"),
    dict(multiAssetsMargin=True, availableBalance="50"), dict(multiAssetsMargin="false", totalMarginBalance="50"),
    dict(multiAssetsMargin=False, totalMarginBalance="90", assets=[dict(asset="USDT", marginBalance="10")]),
])
def test_binance_unverified_futures_margin_keeps_usable_positions_partial(binance_book, response):
    _, replies, _, state = binance_book
    replies["/fapi/v2/account"] = response
    snap = valuation.snapshot(1, state, [], {})
    acc = snap["accounts"][0]
    assert acc["partial"] and acc["marginMissing"] and "marginUSD" not in acc
    assert snap["paper"]["total"] == 990 and snap["paper"]["pnl"] == pytest.approx(-9.9)
    assert not snap["paperDays"] and snap["paper"]["missing"]


def test_binance_futures_missing_fx_does_not_assume_parity(monkeypatch, binance_book):
    cfg, _, _, state = binance_book
    cfg["market_scope"] = "swap"
    monkeypatch.setattr(sources, "rates", lambda: {"USD": 1})
    snap = valuation.snapshot(1, state, [], {})
    assert snap["accounts"][0]["stale"] and snap["paper"]["total"] is None
    assert not snap["paperDays"]


def test_binance_position_denial_skips_account_call_and_recovers(binance_book):
    cfg, replies, calls, state = binance_book
    cfg["market_scope"] = "swap"
    replies["/fapi/v2/positionRisk"] = RuntimeError("HTTP 451")
    blocked = valuation.snapshot(1, state, [], {})
    assert blocked["accounts"][0]["reason"] == "regionBlocked"
    assert blocked["paper"]["total"] is None and not blocked["paperDays"]
    assert len(calls) == 1
    replies["/fapi/v2/positionRisk"] = []
    replies["/fapi/v2/account"] = dict(multiAssetsMargin=False, assets=[dict(asset="USDT", marginBalance="80")])
    restored = valuation.snapshot(1, state, [], blocked)
    assert restored["paper"]["total"] == pytest.approx(79.2) and not restored["paper"]["missing"]


def test_binance_unverified_usdc_leg_does_not_use_usdt_as_whole_balance(binance_book):
    _, replies, _, state = binance_book
    replies["/fapi/v2/positionRisk"][0]["symbol"] = "BTCUSDC"
    snap = valuation.snapshot(1, state, [], {})
    assert snap["accounts"][0]["marginMissing"] and not snap["paperDays"]
    replies["/fapi/v2/account"]["assets"] = [dict(asset="USDC", marginBalance="15")]
    snap = valuation.snapshot(1, state, [], snap)
    assert snap["paper"]["pnl"] == pytest.approx(-10.1)
    assert snap["paper"]["total"] == pytest.approx(990 + 90 * 0.99 + 15 * 1.01)
    assert not snap["paper"]["missing"]


def test_threshold_uses_absolute_net_position_excludes_cash_and_requires_complete_accounts():
    items = [dict(market="USStock", symbol="ABC", value=v) for v in (400, -100)]
    items.append(dict(market="Cash", symbol="USD", value=700))
    acc = dict(id="a", paper=False, rows=items, total=1000)
    assert valuation.summarize([acc], 30, False)["alerts"] == ["USStock:ABC"]
    assert not valuation.summarize([acc], 31, False)["alerts"]
    assert not valuation.summarize([dict(acc, partial=True)], 30, False)["alerts"]


def test_paper_calendar_sampling_is_scoped_and_deduplicated():
    accounts = [dict(id="a", paper=True, total=500), dict(id="b", paper=True, total=100, partial=True),
                dict(id="c", paper=False, total=600)]
    first = valuation.paper_days(accounts, {}, 3, 80000)
    assert first == [dict(at=80000, total=500, scope=["a"], count=2)]
    prior = dict(epoch=3, paperDays=first)
    assert len(valuation.paper_days(accounts, prior, 3, 82000)) == 1
    assert len(valuation.paper_days(accounts, prior, 3, 90000)) == 2
    assert len(valuation.paper_days(accounts, prior, 4, 90000)) == 1


def test_forthright_account_list_retries_only_rate_limits(monkeypatch):
    from app.services import openapi_brokers
    from app.services.openapi_brokers.base import BrokerApiError
    from app.services.openapi_brokers import forthright_authorization

    client = Mock()
    monkeypatch.setattr(openapi_brokers, "ForthrightConfig", Mock(__dataclass_fields__={}))
    monkeypatch.setattr(openapi_brokers, "ForthrightClient", Mock(return_value=client))
    monkeypatch.setattr(forthright_authorization, "bind_authorization_observer", Mock())
    monkeypatch.setattr(sources, "stock_rows", lambda obj: ([], 200, "USD", ""))
    monkeypatch.setattr(sources, "time", Mock())
    throttled = BrokerApiError("limited")
    throttled.broker_details = {"code": "429"}
    client.connect.side_effect = [throttled, True]
    assert sources.read_connection(1, 7, {}, "forthright", True) == ([], 200, "USD", True)
    assert client.connect.call_count == 2
    client.connect.reset_mock()
    client.connect.side_effect = BrokerApiError("denied")
    with pytest.raises(BrokerApiError):
        sources.read_connection(1, 7, {}, "forthright", True)
    assert client.connect.call_count == 1


def test_first_holding_and_manual_account_are_atomic():
    state = book.empty()
    form = dict(newAccount="Watch", paper=True, symbol="ABC", market="USStock", currency="USD", quantity=2)
    with pytest.raises(book.Invalid):
        apply(state, "save", **dict(form, quantity=-2))
    assert not state["accounts"] and not state["positions"]
    saved, _ = apply(state, "save", **form)
    owner, = saved["accounts"]
    assert owner["paper"] and owner["kind"] == "manual" and saved["epoch"] == 1
    assert saved["positions"][0]["account"] == owner["id"]
    with pytest.raises(book.Invalid, match="duplicate"):
        apply(saved, "save", **form)
    with pytest.raises(book.Invalid):
        apply(saved, "save", **form, account=owner["id"])


def test_manual_cash_and_flow_identity():
    state = account(account(book.empty(), "A"), "B")
    a, b = (row["id"] for row in state["accounts"])
    state, flow = apply(state, "flow", account=a, currency="USD", amount=100, action="deposit")
    assert flow["flow"] == 100
    after, flow = apply(state, "flow", account=a, to=b, currency="USD", amount=60, action="transfer")
    assert flow["flow"] == 0 and after["epoch"] == state["epoch"]
    after, flow = apply(after, "flow", account=b, currency="USD", amount=1, action="fee")
    assert flow["flow"] == 0
    snap = valuation.snapshot(1, after, [], {})
    assert snap["total"] == snap["cash"] == 99
    with pytest.raises(book.Invalid, match="insufficient"):
        apply(after, "flow", account=b, currency="USD", amount=60, action="withdraw")
    assert after["positions"][1]["quantity"] == 59


def test_atomic_import_and_ownership():
    state = account(book.empty(), "A")
    a = state["accounts"][0]["id"]
    item = dict(account=a, market="HKStock", symbol="00700", quantity=10, currency="HKD", cost=190)
    with pytest.raises(book.Invalid, match="duplicate"):
        apply(state, "import", rows=[item, item])
    assert not state["positions"]
    for bad in ({"account": "other"}, {"price": "NaN"}, {"quantity": 0}, {"currency": "USD"},
                {"date": "2026-13-01"}):
        with pytest.raises(book.Invalid):
            apply(state, "save", **(item | bad))
    state, _ = apply(state, "save", **item)
    snap = valuation.snapshot(1, state, [], {})
    assert snap["total"] == 262.5 and snap["pnl"] == 25
    with pytest.raises(book.Invalid):
        apply(state, "removeAccount", id=a)
    with pytest.raises(book.Invalid):
        apply(state, "delete", id="other")
    state, _ = apply(state, "delete", id=state["positions"][0]["id"])
    assert not state["positions"]


def test_authoritative_equity_replacement_and_outage(monkeypatch):
    state = account(book.empty(), "Manual")
    a = state["accounts"][0]["id"]
    state, _ = apply(state, "save", account=a, market="Cash", currency="USD", quantity=900)
    with pytest.raises(book.Invalid):
        account(state, "Unknown", kind="api", credential=9)
    state = account(state, "Real", kind="api", credential=7, replace=a)
    assert not state["accounts"][0]["enabled"]
    with pytest.raises(book.Invalid, match="duplicate"):
        account(state, "Duplicate", kind="api", credential=7)
    client = Mock(is_futures=False)
    client.get_account_summary.return_value = dict(equity=800, currency="USD", cash=90)
    client.get_positions.return_value = [dict(symbol="NVDA", qty=10, current_price=70, avg_entry_price=60)]
    rows, total, currency, _ = sources.stock_rows(client)
    monkeypatch.setattr(sources, "external", lambda user, cfg, lock: (rows, total, currency, False))
    good = valuation.snapshot(1, state, [], {}, now=500)
    assert good["total"] == 800 and good["accounts"][0]["residual"] == 10
    assert good["pnl"] == 100
    monkeypatch.setattr(sources, "external", Mock(side_effect=TimeoutError))
    stale = valuation.snapshot(1, state, [], good, now=600)
    assert stale["missing"] and stale["total"] == 800 and stale["accounts"][0]["observed"] == 500
    assert valuation.snapshot(1, state, [], {})["total"] is None


def test_paper_and_legacy(monkeypatch):
    state = account(book.empty(), "Demo", kind="api", credential=7)
    monkeypatch.setattr(sources, "external", lambda user, cfg, lock: ([], 1000, "USD", True))
    legacy = [dict(id=3, market="HKStock", symbol="00700", quantity=10, cost=190,
                   currency="HKD", side="short", updated=datetime.now(), note="private")]
    snap = valuation.snapshot(1, state, legacy, {})
    assert snap["total"] == -262.5 and snap["pnl"] == -25
    assert "private" not in storage.encode(snap)
    assert snap["accounts"][0]["paper"]
    state, _ = apply(state, "legacy")
    assert valuation.snapshot(1, state, legacy, {})["total"] == 0


def test_unavailable_quote_never_becomes_a_loss(monkeypatch):
    state = account(book.empty(), "A")
    state, _ = apply(state, "save", account=state["accounts"][0]["id"], market="HKStock",
                     currency="HKD", quantity=10, symbol="00700", cost=200)
    good = valuation.snapshot(1, state, [], {})
    monkeypatch.setattr(sources, "quotes", lambda keys, **kwargs: {})
    assert valuation.snapshot(1, state, [], good)["total"] == good["total"]
    bad = valuation.snapshot(1, state, [], {})
    assert bad["missing"] and bad["total"] is None and bad["pnl"] is None


def test_wallet_and_report_require_consent(monkeypatch):
    state = book.empty()
    with pytest.raises(book.Invalid):
        account(state, "Chain", kind="ETH", address="0x" + "a" * 40)
    with pytest.raises(book.Invalid):
        apply(state, "settings", daily=True, alerts=True, threshold=30)
    state = account(state, "Chain", kind="ETH", address="0x" + "a" * 40, consent=True)
    client = Mock()
    client.json.return_value = {"result": hex(2 * 10**18)}
    monkeypatch.setattr(sources.requests, "post", Mock(return_value=client))
    snap = valuation.snapshot(1, state, [], {})
    assert snap["accounts"][0]["rows"][0]["quantity"] == 2
    ask = Mock(return_value="report")
    monkeypatch.setattr(insights, "ask", ask)
    assert insights.diagnose(1, snap, "en-US") == "report"
    assert "0x" not in ask.call_args.args[2] and "Chain" not in ask.call_args.args[2]
    with pytest.raises(book.Invalid):
        insights.extract(1, "not-a-picture")


def test_paper_records_and_ai_are_scoped(monkeypatch):
    monkeypatch.setattr(sources, "quotes", lambda _, **kwargs: {("USStock", "REAL"): {"price": 500},
                                                     ("USStock", "VIRTUAL"): {"price": 20}})
    state = account(book.empty(), "Live")
    state, _ = apply(state, "save", account=state["accounts"][0]["id"], market="USStock",
                     symbol="REAL", currency="USD", quantity=1, price=500)
    epoch = storage.history_epoch(state, False)
    state = account(state, "Demo", paper=True)
    live, demo = (a["id"] for a in state["accounts"])
    state, event = apply(state, "flow", account=demo, action="deposit", currency="USD", amount=80)
    assert event["paper"] and event["account"] == demo
    with pytest.raises(book.Invalid):
        apply(state, "flow", account=demo, action="transfer", to=live, currency="USD", amount=10)
    state, event = apply(state, "save", account=demo, market="USStock", symbol="VIRTUAL",
                         currency="USD", price=20, quantity=1)
    assert event["paper"] and storage.history_epoch(state, False) == epoch
    state["paperFlows"] = {demo: 80, "excluded": 500}
    snap = valuation.snapshot(1, state, [], {})
    real = storage.history_point(snap, state, False)
    simulated = storage.history_point(snap, state, True)
    assert real["flows"] == 0 and real["total"] == 500 and "USStock:VIRTUAL" not in real["prices"]
    assert simulated["flows"] == 80 and simulated["total"] == 100 and simulated["scope"] == [demo]
    assert storage.history_epoch(state, True) < 0 <= epoch
    ask = Mock(return_value="report")
    monkeypatch.setattr(insights, "ask", ask)
    insights.diagnose(1, snap, "en-US", paper=True)
    assert "VIRTUAL" in ask.call_args.args[2] and "REAL" not in ask.call_args.args[2]
    insights.diagnose(1, snap, "en-US")
    assert "REAL" in ask.call_args.args[2] and "VIRTUAL" not in ask.call_args.args[2]
    monkeypatch.setattr(insights.daily, "financial_evidence", lambda *_: [])
    monkeypatch.setattr(insights.daily, "headlines", lambda *_: {"items": []})
    insights.diagnose(1, snap, "en-US", daily_threshold=state["threshold"])
    _, instruction, content = ask.call_args.args
    assert "single snapshot" in instruction and "today's change" in instruction
    assert "concentration_threshold_pct" in content and "snapshot_utc" in content
    assert "REAL" in content and "VIRTUAL" not in content and '"alerts"' not in content
    with pytest.raises(book.Invalid):
        insights.diagnose(1, snap, "en-US", paper=True, daily_threshold=30)
    with pytest.raises(book.Invalid):
        insights.diagnose(1, dict(snap, missing=[live]), "en-US", daily_threshold=30)
    with pytest.raises(book.Invalid):
        insights.diagnose(1, snap, "en-US", paper="false")


def test_independent_alert_preferences_and_simulation_targets():
    state, _ = apply(book.empty(), "settings", daily=False, threshold=20, alerts=True)
    assert state["syncAlerts"] and state["alerts"]
    state, _ = apply(state, "settings", daily=False, threshold=25, alerts=False, syncAlerts=True)
    assert state["syncAlerts"] and not state["alerts"]
    state, _ = apply(state, "targets", targets={"Cash": 100}, paper=True)
    assert not state["targets"] and state["paperTargets"] == {"Cash": 100}


def test_import_retains_multiple_accounts_within_one_scope():
    state = account(account(account(book.empty(), "Live"), "Demo", paper=True), "Watch", paper=True)
    live, demo, watch = (a["id"] for a in state["accounts"])
    row = dict(account=demo, market="USStock", symbol="ABC", currency="USD", quantity=2)
    with pytest.raises(book.Invalid):
        apply(state, "import", rows=[row, dict(row, account=live)])
    saved, event = apply(state, "import", rows=[row, dict(row, account=watch)])
    assert event["paper"] and event["count"] == 2 and "account" not in event
    assert storage.history_epoch(saved, False) == storage.history_epoch(state, False)


def test_account_removal_counts_cash_and_needs_confirmation():
    state = account(account(book.empty(), "Live"), "Paper", paper=True)
    live, paper = (a["id"] for a in state["accounts"])
    for owner in (live, paper):
        state, _ = apply(state, "save", account=owner, currency="USD", market="Cash", quantity=4)
    state, _ = apply(state, "toggle", id=live)
    for form in ({}, {"confirmPositions": True, "positionCount": 0},
                 {"confirmPositions": False, "positionCount": 1}):
        with pytest.raises(book.Invalid, match="notEmpty"):
            apply(state, "removeAccount", id=live, **form)
    saved, event = apply(state, "removeAccount", id=live, confirmPositions=True, positionCount=1)
    assert event["removedPositions"] == state["positions"][:1]
    assert saved["positions"] == state["positions"][1:]
    assert book.linked_accounts(saved, []) == [state["accounts"][1]]
    saved, _ = apply(saved, "delete", id=saved["positions"][0]["id"])
    saved, _ = apply(saved, "removeAccount", id=paper)
    assert not saved["positions"] and not saved["accounts"]


def test_fast_edit_uses_only_config_and_cached_market_quotes(monkeypatch):
    from contextlib import nullcontext
    state = account(book.empty(), "Live")
    live = state["accounts"][0]["id"]
    state, _ = apply(state, "save", market="HKStock", account=live, currency="HKD", symbol="00700",
                     price=9999, cost=200, quantity=2)
    assert state["positions"][0]["price"] is None
    snap = dict(valuation.snapshot(1, state, [], {}), version=1)
    assert snap["accounts"][0]["rows"][0]["mark"] == 210
    db = Mock()
    cur = db.cursor.return_value
    cur.fetchall.return_value = []
    monkeypatch.setattr(storage, "get_db_transaction", lambda: nullcontext(db))
    for method in ("quotes", "rates", "external"):
        monkeypatch.setattr(sources, method, Mock(side_effect=AssertionError(method)))
    original = state["epoch"]
    item = state["positions"][0]
    for version, change in enumerate([dict(item, op="save", note="edit"), dict(item, op="save", quantity=4),
                                      dict(op="delete", id=item["id"]), dict(op="removeAccount", id=live)], 1):
        cur.fetchone.return_value = dict(version=version, config=state, snapshot=snap)
        storage.save(1, dict(change, version=version))
        args = cur.execute.call_args.args[1]
        state, snap = [storage.decode(x) for x in args[:2]]
        assert snap["version"] == version + 1
        if version == 1:
            assert state["epoch"] == original and args[2]
            assert snap["accounts"][0]["rows"][0]["note"] == "edit"
        if version == 2:
            assert state["epoch"] != original and snap["pnl"] == 5 and snap["exposure"] == 105
        if version == 3:
            assert not snap["accounts"][0]["rows"] and snap["exposure"] == 0
    assert not snap["accounts"] and not state["accounts"]
    for method in ("quotes", "rates", "external"):
        getattr(sources, method).assert_not_called()


def test_marks_refresh_is_scoped_and_fenced(monkeypatch):
    from contextlib import nullcontext
    state = account(account(book.empty(), "Live"), "Paper", paper=True)
    for a in state["accounts"]:
        state, _ = apply(state, "save", account=a["id"], currency="USD", market="USStock",
                         symbol=a["name"], quantity=3, cost=100)
    snapshot = dict(valuation.snapshot(1, state, [], {}, now=100), version=2)
    db = Mock()
    cur = db.cursor.return_value
    for f in ("get_db_transaction", "get_db_connection"):
        monkeypatch.setattr(storage, f, lambda: nullcontext(db))
    fetch = Mock(return_value={("USStock", "LIVE"): dict(price=90, at=200, source="feed")})
    monkeypatch.setattr(sources, "quotes", fetch)
    row = dict(version=2, config=state, snapshot=snapshot)
    cur.fetchone.return_value = row
    data = dict(paper=False, version=2)
    result = storage.refresh_marks(9, data)
    fetch.assert_called_once_with({("USStock", "LIVE")})
    assert result["totals"]["pnl"] == -30
    assert len(result["accounts"]) == 1 and result["accounts"][0]["rows"][0]["markAt"] == 200
    assert result["at"] == 100
    cur.fetchone.side_effect = [row, dict(row, version=3)]
    with pytest.raises(book.Invalid, match="conflict"):
        storage.refresh_marks(9, data)
    assert sum("UPDATE qd_asset_books" in call.args[0] for call in cur.execute.call_args_list) == 1


def test_load_after_deletion_drops_obsolete_rows_and_fixed_marks(monkeypatch):
    from contextlib import nullcontext
    db = Mock()
    cur = db.cursor.return_value
    cur.fetchall.return_value = []
    monkeypatch.setattr(storage, "get_db_connection", lambda: nullcontext(db))
    state = account(book.empty(), "Live")
    owner = state["accounts"][0]["id"]
    for symbol in ("OLD", "NEW"):
        state, _ = apply(state, "save", market="USStock", symbol=symbol, account=owner,
                         currency="USD", cost=130, quantity=2)
    old = dict(valuation.snapshot(1, state, [], {}, now=100), version=1)
    old["accounts"][0]["rows"][1].update(price=100, mark=100, markSource="fixed", pnl=-60)
    state, _ = apply(state, "delete", id=state["positions"][0]["id"])
    for version in (1, 2):
        cur.fetchone.side_effect = [dict(version=version, config=state, snapshot=old), {}]
        read = storage.load(9, include_events=False)
        snap = read["snapshot"]
        assert read["pending"] is (version == 2)
        assert [r["symbol"] for r in snap["accounts"][0]["rows"]] == ["NEW"]
        assert snap["accounts"][0]["rows"][0].get("mark") is None
        assert snap["pnl"] is None and snap["total"] is None
        assert snap["missing"] == [owner]


def test_empty_position_ledger_clears_last_holding_even_when_snapshot_version_matches(monkeypatch):
    from contextlib import nullcontext
    db = Mock()
    cur = db.cursor.return_value
    cur.fetchall.return_value = []
    monkeypatch.setattr(storage, "get_db_connection", lambda: nullcontext(db))
    state = account(book.empty(), "Live")
    owner = state["accounts"][0]["id"]
    state, _ = apply(state, "save", market="Cash", symbol="USD", account=owner,
                     currency="USD", quantity=10)
    old = dict(valuation.snapshot(1, state, [], {}, now=100), version=1)
    state, _ = apply(state, "delete", id=state["positions"][0]["id"])
    assert state["positions"] == []
    cur.fetchone.side_effect = [dict(version=1, config=state, snapshot=old), {}]
    result = storage.load(9, include_events=False)
    assert result["snapshot"]["accounts"][0]["rows"] == []
    assert result["snapshot"]["accounts"][0]["total"] == 0


def test_missing_quotes_use_only_previous_market_marks_and_recalculate_quantity():
    state = account(book.empty(), "Live")
    owner = state["accounts"][0]["id"]
    state, _ = apply(state, "save", market="HKStock", symbol="00700", account=owner,
                     currency="HKD", cost=200, quantity=2)
    old = valuation.snapshot(1, state, [], {}, now=100)
    state, _ = apply(state, "save", **dict(state["positions"][0], quantity=4))
    projected = valuation.project_manual(state, old, quotes={}, paper=False, now=120)
    row = projected["accounts"][0]["rows"][0]
    assert row["cached"] and row["quantity"] == 4 and row["mark"] == 210
    assert projected["at"] == 100 and projected["missing"] == [owner] and projected["pnl"] == 5
    state, _ = apply(state, "save", **dict(state["positions"][0], symbol="00001"))
    different = valuation.project_manual(state, old, quotes={}, paper=False, now=121)
    assert different["pnl"] is None and different["total"] is None

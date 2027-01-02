import json
import sys
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from types import SimpleNamespace
from unittest.mock import Mock

import pandas as pd
import pytest

from app.services.market import entitlements as access
from app.services.market import tiger_feed as feed
from app.services.market_data_service import market_data


def tiger_link(uid=7, credential_id=11):
    return access.Binding(f"tg:{uid}:", (), "secret", uid, credential_id, "", "tiger")


def test_tiger_binding_is_used_when_forthright_is_absent(monkeypatch):
    monkeypatch.setattr(access, "_read_forthright_bindings", lambda uid, version="": {})
    monkeypatch.setattr(
        access, "_read_tiger_bindings",
        lambda uid, version="": {"tiger": tiger_link(uid), ("tiger", 11): tiger_link(uid)},
    )
    found = access._read_bindings(7)
    assert found["securities"].provider == "tiger"
    assert found["securities"].prefix.startswith("tg:")
    with access.market_owner(7):
        monkeypatch.setattr(access, "_bindings", lambda uid: found)
        assert access.binding("USStock").provider == "tiger"
        assert access.binding("HKStock").provider == "tiger"
        assert access.binding("CNStock") is None
        assert market_data.prefix("USStock").startswith("tg:")
        adapter = market_data.resolve("USStock", "", "", lambda route: "native")
        assert isinstance(adapter, feed.TigerFeed)


def test_forthright_binding_keeps_priority_over_tiger(monkeypatch):
    forthright = access.Binding("fd:1:", ("test", 1), "secret", 7, 3, "", "forthright")
    monkeypatch.setattr(
        access, "_read_forthright_bindings",
        lambda uid, version="": {"securities": forthright, ("securities", 3): forthright},
    )
    monkeypatch.setattr(
        access, "_read_tiger_bindings",
        lambda uid, version="": {"tiger": tiger_link(), ("tiger", 11): tiger_link()},
    )
    found = access._read_bindings(7)
    assert found["securities"].provider == "forthright"
    assert found["securities"].prefix.startswith("fd:")


def test_tiger_kline_maps_adjusted_bars_and_falls_back(monkeypatch):
    bars = pd.DataFrame([
        {"symbol": "SPY", "time": 1704186000000, "open": 10, "high": 11, "low": 9, "close": 10.5, "volume": 100},
        {"symbol": "SPY", "time": 1704272400000, "open": 10.5, "high": 12, "low": 10, "close": 11, "volume": 120},
    ])
    client = Mock()
    client.get_bars_by_page.return_value = bars
    monkeypatch.setattr(feed, "quote_client", lambda binding: client)
    fallback = Mock()
    fallback.get_kline.return_value = [{"time": 1, "open": 1, "high": 1, "low": 1, "close": 1, "volume": 1}]
    provider = feed.TigerFeed(tiger_link(), "USStock", lambda: fallback)

    rows = provider.get_kline("SPY", "1d", 10)
    assert [row["close"] for row in rows] == [10.5, 11]
    assert all(row["source"] == "tiger" for row in rows)
    client.get_bars_by_page.assert_called_once()
    assert client.get_bars_by_page.call_args.kwargs["right"] == "br"

    client.get_bars_by_page.side_effect = RuntimeError("quota")
    assert provider.get_kline("SPY", "1d", 10)[0]["time"] == 1
    fallback.get_kline.assert_called_once()


def test_tiger_raw_history_uses_unadjusted_prices_and_corporate_actions(monkeypatch):
    bars = pd.DataFrame([
        {"time": 1704430800000, "open": 100, "high": 101, "low": 99, "close": 100, "volume": 1000},
        {"time": 1704517200000, "open": 50, "high": 51, "low": 49, "close": 50, "volume": 2000},
        {"time": 1704776400000, "open": 51, "high": 52, "low": 50, "close": 51, "volume": 1500},
    ])
    splits = pd.DataFrame([{
        "symbol": "SPY", "from_factor": 1.0, "to_factor": 2.0, "ratio": 0.5,
        "execute_date": "2024-01-06",
    }])
    dividends = pd.DataFrame([{
        "symbol": "SPY", "amount": 0.5, "execute_date": "2024-01-09",
    }])
    client = Mock()
    client.get_bars_by_page.return_value = bars
    client.get_corporate_split.return_value = splits
    client.get_corporate_dividend.return_value = dividends
    monkeypatch.setattr(feed, "quote_client", lambda binding: client)
    provider = feed.TigerFeed(tiger_link(), "USStock", lambda: None)

    frame = provider.get_raw_equity_history("SPY", "1d", "2024-01-05", "2024-01-09")
    assert list(frame["close"]) == [100.0, 50.0, 51.0]
    assert list(frame["split_ratio"]) == [1.0, 2.0, 1.0]
    assert list(frame["cash_dividend"]) == [0.0, 0.0, 0.5]
    assert client.get_bars_by_page.call_args.kwargs["right"] == "nr"
    assert frame.attrs["price_source"] == "tiger"


def test_tiger_raw_history_falls_back_to_yahoo_when_quote_fails(monkeypatch):
    client = Mock()
    client.get_bars_by_page.side_effect = RuntimeError("no permission")
    monkeypatch.setattr(feed, "quote_client", lambda binding: client)
    called = {}

    def fake_yahoo(market, symbol, timeframe, start, end, **kwargs):
        called["args"] = (market, symbol, timeframe)
        frame = pd.DataFrame(
            {"open": [1.0], "high": [1.0], "low": [1.0], "close": [1.0], "volume": [1.0],
             "split_ratio": [1.0], "cash_dividend": [0.0]},
            index=pd.DatetimeIndex(["2024-01-05"]),
        )
        return frame

    monkeypatch.setattr("app.services.strategy_v2.equity_data._fetch_raw_frame", fake_yahoo)
    provider = feed.TigerFeed(tiger_link(), "USStock", lambda: None)
    frame = provider.get_raw_equity_history("SPY", "1d", "2024-01-05", "2024-01-05")
    assert called["args"] == ("USStock", "SPY", "1d")
    assert float(frame["close"].iloc[0]) == 1.0


def test_uvxy_reverse_split_maps_to_fractional_ratio():
    assert feed._split_ratio({"from_factor": 5.0, "to_factor": 1.0, "ratio": 5.0}) == 0.2


def test_hk_symbol_is_zero_padded_for_tiger():
    assert feed.tiger_symbol("HKStock", "700") == "00700"
    assert feed.tiger_symbol("USStock", "BRK-B") == "BRK.B"


def test_read_tiger_bindings_requires_complete_credentials(monkeypatch):
    from app.utils import trading_venue_visibility

    monkeypatch.setattr(trading_venue_visibility, "is_trading_venue_enabled", lambda venue: venue == "tiger")
    monkeypatch.setattr(access, "_credential_rows", lambda uid, exchange_id: [
        {"id": 11, "encrypted_config": "good"},
        {"id": 12, "encrypted_config": "bad"},
    ])
    monkeypatch.setattr(
        "app.utils.credential_crypto.decrypt_credential_blob",
        lambda blob: json.dumps({
            "tiger_id": "tid", "account_id": "acc", "private_key": "key", "environment": "paper",
        } if blob == "good" else {"tiger_id": "tid"}),
    )
    found = access._read_tiger_bindings(7)
    assert found["tiger"].credential_id == 11
    assert found["tiger"].provider == "tiger"
    assert ("tiger", 12) not in found


def test_binding_is_pinned_across_accounts_and_resets_on_scope_exit(monkeypatch):
    fd = access.Binding("fd:1:", ("test", 1), "secret", 7, 3)
    monkeypatch.setattr(access, "_read_forthright_bindings",
                        lambda uid, version="": {"securities": fd, ("securities", 3): fd})
    monkeypatch.setattr(access, "_read_tiger_bindings",
                        lambda uid, version="": {"tiger": tiger_link(), ("tiger", 11): tiger_link()})
    monkeypatch.setattr(access, "_bindings", access._read_bindings)
    with access.market_owner(7):
        assert access.binding("USStock") == fd
        for broker, cid, expected in [("tiger", 11, tiger_link()), ("forthright", 3, fd),
                                      ("tiger", 3, None), ("alpaca", 19, None), ("", 0, None)]:
            with access.market_owner(7, account=dict(exchange_id=broker, credential_id=cid)):
                assert access.binding("USStock") == expected
                assert market_data.prefix("HKStock") == (expected.prefix if expected else "")
                assert access.binding("USStock", credential_id=89) is None
        assert access.binding("USStock") == fd


def test_tiger_native_hk_quotes_and_timeframes(monkeypatch):
    client = Mock()
    client.get_stock_briefs.return_value = pd.DataFrame([
        dict(symbol="00700", latest_price=480, latest_time=1704430800000),
        dict(symbol="00939", latest_price=8, latest_time=None),
    ])
    monkeypatch.setattr(feed, "quote_client", lambda binding: client)
    source = feed.TigerFeed(tiger_link(), "HKStock", None)
    result = source.snapshots(["700.HK", "939.HK"])
    assert list(result) == ["700.HK"]
    assert result["700.HK"]["quote_time"] == 1704430800
    client.get_stock_briefs.assert_called_once_with(symbols=["00700", "00939"])
    for tf, period in (("1M", "month"), ("1m", "1min"), ("4H", "4hour")):
        assert feed._PERIOD[feed._normalize_timeframe(tf)] == period


def test_tiger_out_of_order_quotes_and_missing_members_are_isolated(monkeypatch):
    client = Mock()
    client.get_stock_briefs.return_value = pd.DataFrame([
        dict(symbol="BRK.B", latest_price=420, latest_time=1704430800000),
        dict(symbol="BRK.B", latest_price=400, latest_time=1704420000000),
        dict(symbol="V", latest_price=200, latest_time="invalid"),
        dict(symbol="RTX", latest_price=90, latest_time=1704430800000),
    ])
    monkeypatch.setattr(feed, "quote_client", lambda binding: client)
    public = Mock()
    public.get_regular_tickers.return_value = {"V": {"last": 220}, "BRK-B": {"last": 999}}
    provider = feed.TigerFeed(tiger_link(), "USStock", lambda: public)
    ticks = provider.get_regular_tickers(["BRK-B", "V"])
    assert set(ticks) == {"BRK-B", "V"}
    assert ticks["BRK-B"]["last"] == 420
    assert ticks["V"]["last"] == 220
    public.get_regular_tickers.assert_called_once_with(["V"])


def test_quote_client_connection_isolated_by_account(monkeypatch):
    from app.services.openapi_brokers import tiger

    both = Barrier(2)

    def connect(config, *, is_grab_permission):
        assert is_grab_permission is False
        both.wait(timeout=5)
        return object()

    factory = Mock(side_effect=connect)
    monkeypatch.setitem(sys.modules, "tigeropen.quote.quote_client", SimpleNamespace(QuoteClient=factory))
    monkeypatch.setattr(tiger, "build_tiger_open_config", lambda config: config)
    monkeypatch.setattr(feed, "_CLIENTS", feed.OrderedDict())
    monkeypatch.setattr("app.utils.credential_crypto.decrypt_credential_blob",
                        lambda blob: json.dumps(dict(tiger_id="test", account_id=blob, private_key="dummy")))
    links = [access.Binding(f"tg:{cid}:", (), f"account-{cid}", 7, cid, provider="tiger") for cid in (11, 12)]
    with ThreadPoolExecutor(2) as pool:
        a, b = pool.map(feed.quote_client, links)
    assert a is not b
    assert feed.quote_client(links[0]) is a
    assert feed.quote_client(links[1]) is b
    assert sorted(call.args[0].account_id for call in factory.call_args_list) == ["account-11", "account-12"]


def test_hk_corporate_actions_use_local_session_date_and_raw_labels(monkeypatch):
    client = Mock()
    client.get_bars_by_page.return_value = pd.DataFrame([
        dict(symbol="00700", time=int(pd.Timestamp("2024-01-05", tz="Asia/Hong_Kong").timestamp() * 1000),
             open=10, high=12, low=9, close=11, volume=100),
    ])
    client.get_corporate_split.return_value = pd.DataFrame()
    client.get_corporate_dividend.return_value = pd.DataFrame([
        dict(symbol="00700", execute_date="2024-01-05", amount=0.25),
    ])
    monkeypatch.setattr(feed, "quote_client", lambda binding: client)
    public = Mock()
    provider = feed.TigerFeed(tiger_link(), "HKStock", lambda: public)
    result = provider.get_raw_equity_history("700.HK", "1d", "2024-01-04", "2024-01-05")
    assert result.loc[pd.Timestamp("2024-01-04 16:00"), "cash_dividend"] == 0.25
    public.get_raw_equity_history.assert_not_called()
    client.get_corporate_dividend.side_effect = TimeoutError()
    assert provider.get_raw_equity_history("700.HK", "1d", "2024-01-04", "2024-01-05") is public.get_raw_equity_history.return_value
    public.get_raw_equity_history.assert_called_once_with("700.HK", "1d", "2024-01-04", "2024-01-05")


def test_tiger_chart_never_returns_another_instrument_or_duplicate_bar(monkeypatch):
    client = Mock()
    bar = dict(time=1704430800000, open=10, high=12, low=9, close=11, volume=101)
    client.get_bars_by_page.return_value = pd.DataFrame([
        dict(bar, symbol="BRK.B"), dict(bar, symbol="BRK.B"),
        dict(bar, symbol="META", time=1704517200000),
    ])
    monkeypatch.setattr(feed, "quote_client", lambda binding: client)
    provider = feed.TigerFeed(tiger_link(), "USStock", None)
    rows = provider.get_kline("BRK-B", "1d", 10)
    assert len(rows) == 1 and rows[0]["time"] == 1704412800
    assert provider.get_kline("SPY", "1d", 10) == []


@pytest.mark.parametrize("problem", [
    "wrong_bar", "wrong_split", "wrong_dividend", "invalid_split", "invalid_dividend",
    "unknown_date", "stale_history", "conflicting_bars",
])
def test_unusable_tiger_history_falls_back_as_one_series(monkeypatch, problem):
    client = Mock()
    bar = dict(symbol="SPY", time=1704430800000, open=10, high=12, low=9, close=11, volume=101)
    split = dict(symbol="SPY", execute_date="2024-01-05", ratio=0.5)
    dividend = dict(symbol="SPY", execute_date="2024-01-05", amount=0.25)
    bars = [bar]
    if problem == "wrong_bar":
        bar["symbol"] = "META"
    elif problem == "wrong_split":
        split["symbol"] = "META"
    elif problem == "wrong_dividend":
        dividend["symbol"] = "META"
    elif problem == "invalid_split":
        split["ratio"] = float("nan")
    elif problem == "invalid_dividend":
        dividend["amount"] = float("nan")
    elif problem == "unknown_date":
        dividend["execute_date"] = None
    elif problem == "conflicting_bars":
        bars.append(dict(bar, close=12))
    client.get_bars_by_page.return_value = pd.DataFrame(bars)
    client.get_corporate_split.return_value = pd.DataFrame([split])
    client.get_corporate_dividend.return_value = pd.DataFrame([dividend])
    monkeypatch.setattr(feed, "quote_client", lambda binding: client)
    public = Mock(return_value=pd.DataFrame({"close": [99]}))
    monkeypatch.setattr("app.services.strategy_v2.equity_data._fetch_raw_frame", public)
    provider = feed.TigerFeed(tiger_link(), "USStock", lambda: None)
    end = "2024-02-05" if problem == "stale_history" else "2024-01-05"
    result = provider.get_raw_equity_history("SPY", "1d", "2024-01-05", end)
    assert result is public.return_value
    public.assert_called_once_with("USStock", "SPY", "1d", "2024-01-05", end)

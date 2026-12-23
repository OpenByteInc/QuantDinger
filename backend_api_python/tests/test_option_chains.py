import json
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock

import pandas as pd
import pytest
import requests

from app.research import option_chains as chains
from app.research.option_metrics import option_summary


def _session(monkeypatch, *payloads):
    factory = MagicMock()
    monkeypatch.setattr(chains.requests, "Session", factory)
    session = factory.return_value.__enter__.return_value
    responses = []
    for data in payloads:
        response = MagicMock()
        response.__enter__.return_value = response
        response.status_code = 203 if data.get("s") else 200
        response.iter_content.return_value = [json.dumps(data).encode()]
        responses.append(response)
    session.get.side_effect = responses
    return session


def _at(day, hour=21):
    return int(datetime.fromisoformat(day).replace(tzinfo=timezone.utc, hour=hour).timestamp())


@pytest.mark.parametrize("symbol,coin", [("BTC/USDT", "BTC"), ("ETH", "ETH")])
def test_deribit_filters_contracts_and_uses_spot_index(monkeypatch, symbol, coin):
    ts = _at("2026-12-18") * 1000
    raw = {"instrument_name": f"{coin}-15JAN27-2000-P", "creation_timestamp": ts,
           "base_currency": coin, "quote_currency": coin, "bid_price": .01, "ask_price": .012,
           "volume": 0, "mark_iv": 49.25, "open_interest": 3.5, "underlying_price": 2050}
    rows = [raw, dict(raw, instrument_name=f"{coin}-15JAN27-2000-C"),
            dict(raw, quote_currency="USDC"), dict(raw, creation_timestamp=ts - 150_000),
            dict(raw, instrument_name=f"{coin}-31FEB27-2000-P"), dict(raw, instrument_name="SWAP")]
    session = _session(monkeypatch, {"usOut": ts * 1000, "result": {"index_price": 1990}}, {"result": rows})
    result = chains.fetch_crypto_options(symbol)
    assert len(result["rows"]) == 2
    assert result["spot"] == 1990 and result["open_interest_unit"] == coin
    assert result["open_interest_delay_hours"] == 8 and result["volume_window_hours"] == 24
    assert result["as_of"] == "2026-12-18T21:00:00+00:00"
    assert result["rows"][0] == {"side": "put", "strike": 2000, "expiry": "2027-01-15",
                                 "iv_pct": 49.25, "bid": .01, "ask": .012, "volume": 0, "open_interest": 3.5}
    assert session.get.call_count == 2
    assert session.get.call_args.kwargs["params"] == {"currency": coin, "kind": "option"}
    assert all(c.args[0].startswith("https://www.deribit.com/api/v2/public/") and not c.kwargs["allow_redirects"]
               for c in session.get.call_args_list)


def test_deribit_rejects_testnet_and_wrong_assets_without_fallback(monkeypatch):
    session = _session(monkeypatch, {"testnet": True, "result": {"index_price": 50000}})
    for symbol in ("BTC/ETH", "ETHX", "SOL", "BTC/USDT?other", "https://example.org/ETH"):
        assert not chains.fetch_crypto_options(symbol)
    session.get.assert_not_called()
    assert not chains.fetch_crypto_options("BTC")
    session.get.assert_called_once()


def test_deribit_skips_unsynchronised_option_books(monkeypatch):
    ts = _at("2026-12-18") * 1000
    raw = {"instrument_name": "BTC-15JAN27-2000-P", "creation_timestamp": ts - 3600_000,
           "base_currency": "BTC", "quote_currency": "BTC", "mark_iv": 55}
    _session(monkeypatch, {"usOut": ts * 1000, "result": {"index_price": 1990}}, {"result": [raw]})
    assert not chains.fetch_crypto_options("BTC")


def _marketdata():
    return {"s": "ok", "underlying": ["AAPL"] * 4, "underlyingPrice": [125] * 4,
            "updated": [_at("2026-12-17")] * 4, "strike": [125] * 4,
            "side": ["call", "put"] * 2, "bid": [2] * 4, "ask": [2.3] * 4,
            "expiration": [_at("2027-01-15")] * 2 + [_at("2027-01-29")] * 2,
            "optionSymbol": [f"AAPL{expiry}{side}00125000" for expiry in ("270115", "270129") for side in "CP"],
            "iv": [.24, .25, .29, .31], "volume": [10, 5, 2, 3], "openInterest": [40, 30, 0, None]}


def test_marketdata_is_explicit_historical_only_and_preserves_close(monkeypatch):
    session = _session(monkeypatch, _marketdata())
    monkeypatch.delenv("MARKETDATA_API_TOKEN", raising=False)
    assert not chains.fetch_marketdata_options("AAPL")
    monkeypatch.setenv("MARKETDATA_API_TOKEN", "test-token")
    assert not chains.fetch_marketdata_options("AAPL/../")
    session.get.assert_not_called()
    chain = chains.fetch_marketdata_options("AAPL")
    assert "test-token" not in str(chain)
    assert chain["rows"][2]["open_interest"] == 0 and "open_interest" not in chain["rows"][3]
    session.get.assert_called_once()
    args, kwargs = session.get.call_args
    assert args == ("https://api.marketdata.app/v1/options/chain/AAPL/",)
    assert kwargs["params"] == {"mode": "historical", "dte": "20,30,40"}
    assert kwargs["headers"] == {"Authorization": "Bearer test-token"} and not kwargs["allow_redirects"]
    summary = option_summary("USStock", chain, datetime(2026, 12, 18, tzinfo=timezone.utc))
    assert summary["put_call_open_interest_ratio"] == .75 and summary["put_call_volume_ratio"] == .5
    assert summary["nearest_atm_implied_volatility_pct"] == 24.5
    assert 24.5 < summary["iv_30d_pct"] < 30


def test_marketdata_rejects_misaligned_or_mixed_sessions():
    data = _marketdata()
    assert not chains._marketdata_chain("TSLA", data)
    assert not chains._marketdata_chain("AAPL", dict(data, volume=[1]))
    assert not chains._marketdata_chain("AAPL", dict(data, underlyingPrice=[125, 126, 125, 125]))
    data["updated"][1] -= 86400
    assert not chains._marketdata_chain("AAPL", data)


def test_marketdata_discards_authenticated_request_on_failure(monkeypatch):
    session = _session(monkeypatch)
    monkeypatch.setenv("MARKETDATA_API_TOKEN", "test-token")
    response = requests.Response()
    response.status_code = 429
    session.get.side_effect = requests.HTTPError("test-token", response=response, request=Mock())
    with pytest.raises(requests.HTTPError) as caught:
        chains.fetch_marketdata_options("AAPL")
    assert caught.value.request is None and caught.value.response.status_code == 429
    assert "test-token" not in str(caught.value)


@pytest.fixture
def ticker(monkeypatch):
    import yfinance
    from app.data_providers import us_research

    monkeypatch.setattr(us_research, "_configure_yfinance_cache", lambda _: None)
    ticker = Mock(options=("2026-12-18", "2027-01-08", "2027-01-15", "2027-01-22", "2027-01-29"))
    monkeypatch.setattr(yfinance, "Ticker", lambda _: ticker)
    return ticker


def test_yahoo_selects_expiries_around_30_days_and_preserves_contract_identity(ticker):
    def chain(day="2026-12-18"):
        root = "PCAR" + day[2:].replace("-", "")
        raw = {"strike": 100, "contractSize": "REGULAR", "currency": "USD",
               "bid": 1.25, "ask": 1.3, "volume": 40, "openInterest": 72, "impliedVolatility": .195}
        calls = pd.DataFrame([dict(raw, contractSymbol=root + "C00100000"),
                              dict(raw, contractSymbol="ZZZ" + root[4:] + "C00100000"),
                              dict(raw, contractSymbol=root + "C00110000"),
                              dict(raw, contractSymbol=root + "C00100000", contractSize="MINI")])
        puts = pd.DataFrame([dict(raw, contractSymbol=root + "P00100000"),
                             dict(raw, contractSymbol=root + "P00090000", strike=90, impliedVolatility=.00001,
                                  openInterest=float("nan"))])
        return SimpleNamespace(calls=calls, puts=puts, underlying={"symbol": "PCAR", "currency": "USD",
                               "regularMarketTime": _at("2026-12-17"), "regularMarketPrice": 101})

    ticker.option_chain.side_effect = chain
    result = chains.fetch_us_options("pcar")
    assert len(result["rows"]) == 6 and result["rows"][0]["iv_pct"] == 19.5
    assert "iv_pct" not in result["rows"][2] and "open_interest" not in result["rows"][2]
    assert [call.args for call in ticker.option_chain.call_args_list] == [(), ("2027-01-15",), ("2027-01-22",)]
    assert result["as_of"] == "2026-12-17T21:00:00+00:00"
    assert result["as_of_basis"] == "underlying_quote_time"
    json.dumps(result, allow_nan=False)


def test_yahoo_rate_limit_forwards_429_and_unknown_symbols_make_no_calls(ticker):
    from yfinance.exceptions import YFRateLimitError

    assert not chains.fetch_us_options("AAPL?")
    ticker.option_chain.assert_not_called()
    ticker.option_chain.side_effect = YFRateLimitError()
    with pytest.raises(requests.HTTPError) as caught:
        chains.fetch_us_options("AAPL")
    assert caught.value.response.status_code == 429
    ticker.option_chain.assert_called_once()


def test_yahoo_unsupported_chain_or_busy_worker_does_not_queue_more_requests(ticker):
    ticker.option_chain.return_value = SimpleNamespace(underlying=None)
    with chains._YAHOO_LOCK:
        assert not chains.fetch_us_options("AAPL")
    ticker.option_chain.assert_not_called()
    assert not chains.fetch_us_options("AAPL")
    ticker.option_chain.assert_called_once()

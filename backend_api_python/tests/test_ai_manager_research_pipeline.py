"""Exercise the actual model boundary with offline quotes, reports and responses."""
import json
import time
from contextlib import nullcontext
from datetime import datetime, timezone
from unittest.mock import Mock

import pytest

from app.research import equity_client
from app.services import ai_allocation, ai_manager, ai_token_meter, llm
from app.services import ai_manager_market as market
from app.services import ai_manager_research as research
from app.services import ai_manager_sources as sources
from app.services.ai_investment import validate
from app.services.ai_manager_evidence import compact, project, receipts
from app.services.ai_manager_technical import indicators, normalized_bars
from app.services.copilot_agent import model_context
from app.services.market import hk_board_lots


@pytest.fixture(autouse=True)
def research_policy(monkeypatch):
    monkeypatch.setenv("RESEARCH_ENABLED", "true")
    monkeypatch.setenv("RESEARCH_EGRESS_APPROVED", "true")
    monkeypatch.setenv("RESEARCH_MARKETS", "USStock,HKStock,Crypto")
    monkeypatch.setenv("RESEARCH_ENTRIES", "professional")


def bars(n=96):
    return [dict(time=1700000000 + 86400*i, open=100+i, high=102+i, low=99+i, close=101+i, volume=10)
            for i in range(n)]


@pytest.mark.parametrize("status", ["ready", "partial", "unavailable", "stale", "pending"])
def test_refresh_reuses_existing_budget_and_preserves_original_on_failure(monkeypatch, status):
    a, b = "USStock:AAPL", "USStock:NVDA"
    old = (a, "snapshot")
    fresh = (b, "snapshot")
    first = {old: (dict(status="stale", snapshot_id="old"), []),
             fresh: (dict(status="ready", snapshot_id="current"), [])}
    gather = Mock(side_effect=[first, {old: (dict(status=status, snapshot_id="new"), [])}])
    monkeypatch.setattr(sources, "gather", gather)
    result = sources.collect([a, b], 7)
    assert result[a]["snapshot_id"] == ("new" if status in ("ready", "partial") else "old")
    assert result[b]["snapshot_id"] == "current"
    assert set(gather.call_args.args[1]) == {old}
    assert gather.call_args.kwargs["timeout"] <= 2.5


@pytest.mark.parametrize("elapsed", [13.75, 14, 15])
def test_pending_snapshot_respects_total_deadline(monkeypatch, elapsed):
    key = "HKStock:00700.HK"
    timer = Mock()
    timer.monotonic.side_effect = [0, elapsed]
    monkeypatch.setattr(sources, "time", timer)
    gather = Mock(side_effect=[{(key, "snapshot"): ({"status": "pending"}, [])}, {}])
    monkeypatch.setattr(sources, "gather", gather)
    result = sources.collect([key], 7)
    assert result[key]["status"] == "pending" and "snapshot" in result[key]["missing"]
    expected = [14, 14 - elapsed] if elapsed < 14 else [14]
    assert [call.kwargs["timeout"] for call in gather.call_args_list] == expected


def test_cooldown_omits_only_failed_optional_reads(monkeypatch):
    a, b = "USStock:AAPL", "USStock:NVDA"
    gather = Mock(return_value={})
    monkeypatch.setattr(sources, "gather", gather)
    result = sources.collect([a, b], 7, {(a, "snapshot"): "unavailable", (a, "valuation"): "empty"})
    jobs = gather.call_args.args[1]
    assert (a, "snapshot") not in jobs and (a, "valuation") not in jobs
    assert (a, "1d") in jobs and (b, "snapshot") in jobs
    assert result[a]["snapshot_paused"] and "snapshot" in result[a]["missing"]


def test_technical_uses_ordered_deduplicated_samples_and_requires_valid_inputs():
    data = bars()
    clean = normalized_bars([{"time": 1, "close": "nan"}, *reversed(data), data[-1]])
    assert clean == data
    stats = indicators(clean)
    assert stats["bars"] == 96 and stats["rsi14"] == 100
    assert stats["atr14"] == 3 and stats["cmf20_proxy"] == pytest.approx(1/3)
    assert stats["macd_12_26"] == stats["signal9"] == 7
    assert stats["ema20"] == stats["boll_mid20"] == 186.5
    assert stats["ema60"] == 166.5
    assert {"k9", "d9", "j9", "boll_upper20", "boll_lower20"} <= stats.keys()
    assert "rsi14" not in indicators(clean[:14])
    clean[-1]["volume"] = float("nan")
    assert "cmf20_proxy" not in indicators(clean)
    clean[-1]["high"] = 0
    assert "atr14" not in indicators(clean)


def report():
    return dict(financial_periods=[dict(period_end=f"{year}-12-31", currency="USD", source="SEC",
                                         total_revenue=year*10, net_income=year) for year in range(2025, 2017, -1)],
                fundamental=dict(profit_margin=0, field_metadata={"profit_margin": {"unit": "percent"}},
                                 financial_statements={"latest_annual": {"cash_flow": {"free_cash_flow": 234}}}),
                news=[dict(headline="News", summary="x"*1200, source="local")],
                events=[dict(headline="Filing", form="10-K")], macro_series=[dict(metric="CPI")])


def test_structured_financials_survive_long_prose_and_compression():
    result = project(report())
    assert len(json.dumps(result)) > 900
    assert result["financial_periods"][-1]["total_revenue"] == 20180
    assert result["fundamental"]["profit_margin"] == 0
    assert result["fundamental"]["basis"]["profit_margin"]["unit"] == "percent"
    assert result["fundamental"]["latest_annual"]["cash_flow"]["free_cash_flow"] == 234
    assert result["events"][0]["form"] == "10-K"
    result["derivatives"] = {"metrics": {"funding_rate": {"value": 0, "unit": "percent"}}}
    assert compact(result, 2)["derivatives"]["metrics"]["funding_rate"]["value"] == 0
    assert compact(result, 1)["financial_periods"][1]["period_end"] == "2024-12-31"


@pytest.fixture
def review(monkeypatch):
    inputs = []
    monkeypatch.setattr(model_context, "model_context", lambda *_: nullcontext())
    monkeypatch.setattr(model_context, "selection", lambda: {})
    monkeypatch.setattr(ai_token_meter, "billing_actor", lambda *a, **kw: nullcontext())
    monkeypatch.setattr(ai_manager, "_remaining_budget", lambda *a: None)
    monkeypatch.setattr(ai_manager, "overview", lambda *a: {})
    monkeypatch.setattr(research, "_read", lambda *a: dict(status="ready", items=[{"title": "fixture"}]))
    monkeypatch.setattr(sources, "bars", lambda asset, tf: bars(260 if tf == "1d" else 96))
    monkeypatch.setattr(sources, "_crypto_news", lambda *a: [dict(headline="news")])
    monkeypatch.setattr(sources, "_flows", lambda *a: dict(onchain_exchange_netflow={"unit": "BTC"}))
    monkeypatch.setattr(sources, "_book", lambda venue, sym: dict(venue=venue, spread_bps=2))
    monkeypatch.setattr(sources, "_derivatives", lambda *a: dict(source="gate_public"))
    monkeypatch.setattr(sources, "_southbound", lambda *a: dict(holding_change_shares_1d=-10))
    monkeypatch.setattr(sources, "_profile", lambda *a: dict(sector="Technology", trailingPE=25))
    monkeypatch.setattr(equity_client, "read_crypto_options", lambda *a: dict(iv_30d_pct=30))
    monkeypatch.setattr(equity_client, "enabled", lambda *a: True)
    monkeypatch.setattr(equity_client, "read", lambda m, s, *a: dict(status="ready", data=dict(
        report(), market=m, symbol=s, research_evidence={"id": "s1"}, price={"price": 100},
        collected_at=datetime.now(timezone.utc).isoformat(), sec_filings=[dict(headline="Filing")])))
    monkeypatch.setattr(market, "_market_reads", lambda *_: dict(indices={"series": {"^GSPC": {
        "date": "2025-01-02", "change_1_pct": 2}}}, crypto_fear_greed={"value": 30}))
    monkeypatch.setattr(hk_board_lots, "research_lots", lambda keys: dict.fromkeys(keys, 100))

    def answer(messages, **kwargs):
        data = json.loads(messages[1]["content"])
        inputs.append(data)
        if "universe" in data:
            size = 12 if len(data["universe"]) > 100 else 1
            resp = dict(research=[row[0] for row in data["universe"][:size]], thesis="Investigate")
        else:
            resp = dict(outlook="Wait", targets=[dict(symbol=k, pct="hold", reason="Wait")
                                                 for k in data["required_symbols"]], watch={}, review_minutes=60)
        return json.dumps(dict(resp, decision_id=data["decision_id"]))

    monkeypatch.setattr(llm, "LLMService", lambda **kw: Mock(call_llm_api=answer))

    def run(m, names, *, delayed=False, pool=False, journal=None, recall=None):
        inputs.clear()
        cfg = validate(dict(name="fixture", mode="signal", model="fixture", market=m, frequency="adaptive",
                            capital=100000, symbols=names, drawdown=10))
        cfg["channel"] = "stub"
        if m == "Crypto":
            cfg["instruments"] = [f"Crypto:{n}@okx:spot" for n in names]
        keys = cfg["instruments"]
        if pool:
            cfg.update(pool_id=42, instruments=[])
        obs = dict(equity=100000, weights={}, entry={}, trigger="initial", previous={}, prices=dict.fromkeys(keys, 100),
                   features={k: {"close": 100, "vol": 2, "date": "2025-01-02", "1": 4} for k in keys},
                   eligible=keys, pool_members=keys, close_only=keys if delayed else [], requested_at=time.time())
        if journal is not None:
            obs.update(journal=journal, recall=recall)
        return ai_allocation.decide(1, cfg, obs, "mock"), inputs
    return run


@pytest.mark.parametrize("m,s", [("Crypto", "BTC/USDT"), ("USStock", "AAPL"), ("HKStock", "00700.HK")])
def test_one_name_is_researched_directly_with_scoped_references(review, m, s):
    result, inputs = review(m, [s])
    assert len(inputs) == 1 and "universe" not in inputs[0]
    body = inputs[0]
    assert len(body["required_symbols"]) == 1
    key = body["required_symbols"][0]
    item = body["instruments"][key]
    info = item["research"]
    assert set(info["technical"]) == {"15m", "1H", "4H", "1d"}
    assert info["daily_sma"]["250"] == 235.5
    assert len(info["daily_close_volume"]) == 30
    assert body["market_context"]["eligible_breadth"]["1"]["advancing_pct"] == 100
    assert body["portfolio"]["limits_pct"]["drawdown"] == 10
    assert receipts.get() is None
    receipt, = result["input_receipts"]
    assert receipt["stage"] == "allocate" and len(receipt["sha256"]) == 64
    assert sorted(info) == receipt["research"][key]
    if m == "Crypto":
        assert info["spot_book"]["venue"] == "okx"
        assert info["derivatives"]["source"] == "gate_public"
        assert info["options"]["iv_30d_pct"] == 30 and info["flows"]
    else:
        assert info["snapshot_id"] == "s1" and len(info["financial_periods"]) == 8
        assert "valuation" in info and "events" in info
        assert body["findings"][0]["topic"] == "valuation"
        if m == "HKStock":
            assert info["southbound"] and item["board_lot"]["shares"] == 100
        else:
            assert info["relative"]["vs_benchmark_1_pp"] == 2


@pytest.mark.parametrize("m,names", [("USStock", ["AAPL", "NVDA"]), ("Crypto", ["BTC/USDT", "ETH/USDT"])])
def test_screen_then_review_only_selected_names(review, m, names):
    result, inputs = review(m, names, pool=m == "USStock")
    screen, final = inputs
    assert [x["stage"] for x in result["input_receipts"]] == ["screen", "allocate"]
    assert len(screen["universe"]) == 2
    assert final["required_symbols"] == [screen["universe"][0][0]]
    assert final["available_for_research"] == [screen["universe"][1][0]]


@pytest.mark.parametrize("m", ["HKStock", "Crypto"])
def test_1200_name_review_keeps_research_and_limits_after_screening(review, m):
    names = [f"{i:05}.HK" if m == "HKStock" else f"TEST{i}/USDT" for i in range(1, 1201)]
    result, inputs = review(m, names, pool=m == "HKStock")
    screens, final = inputs[:-1], inputs[-1]
    seen = [row[0] for screen in screens for row in screen["universe"]]
    assert len(seen) == len(set(seen)) == 1200
    assert len(final["instruments"]) == 24 and final["available_for_research"] == []
    assert final["portfolio"]["limits_pct"]["drawdown"] == 10
    assert result["input_receipts"][-1]["compression"] < 4
    for asset in final["instruments"].values():
        assert len(asset["research"]["technical"]) == 4
        if m == "HKStock":
            assert asset["research"]["financial_periods"] and asset["board_lot"]["shares"] == 100
        else:
            assert asset["research"]["spot_book"]["venue"] == "okx"
            assert asset["research"]["derivatives"]["source"] == "gate_public"


def test_missing_sources_do_not_create_executable_quotes(review, monkeypatch):
    monkeypatch.setattr(sources, "bars", lambda *a: [])
    monkeypatch.setattr(sources, "_book", lambda *a: 1/0)
    monkeypatch.setattr(market, "_market_reads", lambda *_: 1/0)
    _, inputs = review("Crypto", ["ETH/USDT"], delayed=True)
    item, = inputs[0]["instruments"].values()
    assert item["close_only"] and item["research"]["history_source"] == "unavailable"
    assert "spot_book" in item["research"]["missing"]
    assert inputs[0]["market_context"]["status"] == "unavailable"


def test_screen_splits_large_pool_without_losing_or_repeating_members(monkeypatch):
    seen = []
    rows = [[f"USStock:TEST{i}", 123.45, "2025-01-01", 120, 1, 5, 20, 3.5, 1.3] for i in range(1200)]

    def ask(uid, cfg, key, stage, instruction, data):
        msg = ai_manager._review_messages(instruction, data, 27000)
        batch = json.loads(msg[1]["content"])["universe"]
        seen.extend(x[0] for x in batch)
        return dict(research=[batch[0][0]], thesis="Check")

    monkeypatch.setattr(ai_manager, "_ask", ask)
    desk = research.ResearchDesk("USStock", time.time())
    result = ai_manager._screen(1, {}, "x", "Select", {"universe": rows}, desk)
    assert len(seen) == 1200 and set(seen) == {x[0] for x in rows}
    assert result["research"] == [rows[i][0] for i in (0, 1, 2, 3)]


def test_matched_sessions_and_positive_sector_multiples_only():
    dated = {"date": "2025-01-02", "change_5_pct": 3}
    indices = {"^GSPC": {"date": "2025-01-03", "change_5_pct": 80, "prior": dated}, "XLK": dated}
    facts = {k: dict(history={"date": "2025-01-02", "5": 5},
                     research={"valuation": dict(sector="Technology", trailingPE=p)})
             for k, p in zip("abcde", [30, 15, 25, -10, 0])}
    facts["e"]["history"]["date"] = "2024-01-01"
    market.relative_context("USStock", facts, {"indices": {"series": indices}, "benchmark": "^GSPC"})
    rel = facts["a"]["research"]["relative"]
    assert rel["trailingPE"] == dict(reviewed_sector_peers=2, median=20, premium_pct=50)
    assert rel["vs_benchmark_5_pp"] == rel["vs_sector_5_pp"] == 2
    assert facts["e"]["research"]["relative"] == {"sector_etf": "XLK"}


def test_public_research_respects_opt_out_even_with_cached_data(monkeypatch):
    provider = Mock(return_value={"score": 0, "unknown": float("nan")})
    assert sources.public(provider) == {"score": 0}
    monkeypatch.setenv("RESEARCH_EGRESS_APPROVED", "false")
    assert sources.public(provider) is None
    assert research._read("Crypto:BTC/USDT@binance:spot", "risks") == {"status": "disabled"}
    provider.assert_called_once()


def test_opted_out_market_keeps_technical_data_and_skips_external_research(review, monkeypatch):
    monkeypatch.setenv("RESEARCH_MARKETS", "USStock,HKStock")
    _, inputs = review("Crypto", ["BTC/USDT"])
    item, = inputs[0]["instruments"].values()
    assert "technical" in item["research"]
    assert not {"spot_book", "derivatives", "options", "flows", "news"}.intersection(item["research"])
    assert research.monitored_headlines("Crypto", ["Crypto:BTC/USDT@okx:spot"]) is None


def test_chain_and_derivatives_flow_units_are_independent(monkeypatch):
    from app.services import market_data_collector as mdc

    provider = object.__new__(mdc.MarketDataCollector)
    provider._coinglass_get = Mock(return_value={"data": {"symbol": "BTC", "net_flow_usd_1h": -1200}})
    provider._cryptoquant_get = Mock(return_value={"result": {"data": [{"date": "2025-01-01", "netflow_total": 0}]}})
    monkeypatch.setattr(mdc, "get_market_data_collector", lambda: provider)
    result = sources._flows("BTC")
    assert result["futures_taker_imbalance"]["net_flow_usd_1h"] == -1200
    assert result["onchain_exchange_netflow"]["unit"] == "BTC"
    assert result["onchain_exchange_netflow"]["value"] == 0
    assert not sources._flows("SOL")
    provider._cryptoquant_get.assert_called_once()


def test_gate_keeps_zero_funding_and_uses_latest_liquidations(monkeypatch):
    from app.services import market_data_collector as mdc

    provider = object.__new__(mdc.MarketDataCollector)
    provider._cache_get = Mock(return_value=None)
    provider._cache_set = Mock()
    response = Mock()
    response.json.side_effect = [
        {"funding_rate": 0, "funding_rate_indicative": 0.025},
        [dict(time=172800, open_interest_usd=120, long_liq_usd=0, short_liq_usd=1000),
         dict(time=86400, open_interest_usd=100, long_liq_usd=1200, short_liq_usd=0)]]
    monkeypatch.setattr(mdc, "guarded_binance_request", Mock(return_value=response))
    result = provider._get_gate_public_derivatives("BTC_USDT")
    assert result["funding_rate"] == 0 and result["open_interest_change_24h"] == pytest.approx(20)
    assert result["short_liq_usd"] == 1000 and result["long_liq_usd"] == 0
    assert result["field_metadata"]["short_liq_usd"]["venue"] == "gate"


def test_coin_summary_matches_requested_base_and_distinguishes_taker_ratio():
    from app.services.market_data_collector import MarketDataCollector

    provider = object.__new__(MarketDataCollector)
    provider._coinglass_get = Mock(return_value={"data": [
        dict(symbol="BTC", open_interest_usd=123, avg_funding_rate_by_oi=-0.01,
             long_liquidation_usd_24h=0, long_short_ratio_24h=1.4),
        dict(symbol="ETH", open_interest_usd=456, avg_funding_rate_by_oi=0.5)]})
    result = provider._get_crypto_derivatives_metrics("BTC")
    provider._coinglass_get.assert_called_once_with("/api/futures/coins-markets", {"symbol_list": "BTC"}, ttl_sec=90)
    assert result["open_interest"] == 123 and result["funding_rate_decimal"] == pytest.approx(-0.0001)
    assert result["long_liq_usd"] == 0 and "short_liq_usd" not in result
    assert result["long_short_ratio"] is None and result["taker_buy_sell_ratio_24h"] == 1.4


def test_portfolio_correlations_match_both_dates_and_skip_short_or_flat_history():
    rows = [[i+1, 100+i, 10] for i in range(21)]
    samples = {"a": rows, "b": rows[:10] + rows[11:], "c": rows[:11],
               "d": [[i+1, 10, 5] for i in range(21)]}
    facts = {k: {"research": {"daily_close_volume": v}} for k, v in samples.items()}
    market.relative_context("Crypto", facts, {}, {"a": 25, "c": 20, "d": 10})
    assert facts["b"]["research"]["relative"]["strongest_held_correlations_20d"] == [
        {"holding": "a", "matched_returns": 18, "correlation": 1}]
    assert "relative" not in facts["a"]["research"]
    assert "relative" not in facts["d"]["research"]


@pytest.mark.parametrize("venue", ["binance", "okx", "bybit", "gate", "bitget", "htx"])
def test_crypto_research_cannot_update_execution_book(monkeypatch, venue):
    from app.services.quick_trade import entry_quotes, orderbook

    remembered = Mock()
    monkeypatch.setattr(entry_quotes, "remember_public_book", remembered)
    now = int(time.time() * 1000)
    levels = dict(bids=[[100, 2]], asks=[[101, 3]], ts=now)
    payload = {"okx": {"data": [levels]}, "bitget": {"data": levels}, "htx": {"tick": levels, "ts": now},
               "bybit": {"result": {"b": levels["bids"], "a": levels["asks"], "ts": now}},
               "gate": dict(levels, current=now), "binance": levels}
    response = Mock()
    response.json.return_value = payload[venue]
    monkeypatch.setattr(orderbook, "guarded_binance_request", Mock(return_value=response))
    book = sources._book(venue, "BTC/USDT")
    assert book["bid_notional_usdt"] == 200 and book["ask_notional_usdt"] == 303
    assert book["bid_levels"] == 1 and book["venue"] == venue
    remembered.assert_not_called()
    orderbook.fetch_order_book(Mock(), exchange_id=venue, symbol="BTC/USDT", market_type="spot")
    remembered.assert_called_once()


def test_only_closed_bars_from_selected_product(monkeypatch):
    from app.data_sources.factory import DataSourceFactory
    from app.services.strategy_v2.instruments import parse_instrument

    reader = Mock(return_value=bars(2))
    monkeypatch.setattr(DataSourceFactory, "get_kline", reader)
    asset = parse_instrument("Crypto:ETH/USDT@okx:spot")
    sources.bars(asset, "4H")
    reader.assert_called_once_with("Crypto", "ETH/USDT", "4H", 96, closed_only=True,
                                   exchange_id="okx", market_type="spot")


def test_material_crypto_news_requires_watched_symbol_and_recent_date(monkeypatch):
    key = "Crypto:BTC/USDT@binance:spot"
    today = datetime.now(timezone.utc).date().isoformat()
    monkeypatch.setattr(sources, "_crypto_news", lambda s: [
        dict(headline="BTC ETF filing", datetime=today), dict(headline="Opinion", datetime=today),
        dict(headline="Old hack", datetime="2021-01-01")])
    assert research.monitored_headlines("Crypto", [key]) == [[key, today, "news", "BTC ETF filing"]]


def test_btc_can_be_a_target_and_benchmark_but_reference_eth_cannot_trade(review, monkeypatch):
    btc = "Crypto:BTC/USDT@okx:spot"
    target = btc
    monkeypatch.setattr(market, "_market_reads", lambda *_: {"BTC/USDT": {"value": 111},
                                                             "ETH/USDT": {"value": 222}})

    def reply(messages, **kw):
        data = json.loads(messages[1]["content"])
        assert data["required_symbols"] == [btc] and data["market_context"]["benchmark"] == "BTC/USDT"
        assert data["instruments"][btc]["price"] == 100
        return json.dumps(dict(decision_id=data["decision_id"], outlook="Test", review_minutes=30,
                               targets=[dict(symbol=target, pct=5, reason="Test")]))

    monkeypatch.setattr(llm, "LLMService", lambda **kw: Mock(call_llm_api=reply))
    plan, _ = review("Crypto", ["BTC/USDT"])
    assert plan["targets"] == [{"symbol": btc, "pct": 5}]
    plan, _ = review("Crypto", ["BTC/USDT"], delayed=True)
    assert plan["targets"] == []
    target = "Crypto:ETH/USDT@okx:spot"
    with pytest.raises(ValueError, match="outside_universe"):
        review("Crypto", ["BTC/USDT"])
    assert receipts.get() is None


def test_legacy_review_compresses_optional_evidence_and_keeps_history_and_score_rules(review, monkeypatch):
    key = "USStock:AAPL"
    rows = [[i, 10, 50] for i in range(30)]
    monkeypatch.setattr(ai_allocation, "evidence", lambda k: {"daily_close_volume": rows,
                        "daily_sma": {"30": 10}, "news": [{"headline": "x"*70000}]})

    def reply(messages, **kw):
        data = json.loads(messages[1]["content"])
        assert data["compression"] == 1 and data["research"][key]["daily_close_volume"] == rows
        return json.dumps(dict(decision_id=data["decision_id"], targets=[
            dict(symbol=key, pct=10, reason="SMA30", scores={"technical": 35, "options": 99})]))

    monkeypatch.setattr(llm, "LLMService", lambda **kw: Mock(call_llm_api=reply))
    cfg = dict(model="fixture", channel="fixture", instruments=[key], market="USStock", frequency="h1",
               cap=50, stop=10, take=0, drawdown=10, profit=0, preference="",
               weights={"technical": 50, "fundamental": 0, "events": 0, "macro": 0, "options": 50})
    plan = ai_allocation.decide(1, cfg, {"weights": {}, "prices": {key: 10}}, "fixture")
    assert plan["targets"] == [] and plan["factor"] == "technical"


def test_sector_pressure_and_prior_market_close_are_labeled(monkeypatch):
    import pandas as pd
    import yfinance as yf

    index = pd.date_range("2025-01-01", periods=30)
    frame = pd.DataFrame({"High": 11, "Low": 8, "Close": 10, "Volume": 10}, index=index)
    monkeypatch.setattr(yf, "download", lambda *a, **kw: pd.concat({"^GSPC": frame, "XLK": frame}, axis=1))
    snapshot = market._benchmarks("USStock")
    assert snapshot["series"]["XLK"]["cmf20_proxy"] == .3333
    assert snapshot["series"]["^GSPC"]["prior"]["date"] == "2025-01-29"
    assert "^VIX" in snapshot["missing"] and "live_session" in snapshot["basis"]


def test_model_can_recall_then_revise_without_changing_its_chosen_allocation(review, monkeypatch):
    calls = []
    def reply(messages, **options):
        data = json.loads(messages[1]["content"])
        calls.append(data["decision_id"])
        if len(calls) == 1:
            return json.dumps(dict(decision_id=data["decision_id"], recall=["spread"]))
        prior = data["portfolio"]["journal"]["recall"][0]["matches"][0]
        assert prior["memory"]["text"] == "spread"
        return json.dumps(dict(decision_id=data["decision_id"], outlook="Enter", review_minutes=60,
                               targets=[dict(symbol="USStock:AAPL", pct=13, reason="new evidence")],
                               next_test="watch volume", test_after_hours=72,
                               memory=dict(replaces=prior["ref"], text="revision", why="new data"),
                               style=dict(text="wait", why="reconsider")))

    def lookup(term):
        return dict(term=term, matches=[dict(ref="a"*12, memory=dict(text="spread"))], trades=[])

    monkeypatch.setattr(llm, "LLMService", lambda **kw: Mock(call_llm_api=reply))
    plan, _ = review("USStock", ["AAPL"], journal=dict(memories=[], tests=[], trades=[]), recall=lookup)
    assert calls == ["mock-allocate", "mock-allocate2"]
    assert plan["targets"] == [dict(symbol="USStock:AAPL", pct=13)]
    assert plan["learning"]["memory"]["replaces"] == "a"*12
    assert plan["learning"]["test"]["quotes"] == {"USStock:AAPL": 100}
    assert plan["input_receipts"][-1]["journal"]["recalled"] == ["a"*12]


def test_malformed_reply_is_retried_by_same_model_with_distinct_receipts(review, monkeypatch):
    calls = []
    contexts = []

    def context(model, channel):
        contexts.append((model, channel))
        return nullcontext()

    def reply(messages, **options):
        assert options["use_fallback"] is False and options["try_alternative_providers"] is False
        data = json.loads(messages[1]["content"])
        calls.append(data["decision_id"])
        if len(calls) == 1:
            return '{"discarded":"private-prefix",'
        assert data["repair"]["reason"] == "invalid_plan"
        assert "private-prefix" not in str(messages)
        return json.dumps(dict(decision_id=data["decision_id"], outlook="New decision", review_minutes=50,
                               targets=[dict(symbol=data["required_symbols"][0], pct=10, reason="New choice")]))

    monkeypatch.setattr(model_context, "model_context", context)
    monkeypatch.setattr(llm, "LLMService", lambda **kw: Mock(call_llm_api=reply))
    plan, _ = review("USStock", ["AAPL"])
    assert contexts == [("fixture", "stub")] * 2
    assert calls == ["mock-allocate", "mock-allocate2"]
    assert plan["targets"] == [dict(symbol="USStock:AAPL", pct=10)]
    first, second = plan["input_receipts"]
    assert first["stage"] == "allocate" and second["stage"] == "allocate2"
    assert first["reply_sha256"] != second["reply_sha256"]
    assert "private-prefix" not in str(plan)
    assert receipts.get() is None

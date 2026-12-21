from datetime import datetime, timedelta, timezone
from io import BytesIO
from math import sqrt
from unittest.mock import MagicMock

import pytest
from pypdf import PdfReader

from app.professional_report.builder import _option_expiry_line
from app.professional_report.research_note import _facts, write_research_note
from app.research import equity_client, equity_store, option_collector, option_history
from app.research.equity_collector import Sources
from app.research.equity_context import canonical, digest
from app.research.option_metrics import option_summary, with_iv_history
from app.services.ai_report_pdf import build_ai_report_pdf

NOW = datetime(2026, 12, 18, 8, tzinfo=timezone.utc)
REPORT_TIME = datetime(2026, 12, 21, 7, 24, 36, tzinfo=timezone.utc)


def chain():
    rows = []
    for days, iv in ((20, 20), (45, 30)):
        for strike, side, value, oi, volume in (
                (90, "put", iv + 6, 120, 0), (100, "put", iv + 1, 50, 0),
                (100, "call", iv - 1, 30, 35), (110, "call", iv + 1, 55, 5),
                (120, "call", 0, 15, None)):
            rows.append({"strike": strike, "side": side, "iv_pct": value, "open_interest": oi, "volume": volume,
                         "expiry": (NOW.date() + timedelta(days=days)).isoformat()})
    return {"source": "hkex", "source_url": "https://www.hkex.com.hk/", "as_of": NOW.isoformat(),
            "spot": 100, "rows": rows}


def test_expiry_does_not_mix_ratios_wings_or_volatility_horizons():
    data = chain()
    s = option_summary("HKStock", data, NOW)
    assert s["spot_currency"] == "HKD"
    assert s["days_to_expiry"] == 20
    assert s["nearest_atm_implied_volatility_pct"] == 20
    assert s["iv_30d_pct"] == pytest.approx(sqrt((0.6 * 20 * 20**2 + 0.4 * 45 * 30**2) / 30), abs=0.0001)
    assert s["implied_move_pct"] == pytest.approx(20 * sqrt(20 / 365), abs=0.001)
    assert s["implied_high"] + s["implied_low"] == pytest.approx(200)
    assert s["put_call_volume_ratio"] == 0 and s["put_call_open_interest_ratio"] == 1.7
    assert (s["put_oi_peak_strike"], s["call_oi_peak_strike"]) == (90, 110)
    assert s["downside_skew_pct_points"] == 5
    assert s["call_volume"] == 40 and s["put_open_interest"] == 170
    assert "rows" not in s and "iv_percentile_1y" not in s


def test_single_expiry_missing_side_thin_quotes_and_ambiguous_duplicates():
    data = chain()
    data["rows"] = data["rows"][:5]
    data["rows"][3].update(bid=1, ask=0.9)
    for row in data["rows"]:
        if row["side"] == "call":
            row.pop("volume", None)
    s = option_summary("HKStock", data, NOW)
    assert "iv_30d_pct" not in s and "put_call_volume_ratio" not in s
    assert "downside_skew_pct_points" not in s
    data["rows"].append(dict(data["rows"][2], iv_pct=23))
    assert option_summary("HKStock", data, NOW) == {}
    data["rows"].pop()
    data["rows"][2].update(bid=0, ask=1)
    assert not option_summary("HKStock", data, NOW)
    data["rows"].pop(2)
    assert not option_summary("HKStock", data, NOW)


def _yahoo_without_pair():
    # A subset of the two expiries, not totals for the full chain.
    rows = [
        ("2027-01-15", 140, "call", 31962, 55325, None),
        ("2027-01-15", 140, "put", 14916, 71160, 0.7822421875),
        ("2027-01-15", 145, "call", 16921, 37678, 3.12596875),
        ("2027-01-15", 145, "put", 1573, 41117, None),
        ("2027-01-22", 140, "call", 2862, 4836, None),
        ("2027-01-22", 140, "put", 519, 927, 0.7822421875),
    ]
    return {"source": "yahoo", "source_url": "https://finance.yahoo.com/quote/NVDA/options/",
            "as_of": "2026-12-18T21:00:01+00:00", "spot": 141.22, "as_of_basis": "underlying_quote_time",
            "price_basis": "provider_iv", "open_interest_unit": "contracts",
            "rows": [{"expiry": expiry, "strike": strike, "side": side, "bid": 0, "ask": 0,
                      "volume": volume, "open_interest": oi, "iv_pct": iv}
                     for expiry, strike, side, volume, oi, iv in rows]}


def test_yahoo_preserves_single_expiry_counts_without_inventing_iv():
    data = _yahoo_without_pair()
    opt = option_summary("USStock", data, REPORT_TIME)
    assert opt["scope"] == "positioning_only" and opt["expiry"] == "2027-01-15"
    assert opt["as_of"] == data["as_of"] and opt["as_of_basis"] == "underlying_quote_time"
    assert opt["put_open_interest"] == 112277 and opt["call_open_interest"] == 93003
    assert opt["put_call_open_interest_ratio"] == 1.2072 and opt["put_call_volume_ratio"] == .3373
    assert _option_expiry_line(opt) == "2027-01-15 · Put/Call Vol. 0.34 · Put/Call OI 1.21"
    assert with_iv_history(opt, [21.5] * 60) is opt
    assert not ({"atm_strike", "price_basis", "nearest_atm_implied_volatility_pct", "iv_30d_pct",
                 "implied_move_pct", "implied_low", "implied_high", "downside_skew_pct_points"} & opt.keys())
    assert not option_summary("USStock", data, REPORT_TIME + timedelta(days=5))
    for row in data["rows"]:
        row.pop("open_interest")
        if row["side"] == "put":
            row["volume"] = 0
    counts = option_summary("USStock", data, REPORT_TIME)
    assert counts["put_call_volume_ratio"] == 0 and "put_call_open_interest_ratio" not in counts
    for row in data["rows"]:
        row["volume"] = 0
    assert not option_summary("USStock", data, REPORT_TIME)


def test_yahoo_prefers_valid_paired_expiry_over_nearer_counts():
    data = _yahoo_without_pair()
    for row in data["rows"]:
        if row["expiry"] == "2027-01-22":
            row.update(bid=1, ask=1.2, iv_pct=30)
    opt = option_summary("USStock", data, REPORT_TIME)
    assert opt["expiry"] == "2027-01-22" and opt["nearest_atm_implied_volatility_pct"] == 30
    assert opt["put_open_interest"] == 927 and "iv_30d_pct" not in opt


def test_yahoo_counts_reach_report_prompt_and_pdf_without_iv(monkeypatch):
    monkeypatch.setenv("RESEARCH_EGRESS_APPROVED", "false")
    monkeypatch.setenv("RESEARCH_SOURCES", "yahoo")
    monkeypatch.setattr(option_collector, "utc", lambda: REPORT_TIME)
    monkeypatch.setattr("app.research.equity_context.utc", lambda: REPORT_TIME)
    monkeypatch.setattr("app.research.option_chains.fetch_us_options", lambda _: _yahoo_without_pair())
    monkeypatch.setattr("app.research.equity_collector.collect_equity", lambda market, symbol, _: {
        "market": market, "symbol": symbol, "timeframe": "1D", "price": {"price": 141.22},
        "research_evidence": {"status": "ready", "sources": {}}})
    cursor = MagicMock()
    monkeypatch.setattr(equity_store, "cursor", cursor)
    item = option_collector.collect_instrument("USStock", "NVDA", Sources(), Sources())
    result = {"status": "ready", "data": item}
    data = equity_client.analysis_data(result)
    opt = data["options"]
    assert data["research_evidence"]["sources"]["options"]["status"] == "available"
    assert opt["scope"] == "positioning_only" and equity_client.projection(result)["options"] == opt
    assert equity_client.lookup(data, "options", 1) == opt
    assert "option_followups" in str(cursor.mock_calls) and "option_iv_daily" not in str(cursor.mock_calls)
    llm = MagicMock()
    llm.call_llm_api.return_value = '{"headline":"Market update", "standfirst":"Options and prices."}'
    write_research_note(llm, data, "test", "en-US")
    messages = llm.call_llm_api.call_args.args[0]
    assert "lacks a reliable paired ATM IV" in messages[0]["content"]
    assert "positioning_only" in messages[1]["content"] and "put_call_volume_ratio" in messages[1]["content"]
    report = {"schema_version": "professional_report_v1", "instrument": {"symbol": "NVDA", "market": "USStock"},
              "research_note": {"headline": "Market update", "standfirst": "Options and prices."},
              "evidence_snapshot": {"observations": [{"metric": "options.snapshot", "value": opt,
                                                      "source": "yahoo", "as_of": opt["as_of"]}]}}
    pdf = PdfReader(BytesIO(build_ai_report_pdf(report, language="zh-CN")))
    body = "".join(p.extract_text() for p in pdf.pages)
    assert "2027-01-15" in body and "Put/Call" in body and "1.21" in body and "0.34" in body
    assert "ATM IV" not in body and "±" not in body


@pytest.mark.parametrize("age", [-180, 3600 * 24 * 6])
def test_bad_quote_and_expired_evidence_rejected(age):
    assert not option_summary("HKStock", chain(), NOW + timedelta(seconds=age))
    assert not option_summary("HKStock", dict(chain(), spot=float("nan")), NOW)
    assert not option_summary("Crypto", chain(), NOW + timedelta(minutes=46))
    assert not option_summary("USStock", dict(chain(), as_of="2026-12-18"), NOW)


def test_history_counts_only_prior_usable_sessions():
    s = {"iv_30d_pct": 20}
    assert "iv_percentile_1y" not in with_iv_history(s, [10] * 59 + [0, None, float("nan")])
    assert with_iv_history(s, [18] * 15 + [20] * 45) == {
        **s, "iv_history_days": 60, "iv_percentile_1y": 25.0}
    assert with_iv_history({}, [19] * 100) == {}
    cur = MagicMock()
    cur.fetchall.return_value = [(10,)] * 60
    ranked = option_history.record(cur, "HKStock", "00700.HK", option_summary("HKStock", chain(), NOW), NOW)
    assert ranked["iv_percentile_1y"] == 100
    sql, params = cur.execute.call_args.args
    assert "session_day<%s" in sql
    assert params == ("HKStock", "00700.HK", "hkex", NOW.date(), NOW.date() - timedelta(days=365))
    assert option_history.next_sample("HKStock", NOW + timedelta(hours=6)).weekday() == 0
    assert option_history.next_sample("Crypto", NOW).date() == NOW.date()


@pytest.mark.parametrize("value", ["BTC", "BTC/USDT", "BTCUSD", "btc/usdc"])
def test_only_supported_crypto_assets_share_underlying_index(value):
    assert canonical("Crypto", value) == "BTC"
    assert canonical("Crypto", "ETH/USDT") == "ETH"
    with pytest.raises(ValueError):
        canonical("Crypto", "ETH/BTC")
    assert not equity_client.enabled("Crypto", "professional")


def test_worker_reuses_summary_and_keeps_primary_when_history_or_chain_unavailable(monkeypatch):
    monkeypatch.setenv("RESEARCH_SOURCES", "hkex")
    monkeypatch.setattr(option_collector, "utc", lambda: NOW)
    monkeypatch.setattr(equity_store, "cursor", MagicMock(side_effect=RuntimeError))
    monkeypatch.setattr("app.research.equity_collector.collect_equity", lambda *args: {
        "company": {"name": "Test"}, "research_evidence": {"id": "old", "status": "ready", "sources": {}}})
    backend = MagicMock(return_value=option_summary("HKStock", chain(), NOW))
    monkeypatch.setattr(option_collector, "_load", backend)
    sources = Sources()
    for _ in range(2):
        item = option_collector.collect_instrument("HKStock", "00700.HK", Sources(), sources)
        assert item["options"]["implied_move_pct"] > 0
        assert item["research_evidence"].pop("id") == digest(item)
    backend.assert_called_once()
    backend.side_effect = RuntimeError
    item = option_collector.collect_instrument("HKStock", "09636.HK", Sources(), Sources())
    assert "options" not in item and item["research_evidence"]["status"] == "ready"
    assert item["research_evidence"]["sources"]["options"]["status"] == "failed"
    monkeypatch.setenv("RESEARCH_SOURCES", "")
    item = option_collector.collect_instrument("HKStock", "00700.HK", Sources(), Sources())
    assert item["research_evidence"]["id"] == "old" and backend.call_count == 2


def test_crypto_options_do_not_replace_price_and_obey_permissions(monkeypatch):
    for k, v in {"RESEARCH_MARKETS": "Crypto", "RESEARCH_ENTRIES": "professional",
                 "EQUITY_RESEARCH_URL": "http://test.invalid", "RESEARCH_ENABLED": "true",
                 "RESEARCH_EGRESS_APPROVED": "true"}.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setattr("app.research.equity_context.utc", lambda: NOW)
    result = option_summary("Crypto", dict(chain(), source="deribit", open_interest_delay_hours=8), NOW)
    lookup = MagicMock(return_value={"status": "ready", "data": {"options": result}})
    monkeypatch.setattr(equity_client, "_read", lookup)
    assert equity_client.read_crypto_options("ETH/USDT")["open_interest_delay_hours"] == 8
    monkeypatch.setenv("RESEARCH_EGRESS_APPROVED", "false")
    assert not equity_client.read_crypto_options("ETH/USDT")
    lookup.assert_called_once()


def test_stale_options_do_not_block_stock_report_or_mutate_the_archive(monkeypatch):
    monkeypatch.setattr("app.research.equity_context.utc", lambda: NOW + timedelta(days=6))
    original = {"market": "HKStock", "symbol": "00700.HK", "price": {"price": 101},
                "options": option_summary("HKStock", chain(), NOW),
                "research_evidence": {"status": "ready", "id": "a" * 64}}
    data = equity_client.analysis_data({"status": "stale", "data": original})
    assert data["price"]["price"] == 101 and "options" not in data and "options" in original


def test_paid_us_source_requires_both_opt_ins_and_caches_even_an_empty_response(monkeypatch):
    loader = MagicMock(return_value={})
    monkeypatch.setattr(option_collector, "_load", loader)
    monkeypatch.setattr("app.research.equity_collector.sleep", lambda _: None)
    now = [0]
    monkeypatch.setattr("app.research.equity_collector.monotonic", lambda: now[0])
    monkeypatch.setenv("RESEARCH_SOURCES", "yahoo,marketdata")
    monkeypatch.delenv("MARKETDATA_API_TOKEN", raising=False)
    option_collector.collect_options("USStock", "AAPL", Sources())
    loader.assert_called_once_with("USStock", "AAPL", "yahoo")
    monkeypatch.setenv("RESEARCH_SOURCES", "yahoo")
    monkeypatch.setenv("MARKETDATA_API_TOKEN", "test")
    option_collector.collect_options("USStock", "AAPL", Sources())
    loader.assert_called_with("USStock", "AAPL", "yahoo")
    loader.reset_mock()
    monkeypatch.setenv("RESEARCH_SOURCES", "yahoo,marketdata")
    sources = Sources()
    for moment in (0, 610, 21111):
        now[0] = moment
        option_collector.collect_options("USStock", "AAPL", sources)
    loader.assert_called_once_with("USStock", "AAPL", "marketdata")


def test_crypto_cold_request_then_shared_summary_reaches_model_and_report(monkeypatch):
    import json
    from app.services.fast_analysis import FastAnalysisService

    opt = option_summary("Crypto", dict(chain(), source="deribit", open_interest_delay_hours=8), NOW)
    monkeypatch.setattr(equity_client, "read_crypto_options", MagicMock(side_effect=[{}, opt]))
    service = object.__new__(FastAnalysisService)
    service._store_analysis_memory = lambda *a, **kw: None
    service.llm_service = MagicMock()
    service.llm_service.call_llm_api.return_value = json.dumps({
        "headline": "Uncertainty", "standfirst": "Cash and options",
        "sections": [{"title": "Outlook", "paragraphs": ["Context."]}]})
    service._collect_market_data = lambda *a, **kw: {"price": {"price": 101}, "kline": [],
                                                     "collected_at": NOW.isoformat()}
    result = service.analyze("Crypto", "BTC/USDT", model="test", professional_report=True)
    assert not result["error"]
    messages = service.llm_service.call_llm_api.call_args.args[0]
    assert "options.snapshot" in messages[1]["content"] and "probability" in messages[0]["content"]
    assert "put volume / call volume" in messages[0]["content"] and "put OI / call OI" in messages[0]["content"]
    assert "days_to_expiry from as_of" in messages[0]["content"]
    snapshot = result["professional_report"]["evidence_snapshot"]
    values = {r["metric"]: r["value"] for r in snapshot["observations"]}
    assert values["quote.price"] == 101
    assert values["options.snapshot"]["spot"] == 100
    assert values["options.snapshot"]["open_interest_delay_hours"] == 8
    assert result["professional_report"]["contract_validation"]["valid"]


@pytest.mark.parametrize("locale", ["en-US", "zh-CN", "zh-TW", "fr", "ja", "ko", "de", "ru", "vi", "th"])
def test_report_prompt_and_pdf_keep_the_options_basis_separate(locale):
    summary = option_summary("HKStock", chain(), NOW)
    data = {"market": "HKStock", "symbol": "00700.HK", "collected_at": NOW.isoformat(),
            "timeframe": "1D", "price": {"price": 101}, "options": summary}
    context, sources, _ = _facts(data)
    refs = context["observations[id,metric,value,unit,currency,date]"]
    row = next(r for r in refs if r[1] == "options.snapshot")
    assert row[2]["spot"] == 100 and row[2]["put_call_volume_ratio"] == 0
    assert sources[row[0]]["source"] == "hkex"
    report = {"schema_version": "professional_report_v1", "instrument": {"symbol": "00700.HK", "market": "HKStock"},
              "research_note": {"headline": "Market update", "standfirst": "Closing prices."},
              "evidence_snapshot": {"observations": [{"metric": "options.snapshot", "value": row[2],
                                                      "source": "hkex", "as_of": NOW.isoformat()}]}}
    pdf = PdfReader(BytesIO(build_ai_report_pdf(report, language=locale)))
    text = "".join(p.extract_text() for p in pdf.pages)
    assert "2027-01-07" in text and "20.00%" in text and "HKEX" in text
    assert "1.70" in text and "0.00" in text

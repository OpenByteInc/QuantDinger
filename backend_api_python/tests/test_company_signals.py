"""Cross-entry regression checks for optional, read-only equity evidence."""
import inspect
from time import monotonic
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest
from flask import Flask, g

from app.professional_report.prompt import build_professional_analysis_prompt
from app.professional_report.research_note import _facts
from app.research import disclosure_pdf, equity_client, equity_collector, supply_chain
from app.research.equity_context import COMPANY_SIGNALS, SIGNAL_GUIDANCE
from app.routes import ai_chat, fast_analysis
from app.services.research_agent import execute_research, prompt_workspace


def test_issuer_relationships_preserve_terms_and_local_date():
    lines = supply_chain.filing_passages(
        "The purpose of this circular is to explain the procurement framework agreement. "
        "Under the supply agreement we provide members of Example Group with lenses. "
        "The supply framework agreement has no minimum purchase commitment. "
        "Our largest supplier accounted for 25% of total procurement costs."
    )
    assert len(lines) == 3
    doc = {"headline": "Circular", "source": "HKEX", "url": "https://example.org/circular",
           "datetime": "2026-09-10T17:30:00Z", "supply_passages": lines}
    data = supply_chain.supply_chain([doc, doc], [], ZoneInfo("Asia/Hong_Kong"))
    assert {row["kind"] for row in data} == {"upstream", "downstream", "industry_chain"}
    assert all(row["basis"] == "filing" and row["date"] == "2026-09-11" for row in data)
    assert any("no minimum" in row["excerpt"] for row in data)
    assert all("purpose of this circular" not in row["excerpt"] for row in data)


@pytest.mark.parametrize("word", ["供應\u93c8", "產業\u93c8", "供应链", "产业链"])
def test_chain_terminology_routes_chat_and_filing_text(word):
    plan = ai_chat._normalize_agent_intent({
        "intent": "general", "research_request": {"requirements": [{"domain": "supply_chain"}]},
    }, word, False, {}, "zh-TW")
    assert plan["entities"]["research_domains"] == ["supply_chain"]
    paragraph = f"本報告期內，{word}運作情況及運輸成本的變動對公司的業務造成影響。"
    assert supply_chain.filing_passages(paragraph) == [paragraph]


def test_leads_are_not_signed_contracts():
    assert not supply_chain.filing_passages("We used generative AI to improve content production capacity.")
    doc = {"headline": "更新供應協議", "url": "https://example.org/index", "filing_date": "2026-09-01"}
    news = dict(doc, url="https://example.org/wire", headline="傳主要客戶新增訂單")
    rows = supply_chain.supply_chain([doc], [news, dict(news, url="file:///local"),
                                             dict(news, filing_date="none", headline="New suppliers")])
    assert [r["basis"] for r in rows] == ["filing_title", "news_lead"]


def test_operating_passages_are_bounded_and_keep_the_readable_pages():
    def page(text):
        return SimpleNamespace(extract_text=lambda: text)

    doc = SimpleNamespace(pages=[page("Front matter. ")] * 16 + [
        page("Our top customer represented 35% of our revenue."), None,
        page("Our largest supplier is Example.")])
    rows = supply_chain.operating_passages(doc, 6, "", monotonic() + 5)
    assert rows == ["Our top customer represented 35% of our revenue."]
    assert not supply_chain.operating_passages(doc, 6, "", monotonic() - 1)


def test_chinese_issuer_pdf_with_and_without_map(tmp_path, monkeypatch):
    from pypdf.generic import ArrayObject, DictionaryObject, NameObject, TextStringObject

    table = tmp_path / "Adobe-CNS1"
    monkeypatch.setattr(disclosure_pdf, "_TABLES", {"CNS1": table})
    monkeypatch.setattr(disclosure_pdf, "_unicode_map", disclosure_pdf._unicode_map.__wrapped__)
    info = DictionaryObject({NameObject("/Registry"): TextStringObject("Adobe"),
                             NameObject("/Ordering"): TextStringObject("CNS1")})
    desc = DictionaryObject({NameObject("/CIDSystemInfo"): info})
    font = DictionaryObject({NameObject("/Encoding"): NameObject("/Identity-H"),
                             NameObject("/DescendantFonts"): ArrayObject([desc])})
    page = {"/Resources": {"/Font": {"/F1": font}}}
    assert not disclosure_pdf.prepare_page(page)
    table.write_text("0000\n4e2d\n6587\n", encoding="ascii")
    assert disclosure_pdf.prepare_page(page)
    mapping = font["/ToUnicode"]
    assert b"<0001> <4e2d>" in mapping.get_data()
    assert disclosure_pdf.prepare_page(page)
    assert font["/ToUnicode"] is mapping


def sample(market, symbol):
    event = {"date": "2026-09-10", "source": "Issuer", "source_url": "https://example.org/issuer"}
    return {"market": market, "symbol": symbol, "timeframe": "1D",
            "research_evidence": {"status": "ready", "id": "1" * 64},
            "company": {"name": "Company"}, "price": {"price": 12, "stale": False}, "kline": [],
            "supply_chain": [dict(event, kind="upstream", basis="filing", excerpt="Supplier X")],
            "capital_events": [dict(event, kind="buyback", status="authorized", excerpt="Up to 2M")],
            "hiring": dict(event, as_of="2026-09-11T01:00:00Z", count=55, source_url="https://example.org/jobs")}


@pytest.mark.parametrize("market,symbol", [("USStock", "AAPL"), ("HKStock", "00700.HK")])
def test_real_entry_points_use_company_evidence(market, symbol, monkeypatch):
    data = sample(market, symbol)
    equity = {"status": "ready", "data": data}
    entries = []

    def read(market, symbol, entry, snapshot_id=None):
        entries.append(entry)
        return equity

    monkeypatch.setattr(equity_client, "read", read)
    monkeypatch.setattr(equity_client, "enabled", lambda *a: True)
    monkeypatch.setattr(fast_analysis, "acquire_inflight", lambda *a, **kw: False)
    entity = {"market": market, "symbol": symbol}
    with Flask(__name__).test_request_context(json={**entity, "use_equity_context": True}):
        g.user_id = 1
        panel = inspect.unwrap(fast_analysis.equity_context)().get_json()["data"]
        assert all(panel[k] == data[k] for k in COMPANY_SIGNALS)
        assert inspect.unwrap(fast_analysis.analyze)()[1] == 429
        assert entries == ["stock", "stock"]
        message = "供应链、高管回购和招聘情况"
        domains = ai_chat._normalize_agent_intent({
            "intent": "general", "entities": {"research_domains": list(COMPANY_SIGNALS)},
        }, message, False, {}, "zh-CN")["entities"]["research_domains"]
        assert set(COMPANY_SIGNALS) <= set(domains)
        run = execute_research(entity, message, domains, equity=equity, planner=lambda _: {}, lookup=pytest.fail)
        assert len(run["tool_executions"]) == 3
        assert all(t["status"] == "success" for t in run["tool_executions"])
        ctx = {**entity, "research_context": {"equity": panel, "research_agent": prompt_workspace(run)}}
        messages = ai_chat._build_llm_messages([], message, [], ctx, "zh-CN", "general", json_response=False)
        assert SIGNAL_GUIDANCE in messages[0]["content"]
    system, prompt = build_professional_analysis_prompt(data, "zh-CN")
    assert SIGNAL_GUIDANCE in system
    facts, sources, _ = _facts(data)
    rows = [r for r in facts["observations[id,metric,value,unit,currency,date]"] if r[3] == "company_event"]
    assert {r[1] for r in rows} == {"supply_chain.upstream", "capital_events.buyback", "hiring.snapshot"}
    for ref, metric, value, _, _, date in rows:
        assert metric in prompt
        expected = data["hiring"] if metric == "hiring.snapshot" else data[metric.split(".")[0]][0]
        assert sources[ref]["url"] == expected["source_url"]
        assert date == expected.get("as_of", expected["date"])[:10]


def test_optional_provider_failure_does_not_block_equity_collection(monkeypatch):
    class Offline:
        def read(self, source, key, seconds, fn):
            if key[0] in {"supply_news", "hiring", "di_day", "supply"}:
                raise OSError("offline")
            return None, {"status": "empty"}

    def unavailable(*args):
        raise OSError("offline")

    monkeypatch.setattr(equity_collector, "_hiring", unavailable)
    monkeypatch.setattr(equity_collector, "_disclosures", lambda *a: {})
    monkeypatch.setattr(equity_collector, "_market_snapshot", lambda *a: (
        {**sample("HKStock", "00700.HK"), "_meta": {}, "macro": {}, "hiring": None}, []))
    data = equity_collector.collect_equity("HKStock", "00700.HK", Offline())
    assert data["price"]["price"] == 12
    assert data["research_evidence"]["sources"]["supply_news"]["status"] == "failed"
    assert not data.get("hiring")


@pytest.mark.parametrize("hits", [
    pytest.param([], id="no-results"),
    pytest.param([{"title": "AAPL options", "link": "https://example.org/options"}], id="search-result"),
])
def test_archived_signals_are_dated_and_do_not_unlock_stale_option_quotes(hits):
    data = sample("USStock", "AAPL")
    data["options"] = {"nearest_atm_implied_volatility_pct": 55}
    run = execute_research({"market": "USStock", "symbol": "AAPL"}, "hiring", ["hiring", "options"],
                           equity={"status": "stale", "data": data}, planner=lambda _: {}, lookup=pytest.fail,
                           search=lambda _: {"results": hits})
    hiring = next(item["data"] for item in run["evidence"] if item["domain"] == "hiring")
    assert hiring["snapshot_status"] == "stale"
    assert hiring["hiring"]["as_of"] == data["hiring"]["as_of"]
    options = [item for item in run["evidence"] if item["domain"] == "options"]
    assert [item["kind"] for item in options] == (["search"] if hits else [])
    if hits:
        assert options[0]["data"] == {"results": hits}
    coverage = next(item for item in run["structured_coverage"] if item["domain"] == "options")
    assert "nearest_atm_implied_volatility_pct" in coverage["missing_fields"]


@pytest.mark.parametrize("market,symbol", [("USStock", "AAPL"), ("HKStock", "00700.HK")])
def test_writer_can_follow_up_via_the_selected_listing(market, symbol):
    data = sample(market, symbol)
    run = execute_research({"market": market, "symbol": symbol}, "sourcing", ["supply_chain"],
                           equity={"status": "ready", "data": data}, model_directed=True, lookup=pytest.fail,
                           planner=lambda r: {} if r["evidence"] else {
                               "calls": [{"tool": "company.lookup", "arguments": {"domain": "supply_chain"}}]})
    assert run["evidence"][0]["data"]["supply_chain"] == data["supply_chain"]

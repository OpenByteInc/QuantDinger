import inspect
import json
from types import SimpleNamespace

import pytest
from flask import Flask, g

from app.professional_report.contracts import ProfessionalReportV1
from app.professional_report.prompt import LANGUAGE_RULES
from app.professional_report.research_note import write_research_note
from app.research import equity_client
from app.routes import fast_analysis as routes
from app.services import research_agent
from app.services.fast_analysis import FastAnalysisService


def draft(refs=None):
    return {"headline": "Why margins matter", "standfirst": "Watch input costs.",
            "sections": [{"title": "A testable thesis", "paragraphs": ["Capacity matters."],
                          "evidence_refs": refs or []}]}


class Model:
    def __init__(self, *responses):
        self.responses = iter(responses)
        self.calls = []

    def call_llm_api(self, messages, **options):
        self.calls.append((json.loads(messages[1]["content"]), options["model"]))
        value = next(self.responses)
        return value if isinstance(value, str) else json.dumps(value)


def run(model, data):
    return write_research_note(model, {"market": "USStock", "symbol": "TEST", "timeframe": "1D", **data},
                               "selected", "en-US")


@pytest.mark.parametrize("market,timeframe,expected", [
    ("CNStock", "1D", "2026-12-21"), ("HKStock", "1d", "2026-12-21"),
    ("CNStock", "1h", "2026-12-20"), ("USStock", "1D", "2026-12-20"),
])
def test_daily_note_uses_the_exchange_date_for_bars_and_quotes(market, timeframe, expected):
    from app.professional_report.research_note import _facts
    stamp = "2026-12-20T16:00:00Z"
    context, _, _ = _facts({
        "market": market, "symbol": "TEST", "timeframe": timeframe,
        "collected_at": "2026-12-21T10:00:00Z", "price": {"price": 28.93, "timestamp": stamp},
        "kline": [{"timestamp": stamp, "close": 28.93}],
    })
    assert context["bars[session_or_timestamp,O,H,L,C,V]"][0][0][:10] == expected
    facts = context["observations[id,metric,value,unit,currency,date]"]
    assert [row[-1] for row in facts if row[1] in ("quote.price", "ohlcv.latest_bar")] == [expected, expected]


@pytest.mark.parametrize("language", ["zh-CN", "zh-TW", "en-US"])
def test_localized_amounts_preserve_raw_balances_and_units(language):
    model = Model(draft())
    write_research_note(model, {
        "market": "CNStock", "symbol": "600498", "timeframe": "1D",
        "fundamental": {
            "inventory": 14041071785.42, "revenue": 28290656256,
            "free_cash_flow": -424893142.34, "eps": 0.16, "profit_margin": 1.41,
            "field_metadata": {key: {"unit": "currency"} for key in ("inventory", "revenue", "free_cash_flow")},
        },
    }, "selected", language)
    context = model.calls[0][0]
    assert any(row[1:3] == ["revenue", 28290656256]
               for row in context["observations[id,metric,value,unit,currency,date]"])
    if language.startswith("zh"):
        assert context["amounts_in_100_millions"] == {
            "inventory": 140.410718, "revenue": 282.906563, "free_cash_flow": -4.248931}
    else:
        assert "amounts_in_100_millions" not in context


@pytest.mark.parametrize("locale", list(LANGUAGE_RULES))
def test_note_language_is_explicit_during_research_and_final_writing(monkeypatch, locale):
    monkeypatch.setenv("RESEARCH_ENABLED", "true")
    monkeypatch.setenv("RESEARCH_EGRESS_APPROVED", "true")
    original = research_agent.execute_research
    monkeypatch.setattr(research_agent, "execute_research", lambda *a, **kw: original(
        *a, **kw, search=lambda q: []))
    calls = []

    def reply(messages, **kwargs):
        context = json.loads(messages[1]["content"])
        assert LANGUAGE_RULES[locale] in messages[0]["content"]
        assert context["writing_instruction"] == LANGUAGE_RULES[locale]
        calls.append(bool(context["tools"]))
        if context["tools"]:
            return json.dumps({"calls": [{"tool": "web.search", "arguments": {"query": "TEST earnings"}}]})
        return json.dumps(draft())

    write_research_note(SimpleNamespace(call_llm_api=reply), {
        "market": "HKStock", "symbol": "09636.HK", "timeframe": "1D",
    }, "selected", locale)
    assert calls[0] and not calls[-1]


@pytest.mark.parametrize("market,symbol", [("HKStock", "09636.HK"), ("USStock", "TEST"),
                                            ("CNStock", "600519"), ("Futures", "GC"), ("Crypto", "BTC/USDT")])
@pytest.mark.parametrize("count", [0, 1])
def test_report_without_technical_history(monkeypatch, market, symbol, count):
    bars = [{"session": "2025-01-07", "time": 1736265600, "open": 9, "high": 11, "low": 9,
             "close": 10, "volume": 100}][:count]
    data = {"market": market, "symbol": symbol, "timeframe": "1D", "kline": bars,
            "research_evidence": {"id": "a" * 64, "status": "partial", "gaps": ["daily_window"]}}
    request = {"status": "partial", "data": data}
    pinned = market in ("HKStock", "USStock")
    monkeypatch.setattr(equity_client, "read", lambda *args: request)
    service = object.__new__(FastAnalysisService)
    service._store_analysis_memory = lambda *args, **kw: 33
    service.llm_service = Model({**draft(["S1", "fake"]), "decision": "BUY",
                                 "entry_price": 10, "take_profit": 12, "stop_loss": 9})
    service._collect_market_data = lambda *a, **kw: {"kline": bars}
    result = service.analyze(market, symbol, model="selected", professional_report=True,
                             equity_snapshot_id="a" * 64 if pinned else None)
    assert not result["error"]
    report = result["professional_report"]
    assert report["contract_validation"]["valid"], report["contract_validation"]
    ProfessionalReportV1.model_validate({k: v for k, v in report.items() if k != "contract_validation"})
    assert report["research_note"]["headline"] == draft()["headline"]
    assert "fake" not in str(report["research_note"])
    assert result["decision"] == "HOLD" and result["memory_id"] == 33
    assert report["methodology"]["action_supplied"] is False
    assert report["methodology"]["action_confidence_supplied"] is False
    assert result["market_data"]["change_24h"] is None
    if not count:
        assert result["market_data"]["current_price"] is None
        assert not any(s.get("target_price") is not None for s in report["scenarios"])
    elif pinned:
        assert result["market_data"]["current_price"] == 10
        assert result["market_data"]["price_basis"] == "daily_close"
    assert len(service.llm_service.calls) == 1


def test_model_selects_public_reads_and_verified_links(monkeypatch):
    monkeypatch.setenv("RESEARCH_ENABLED", "true")
    monkeypatch.setenv("RESEARCH_EGRESS_APPROVED", "true")
    link = "https://www.example.com/investors"
    calls = []

    def read(url, **kwargs):
        calls.append(url)
        return {"url": url, "title": "Results", "text": "A newly issued report"}

    original = research_agent.execute_research
    monkeypatch.setattr(research_agent, "execute_research", lambda *a, **kw: original(
        *a, **kw, search=lambda q: [{"url": link, "title": "Search lead"}], reader=read, lookup=pytest.fail))
    model = Model(
        {"calls": [{"tool": "web.search", "arguments": {"domain": "filings", "query": "latest results"}},
                   {"tool": "trade.submit", "arguments": {"domain": "filings"}}]},
        {"calls": [{"tool": "web.read", "arguments": {"domain": "filings", "url": link}},
                   {"tool": "web.read", "arguments": {"domain": "filings", "url": "https://unknown.invalid"}}]},
        {**draft(["E2", "bad"]), "sources": [{"url": "https://unknown.invalid"}]},
    )
    note, _, trace = run(model, {})
    assert calls == [link] and len(trace) == 2
    assert [s["url"] for s in note["sources"]] == [link]
    assert note["sections"][0]["evidence_refs"] == ["E2"]
    assert all(choice == "selected" for _, choice in model.calls)
    assert "newly issued report" in str(model.calls[-1][0]["reads"])
    assert model.calls[-1][0]["tools"] == {}


def test_offline_research_and_no_fabricated_answers(monkeypatch):
    monkeypatch.setenv("RESEARCH_EGRESS_APPROVED", "false")
    monkeypatch.setattr(research_agent, "execute_research", pytest.fail)
    model = Model(draft())
    _, _, trace = run(model, {})
    assert trace == [] and model.calls[0][0]["tools"] == {}
    with pytest.raises(ValueError):
        run(Model({}), {})


def test_partial_output_only_keeps_complete_text_and_known_citations():
    response = ('{"headline":"An argument","standfirst":"Test this premise.",'
                '"decision":"BUY","confidence":90,"sections":[{"title":"Earnings",'
                '"paragraphs":["Intact (S1, S999)","Interrupted mid')
    model = Model(response, response)
    note, analysis, trace = run(model, {"price": {"price": 125, "source": "source"}})
    assert len(model.calls) <= 2
    assert note["sections"] == [{"title": "Earnings", "paragraphs": ["Intact"], "evidence_refs": ["S1"]}]
    assert analysis["_note_metadata"] == {
        "note_incomplete": True, "action_supplied": False, "action_confidence_supplied": False,
    }
    assert analysis["decision"] == "HOLD" and not trace
    with pytest.raises(ValueError):
        run(Model('{"calls":[{"tool":"web.search","arguments":{'), {})


def test_incomplete_first_draft_can_use_one_final_pass_without_tools(monkeypatch):
    monkeypatch.setenv("RESEARCH_ENABLED", "true")
    monkeypatch.setenv("RESEARCH_EGRESS_APPROVED", "true")
    broken = '{"standfirst":"First draft","decision":"BUY","sections":[{"title":"Interrupted'
    model = Model(broken, draft())
    note, analysis, trace = run(model, {})
    assert note["headline"] == draft()["headline"] and not analysis["_note_metadata"]["note_incomplete"]
    assert len(model.calls) == 2 and not model.calls[-1][0]["tools"] and not trace
    assert analysis["decision"] == "HOLD" and "First draft" not in str(model.calls[-1][0])


def test_news_prompt_keeps_publication_times_distinct_from_snapshot_time():
    from app.professional_report.research_note import _facts

    data = {"market": "USStock", "symbol": "TEST", "timeframe": "1D",
            "research_evidence": {"id": "a" * 64, "status": "stale", "available_at": "2026-12-21T07:24:40Z"},
            "news": [{"headline": "Board responds to questions", "source": "Wire", "topic": "governance",
                      "datetime": "2026-12-21T07:18:00Z"},
                     {"headline": "Undated report", "source": "Wire"}]}
    context, _, _ = _facts(data)
    assert context["snapshot_status"] == "stale"
    assert context["snapshot_available_at"] == "2026-12-21T07:24:40Z"
    reports = [r for r in context["observations[id,metric,value,unit,currency,date]"] if r[1].startswith("news.")]
    assert reports[0][2]["topic"] == "governance"
    assert reports[0][-1] == context["latest_news_published_at"]
    assert "07:18:00" in reports[0][-1] and not reports[1][-1]


def test_report_wrapper_and_no_phantom_confidence():
    note, analysis, _ = run(Model({"report": draft()}), {})
    assert note["standfirst"] == draft()["standfirst"]
    assert not any(analysis["_note_metadata"].values())


def test_cold_snapshot_does_not_block_professional_job_but_explicit_pin_must_match(monkeypatch):
    calls = []
    monkeypatch.setattr(equity_client, "enabled", lambda *a: True)
    monkeypatch.setattr(equity_client, "read", lambda *a: {"status": "pending"})
    monkeypatch.setattr(routes, "acquire_inflight", lambda *a, **kw: True)
    monkeypatch.setattr(routes, "get_fast_analysis_service", lambda: None)
    monkeypatch.setattr(routes, "get_analysis_memory", lambda: SimpleNamespace(create_pending_task=lambda **kw: 42))
    monkeypatch.setattr(routes, "start_async_analysis_task", lambda *a, **kw: calls.append(kw))
    args = {"market": "HKStock", "symbol": "09636", "response_contract": "professional_report_v1",
            "use_equity_context": True, "async_submit": True}
    app = Flask(__name__)
    with app.test_request_context(json=args):
        g.user_id = 9
        assert inspect.unwrap(routes.analyze)().get_json()["code"] == 1
    with app.test_request_context(json=dict(args, equity_snapshot_id="a" * 64)):
        g.user_id = 9
        assert inspect.unwrap(routes.analyze)().get_json()["msg"] == "equityResearch.notReady"
    assert calls == [{"professional_report": True, "await_equity": True}]

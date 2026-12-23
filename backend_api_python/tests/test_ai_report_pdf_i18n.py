from io import BytesIO
from unicodedata import normalize

import pytest
from pypdf import PdfReader

from app.services.ai_report_pdf import (
    _display_report_code,
    _format_evidence_observation,
    _format_evidence_provider,
    _language_key,
    _professional_pdf_projection,
    _register_report_pdf_font,
    _report_pdf_labels,
    _research_view_labels,
    build_ai_report_pdf,
)


@pytest.mark.parametrize(("market", "price", "expected"), [
    ("Crypto", 0.00000012, "1.2e-07"),
    ("Crypto", 0.000001, "0.000001"),
    ("Crypto", 0.00123456, "0.00123456"),
    ("HKStock", 1, "1.00"),
    ("HKStock", 1.23456, "1.2346"),
    ("USStock", 10, "10.00"),
    ("Forex", 123.45678, "123.4568"),
    ("USStock", 123.45678, "123.46"),
])
def test_note_pdf_quote_precision_by_market_and_magnitude(market, price, expected):
    report = {
        "schema_version": "professional_report_v1",
        "instrument": {"symbol": "TEST", "market": market},
        "research_note": {"headline": "Market update", "standfirst": "Closing prices."},
        "evidence_snapshot": {"observations": [{"metric": "quote.price", "value": price}]},
    }
    page = PdfReader(BytesIO(build_ai_report_pdf(report, language="en-US"))).pages[0]
    assert expected in page.extract_text().split()


def test_note_pdf_publishes_the_model_sections_once_and_only_links_to_safe_sources():
    url = "https://example.com/report?a=1&b=2"
    report = {
        "schema_version": "professional_report_v1",
        "as_of": "2026-12-18T16:00:00+08:00",
        "instrument": {"name": "Sample & Co", "symbol": "SAMP", "market": "HKStock"},
        "research_note": {
            "headline": "How the mix changed",
            "standfirst": "Pricing no longer explains the margin.",
            "sections": [{
                "title": "Reading the accounts",
                "paragraphs": ["Orders rose 8% & inventories fell.", "The reported margin was < 7%."],
                "evidence_refs": ["fact-A", "fact-A", "unavailable"],
            }],
            "sources": [
                {"id": "fact-A", "title": "Interim results", "source": "Issuer", "date": "2026-09-30", "url": url},
                {"id": "B", "title": "Archived statement", "url": "file:///tmp/document"},
                {"id": "C", "title": "Archived announcement", "url": "javascript:alert(1)"},
                {"id": "D", "title": "Unverified source", "url": "https://name@example.com/private"},
            ],
        },
        "executive_summary": "Pricing no longer explains the margin.",
        "dimensions": [{"key": "technical", "narrative": "Repeated legacy narrative"}],
        "decision_profile": {"market_bias": "NEUTRAL", "confidence": 50, "decision": "HOLD"},
        "scenarios": [{"case": "base", "trigger": "Generic fallback scenario"}],
        "evidence_snapshot": {"observations": [{"metric": "quote.price", "value": 0}]},
    }
    reader = PdfReader(BytesIO(build_ai_report_pdf({"professional_report": report}, language="en-US")))
    text = " ".join(" ".join(page.extract_text() for page in reader.pages).split())
    assert reader.metadata.author == "QuantDinger Research"
    for phrase in ("How the mix changed", "Sample & Co", "Pricing no longer explains the margin.",
                   "Reading the accounts", "Orders rose 8% & inventories fell.", "The reported margin was < 7%.",
                   "Interim results", "2026-12-18 08:00 UTC"):
        assert text.count(phrase) == 1
    assert text.count("[1]") == 2
    for absent in ("Repeated legacy narrative", "Generic fallback scenario", "50%", "0.00", "Price action", "fact-A"):
        assert absent not in text
    links = [ref.get_object() for page in reader.pages for ref in page.get("/Annots", [])]
    assert {link["/A"]["/URI"] for link in links if "/A" in link} == {url}
    assert any("/Dest" in link for link in links)


def test_note_pdf_flows_across_pages_without_losing_the_last_paragraph_or_charting_missing_data():
    report = {
        "schema_version": "professional_report_v1",
        "instrument": {"market": "USStock", "symbol": "IPO"},
        "research_note": {
            "headline": "First trading day", "sections": [{
                "title": "The business before listing",
                "paragraphs": ["Recurring orders and resource costs. " * 160, "End of the research note."],
            }],
        },
        "price_chart": {"bars": [{"open": 9, "close": 12}, {"low": 0}, None]},
    }
    pages = PdfReader(BytesIO(build_ai_report_pdf(report, language="en-US"))).pages
    assert len(pages) > 1
    assert all("QuantDinger" in page.extract_text() and "Price action" not in page.extract_text() for page in pages)
    assert "End of the research note." in pages[-1].extract_text()


@pytest.mark.parametrize(("language", "headline", "body"), [
    ("zh-CN", "季度回顾", "收入增长"),
    ("zh-TW", "季度回顧", "營收增長"),
    ("ja-JP", "業績の概要", "売上高"),
    ("ko-KR", "분기 실적", "매출 증가"),
    ("en-US", "Market update 季度回顾", "收入增长"),
])
def test_pdf_embeds_printable_glyphs_for_headline_and_body(language, headline, body):
    report = {
        "schema_version": "professional_report_v1",
        "research_note": {
            "headline": headline, "standfirst": body,
            "sections": [{"title": "HKEX", "paragraphs": [body + " 12%"]}],
        },
    }
    page = PdfReader(BytesIO(build_ai_report_pdf(report, language=language))).pages[0]
    text = " ".join(page.extract_text().split())
    assert headline in text and body in text
    # A reader may extract text from an unembedded CID font even when its page paints blank.
    mappings = []
    for ref in page["/Resources"]["/Font"].get_object().values():
        font = ref.get_object()
        if font["/Subtype"] == "/TrueType":
            assert font["/FontDescriptor"]["/FontFile2"].get_data()
            mappings.append(font["/ToUnicode"].get_data().lower())
    for char in (headline[-1], body[0]):
        assert any(f"<{ord(char):04x}>".encode() in mapping for mapping in mappings)


def test_missing_cjk_fonts_cannot_silently_publish_an_unreadable_report(monkeypatch):
    from pathlib import Path
    from reportlab.pdfbase import pdfmetrics

    monkeypatch.setattr(pdfmetrics, "getRegisteredFontNames", lambda: [])
    monkeypatch.setattr(Path, "exists", lambda path: False)
    with pytest.raises(RuntimeError, match="pdf_cjk_font_unavailable"):
        _register_report_pdf_font("zh-CN", True)


@pytest.mark.parametrize("language", ["ar-SA", "th-TH"])
def test_professional_pdf_embeds_cjk_from_other_locales_in_sources_and_prose(language):
    report = {
        "schema_version": "professional_report_v1",
        "research_note": {
            "headline": "季度回顾", "standfirst": "2026 年经营利润",
            "sections": [{"title": "收入", "paragraphs": ["收入增长 12%。"]}],
            "sources": [{"id": "a", "title": "公司公告", "source": "HKEX"}],
        },
    }
    text = PdfReader(BytesIO(build_ai_report_pdf(report, language=language))).pages[0].extract_text()
    assert all(phrase in text for phrase in ["季度回顾", "经营利润", "收入增长", "12%", "公司公告", "HKEX"])


def test_arabic_pdf_shapes_each_wrapped_line_and_preserves_financial_notation_and_links(monkeypatch):
    from reportlab.platypus import Paragraph

    arabic = pytest.importorskip("arabic_reshaper")
    pytest.importorskip("bidi.algorithm")
    drawn = []
    draw = Paragraph.draw

    def capture(paragraph):
        for line in paragraph.blPara.lines:
            if paragraph.blPara.kind:
                drawn.append("".join(run.text for run in line.words))
            else:
                drawn.append(" ".join(line[1]))
        return draw(paragraph)

    monkeypatch.setattr(Paragraph, "draw", capture)
    report = {
        "schema_version": "professional_report_v1",
        "as_of": "2026-12-18T09:20:00Z",
        "research_note": {
            "headline": "\u206609636.HK\u2069: استدامة الأرباح",
            "sections": [{
                "title": "نتائج الشركة", "evidence_refs": ["A"],
                "paragraphs": ["البداية " + "تغيرت الأرباح والأداء التشغيلي " * 14 + " -20.3% النهاية"],
            }],
            "sources": [{"id": "A", "title": "البيانات المالية", "url": "https://example.org/report"}],
        },
    }
    pdf = build_ai_report_pdf(report, language="ar-SA")
    assert not any("\u2066" in line or "\u2069" in line for line in drawn)
    assert any(line.endswith("09636.HK") and arabic.reshape("الأرباح")[::-1] in line for line in drawn)
    assert any("2026-12-18 09:20 UTC" in line for line in drawn)
    start = next(i for i, line in enumerate(drawn) if line.endswith(arabic.reshape("البداية")[::-1]))
    end = next(i for i, line in enumerate(drawn) if line.startswith(arabic.reshape("النهاية")[::-1]))
    assert start < end and "-20.3%" in "".join(drawn[start:end + 1])
    links = [ref.get_object() for page in PdfReader(BytesIO(pdf)).pages for ref in page.get("/Annots", [])]
    assert any("/Dest" in link for link in links)
    assert any(link.get("/A", {}).get("/URI") == "https://example.org/report" for link in links)


def test_arabic_pdf_older_installation_without_shaping_library_can_still_export(monkeypatch):
    import sys

    monkeypatch.setitem(sys.modules, "arabic_reshaper", None)
    pdf = build_ai_report_pdf({
        "schema_version": "professional_report_v1",
        "research_note": {"headline": "09636.HK", "standfirst": "أرباح الشركة"},
    }, language="ar-SA")
    assert "09636.HK" in PdfReader(BytesIO(pdf)).pages[0].extract_text()


def test_legacy_risk_invalidation_remains_free_text_including_localized_decimal_prices():
    report = {
        "schema_version": "1.0",
        "instrument": {"symbol": "MSFT", "market": "USStock"},
        "decision_profile": {"decision": "BUY"},
        "risk_plan": {
            "entry_price": 108, "stop_loss": 102.5, "take_profit": 111,
            "warnings": ["net_risk_reward_below_one"],
            "invalidation_conditions": ["跌破 102.5 后失效", "EBIT < 1.4%"],
        },
    }
    text = PdfReader(BytesIO(build_ai_report_pdf(report, language="zh-CN"))).pages[0].extract_text()
    for item in ("净风险收益比低于 1", "跌破 102.5 后失效", "EBIT < 1.4%"):
        assert item in text


@pytest.mark.parametrize("action_supplied,confidence_supplied", [(False, False), (True, False), (True, True)])
def test_partial_note_pdf_marks_incomplete_response_and_only_displays_explicit_actions(action_supplied, confidence_supplied):
    report = {
        "schema_version": "professional_report_v1",
        "research_note": {"headline": "New listing", "standfirst": "Early days."},
        "decision_profile": {"decision": "HOLD", "confidence": 50, "model_decision": "HOLD"},
        "methodology": {
            "note_incomplete": True, "action_supplied": action_supplied,
            "action_confidence_supplied": confidence_supplied,
        },
    }
    reader = PdfReader(BytesIO(build_ai_report_pdf(report, language="en-US")))
    text = " ".join(reader.pages[0].extract_text().split())
    assert "The model response was incomplete." in text
    assert ("Wait" in text) == action_supplied
    assert ("50%" in text) == confidence_supplied


@pytest.mark.parametrize(("zone", "timestamp"), [
    ("UTC", "2026-12-18"),
    ("Asia/Hong_Kong", "2026-12-17T16:00:00Z"),
])
def test_note_pdf_one_session_uses_close_and_preserves_source_destinations_across_pages(zone, timestamp):
    report = {
        "schema_version": "professional_report_v1",
        "instrument": {"symbol": "NEW", "quote_currency": "HKD", "timezone": zone},
        "price_chart": {"bars": [{
            "timestamp": timestamp, "open": 0.12, "high": 0.13, "low": 0.12, "close": 0.125,
        }]},
        "research_note": {
            "headline": "First close",
            "sections": [{"title": "Trading range", "paragraphs": ["Only one session."], "evidence_refs": ["S32"]}],
            "sources": [
                {"id": f"S{i}", "source": "Issuer", "title": f"Filing {i}", "url": f"https://example.com/{i}"}
                for i in range(1, 33)
            ],
        },
    }
    reader = PdfReader(BytesIO(build_ai_report_pdf(report, language="en-US")))
    assert len(reader.pages) > 1
    first = " ".join(reader.pages[0].extract_text().split())
    assert "Close" in first and "2026-12-18" in first and "0.125 HKD" in first
    assert "Price action" not in first
    assert "Filing 32" in reader.pages[-1].extract_text()
    link = next(ref.get_object() for ref in reader.pages[0]["/Annots"] if "/Dest" in ref.get_object())
    assert link["/Dest"][0].idnum == reader.pages[-1].indirect_reference.idnum


SUPPORTED_LANGUAGES = (
    "en-US",
    "zh-CN",
    "zh-TW",
    "ja-JP",
    "ko-KR",
    "de-DE",
    "fr-FR",
    "ru-RU",
    "ar-SA",
    "th-TH",
    "vi-VN",
)


@pytest.mark.parametrize("language", SUPPORTED_LANGUAGES)
def test_professional_pdf_publishes_localized_note_labels(language):
    from reportlab.pdfbase.pdfmetrics import getFont

    from app.services.ai_report_pdf import _register_report_pdf_font
    from app.services.ai_report_pdf_i18n import publication_labels

    report = {
        "schema_version": "professional_report_v1",
        "instrument": {"market": "HKStock", "symbol": "00001"},
        "research_note": {
            "headline": "Case study", "standfirst": "First period.",
            "sections": [{"title": "Orders", "paragraphs": ["Two periods."], "evidence_refs": ["row"]}],
            "sources": [{"id": "row", "source": "Publisher", "title": "Issuer update"}],
        },
    }
    reader = PdfReader(BytesIO(build_ai_report_pdf(report, language=language)))
    text = reader.pages[0].extract_text()
    locale = _language_key(language)
    label = publication_labels(locale)["sources"]
    assert label and (locale == "en" or publication_labels(locale)["as_of"] != publication_labels("en")["as_of"])
    assert "Issuer update" in text
    # Bare CI runners may lack the Thai and Arabic script fonts installed by the Docker image.
    face = getFont(_register_report_pdf_font(language, locale in {"zh-CN", "zh-TW", "ja", "ko"}, bold=True)).face
    if locale not in {"ar", "th"} or all(ord(char) in getattr(face, "charWidths", {}) for char in label):
        text = normalize("NFKC", text)
        assert label in text or (locale == "ar" and label[::-1] in text)


def test_pdf_evidence_values_use_financial_units_without_metadata_currency_leaks():
    assert _format_evidence_observation({
        "metric": "financial.latest_quarter.balance_sheet.total_assets",
        "value": 148_524_000_000,
        "unit": "USD",
        "currency": "USD",
    }) == "148.52B USD"
    assert _format_evidence_observation({
        "metric": "financial.profit_margin", "value": 29.25, "unit": "percent",
    }) == "29.25%"
    assert _format_evidence_observation({
        "metric": "crypto.funding_rate", "value": 0.005, "unit": "percent",
    }) == "0.005%"
    assert _format_evidence_observation({
        "metric": "financial.eps", "value": 21.995,
        "unit": "currency_per_share", "currency": "USD",
    }, is_zh=True) == "21.995 USD/股"
    assert _format_evidence_observation({
        "metric": "financial.latest_date", "value": "2026-06-30",
        "unit": "USD", "currency": "USD",
    }) == "2026-06-30"
    assert _format_evidence_observation({
        "metric": "indicator.rsi.value", "value": 43.191, "unit": "percent",
    }) == "43.191"
    assert _format_evidence_observation({
        "metric": "financial.inventory", "value": 1_250_000_000,
        "unit": "currency", "currency": "USD",
    }) == "1.25B USD"
    assert _format_evidence_observation({
        "metric": "financial.currency", "value": "USD", "unit": "USD", "currency": "USD",
    }) == "USD"
    assert _format_evidence_provider("finnhub+yfinance+yfinance statements") == "Finnhub + Yahoo Finance statements"


def test_professional_report_v1_is_projected_for_pdf_without_legacy_input():
    projection = _professional_pdf_projection({
        "schema_version": "professional_report_v1",
        "instrument": {"market": "HKStock", "symbol": "00700", "canonical_symbol": "00700"},
        "decision_profile": {"decision": "HOLD", "confidence": 35},
        "executive_summary": "数据质量不足，保持观望。",
        "risk_plan": {
            "net_risk_reward": None,
            "warnings": ["no_directional_position"],
            "candidate_setup": {
                "direction": "SELL",
                "entry_price": 438.4,
                "stop_loss": 443.0,
                "take_profit": 429.6,
                "net_risk_reward": 1.8,
                "warnings": [],
            },
        },
        "dimensions": [{"key": "technical", "score": 42, "narrative": "趋势偏弱"}],
        "claims": [{"kind": "risk", "text": "关键数据缺失"}],
        "scenarios": [],
        "evidence_snapshot": {
            "observations": [{"metric": "quote.price", "value": 438.4, "source": "provider", "as_of": "2026-09-07T00:00:00Z"}],
        },
    })

    assert projection["market"] == "HKStock"
    assert projection["symbol"] == "00700"
    assert projection["market_data"]["current_price"] == 438.4
    assert projection["detailed_analysis"]["technical"] == "趋势偏弱"
    assert projection["risks"] == ["关键数据缺失"]
    assert projection["market_bias"] == "BEARISH"
    assert projection["trading_plan"]["entry_price"] == 438.4
    assert projection["trading_plan"]["candidate_setup"] is True


def test_professional_pdf_renders_bias_action_and_watch_only_candidate():
    pdf = build_ai_report_pdf(
        {
            "schema_version": "professional_report_v1",
            "report_id": "report-hold-bearish",
            "instrument": {
                "market": "HKStock",
                "symbol": "00700",
                "canonical_symbol": "00700",
                "name": "Tencent",
            },
            "decision_profile": {
                "decision": "HOLD",
                "market_bias": "BEARISH",
                "market_bias_score": -16,
                "confidence": 68,
            },
            "executive_summary": "技术结构偏空，但当前赔率不足，等待确认。",
            "risk_plan": {
                "decision": "HOLD",
                "recommended_position_pct": 0,
                "risk_budget_pct": 1,
                "warnings": ["no_directional_position"],
                "candidate_setup": {
                    "direction": "SELL",
                    "entry_price": 443.5,
                    "stop_loss": 454.5,
                    "take_profit": 429.6,
                    "net_risk_reward": 1.18,
                    "warnings": [],
                },
            },
            "data_quality": {"overall_score": 93},
            "dimensions": [],
            "scenarios": [],
            "claims": [],
            "evidence_snapshot": {"observations": []},
        },
        language="zh-CN",
    )

    assert pdf.startswith(b"%PDF")
    assert len(pdf) > 1_000


def test_pdf_separates_research_opinions_from_technical_bias_and_trade_action():
    report = {
        "schema_version": "professional_report_v1",
        "instrument": {"market": "USStock", "symbol": "TEST"},
        "decision_profile": {"market_bias": "BEARISH", "decision": "HOLD", "confidence": 51, "horizon": "1D"},
        "research_view": {
            "short_term": {"direction": "bullish", "rationale": "Momentum picked up."},
            "long_term": {"direction": "uncertain", "valuation": "overvalued", "rationale": "Margins are under pressure."},
            "opportunity": {"status": "wait_pullback", "rationale": "Upside is limited."},
            "bull_case": {"trigger": "Close > 112", "invalidation": "Close < 104"},
            "bear_case": {"trigger": "Close < 98", "invalidation": "Reclaim 102"},
        },
        "scenarios": [{"case": "bull", "target_price": 121, "trigger": "Close > 112", "invalidation": "Close < 104"}],
        "research_intelligence": {"research_brief": {"watch_items": [
            {"kind": "scenario", "case": "bull", "text": "Close > 112", "invalidation": "Close < 104"},
            {"kind": "event", "text": "Review earnings"},
        ]}},
    }
    pdf = build_ai_report_pdf({"report": report}, language="en-US")
    text = " ".join(" ".join(p.extract_text() for p in PdfReader(BytesIO(pdf)).pages).split())
    for label in ("Technical bias", "Bearish", "Wait", "Action confidence", "51%", "Bullish", "1D",
                  "Uncertain", "Overvalued", "Wait for pullback", "Bull case", "Bear case", "121.00", "Review earnings"):
        assert label in text
    for phrase in ("Close > 112", "Close < 104", "Close < 98", "Reclaim 102"):
        assert text.count(phrase) == 1
    assert "Weight" not in text
    assert len(report["scenarios"]) == 1


@pytest.mark.parametrize("price,show_close", [
    ({"basis": "daily_close", "stale": True}, True), ({"price": 12}, False), (12, False),
])
def test_professional_pdf_distinguishes_daily_close_from_snapshot_time(price, show_close):
    report = {
        "schema_version": "professional_report_v1",
        "as_of": "2026-12-20T09:30:00Z",
        "evidence_snapshot": {"collection": {"equity": {"price": price, "last_session": "2026-12-18"}}},
    }
    pdf = build_ai_report_pdf(report, language="en-US")
    text = " ".join(PdfReader(BytesIO(pdf)).pages[0].extract_text().split())
    assert "2026-12-20" in text
    assert ("2026-12-18 closing price" in text) is show_close
    assert ("Live quotes were unavailable" in text) is show_close


def test_pdf_can_render_both_cases_without_assuming_price_targets():
    report = {
        "schema_version": "professional_report_v1",
        "decision_profile": {"decision": "HOLD"},
        "research_view": {
            "bull_case": {"trigger": "Higher high", "invalidation": "Break support"},
            "bear_case": {"trigger": "Lower low", "invalidation": "Break resistance"},
        },
    }
    pdf = build_ai_report_pdf(report, language="en-US")
    text = " ".join(p.extract_text() for p in PdfReader(BytesIO(pdf)).pages)
    assert "Higher high" in text and "Break resistance" in text
    assert "Weight" not in text and "Reference target" not in text


@pytest.mark.parametrize("view", [
    None, {}, {"short_term": None}, {"long_term": {"direction": "neutral", "rationale": "Trend is flat."}},
])
def test_pdf_accepts_partial_and_legacy_views_without_inventing_opinions(view):
    pdf = build_ai_report_pdf({
        "schema_version": "professional_report_v1",
        "decision_profile": {"decision": "HOLD", "confidence": 68, "market_bias": "BULLISH"},
        "research_view": view,
    }, language="en-US")
    text = " ".join(p.extract_text() for p in PdfReader(BytesIO(pdf)).pages)
    assert ("Trend is flat." in text) == bool((view or {}).get("long_term"))
    assert "Short term" not in text
    assert "Bull case" not in text
    assert "Wait for pullback" not in text


def test_professional_pdf_includes_latest_chart_research_and_risk_contract():
    bars = [
        {
            "timestamp": f"2026-10-{day:02d}T00:00:00Z",
            "open": 99 + day,
            "high": 102 + day,
            "low": 98 + day,
            "close": 101 + day,
            "volume": 1_000_000 + day * 10_000,
        }
        for day in range(1, 9)
    ]
    pdf = build_ai_report_pdf(
        {
            "schema_version": "professional_report_v1",
            "report_id": "latest-pdf-contract",
            "generated_at": "2026-10-29T15:56:30Z",
            "as_of": "2026-10-29T15:54:57Z",
            "instrument": {
                "market": "USStock",
                "symbol": "MSFT",
                "canonical_symbol": "MSFT",
                "name": "Microsoft",
                "quote_currency": "USD",
            },
            "decision_profile": {
                "decision": "HOLD",
                "market_bias": "BULLISH",
                "confidence": 68,
            },
            "executive_summary": "The trend is constructive, but the entry still needs confirmation.",
            "data_quality": {
                "overall_score": 91,
                "coverage_ratio": 0.9,
                "freshness_ratio": 0.95,
                "conflict_ratio": 0.05,
            },
            "price_chart": {
                "timeframe": "1D",
                "bars": bars,
                "moving_average_periods": [2, 3, 5],
                "support": 101,
                "resistance": 110,
            },
            "research_intelligence": {
                "workflow_id": "equity_deep_dive_v1",
                "readiness_posture": "conditional",
                "available_capabilities": ["price_history", "financials"],
                "missing_required_capabilities": ["filings"],
                "missing_optional_capabilities": ["options_surface"],
                "performance": {
                    "sample_bars": 8,
                    "period_return_pct": 6.93,
                    "realized_volatility_per_bar_pct": 0.14,
                    "max_drawdown_pct": -1.2,
                },
                "calculation_audit": [{
                    "metric": "period_return_pct",
                    "formula": "(last_close / first_close - 1) * 100",
                    "inputs": {"first_close": 102, "last_close": 109},
                }],
                "research_brief": {
                    "core_thesis": {
                        "text": "Trend and earnings evidence remain supportive.",
                        "evidence_refs": ["ev_price"],
                    },
                    "variant_view": {
                        "text": "Valuation leaves limited room for execution misses.",
                        "evidence_refs": ["ev_valuation"],
                    },
                    "catalysts": [{
                        "text": "Next earnings release",
                        "evidence_refs": ["ev_earnings"],
                    }],
                    "watch_items": [{
                        "kind": "scenario",
                        "text": "Close above resistance",
                        "invalidation": "Close below support",
                    }],
                },
            },
            "risk_plan": {
                "decision": "HOLD",
                "recommended_position_pct": 0,
                "risk_budget_pct": 1,
                "warnings": ["no_directional_position"],
                "candidate_setup": {
                    "direction": "BUY",
                    "entry_price": 110,
                    "stop_loss": 101,
                    "take_profit": 128,
                    "net_risk_reward": 1.9,
                    "estimated_roundtrip_cost_bps": 10,
                    "warnings": [],
                },
            },
            "dimensions": [],
            "scenarios": [{
                "case": "bull",
                "probability": 0.35,
                "target_price": 128,
                "currency": "USD",
                "trigger": "Close above resistance",
                "invalidation": 101,
            }],
            "claims": [],
            "evidence_snapshot": {"observations": []},
        },
        language="en-US",
    )

    assert pdf.startswith(b"%PDF")
    assert len(pdf) > 5_000


def test_professional_pdf_splits_evidence_rows_taller_than_a_page():
    observations = [
        {
            "metric": f"research.metric_{index}",
            "value": ("Long evidence detail with audit context. " * 180) if index == 0 else index,
            "source": "provider",
            "as_of": "2026-11-23T00:00:00Z",
            "evidence_id": f"evidence-{index}",
        }
        for index in range(35)
    ]

    pdf = build_ai_report_pdf(
        {
            "schema_version": "professional_report_v1",
            "report_id": "long-evidence-row",
            "instrument": {
                "market": "USStock",
                "symbol": "MSFT",
                "canonical_symbol": "MSFT",
                "name": "Microsoft",
            },
            "decision_profile": {"decision": "HOLD", "confidence": 50},
            "executive_summary": "Evidence requires a multi-page appendix.",
            "data_quality": {"overall_score": 80},
            "dimensions": [],
            "scenarios": [],
            "claims": [],
            "evidence_snapshot": {"observations": observations},
        },
        language="en-US",
    )

    assert pdf.startswith(b"%PDF")
    assert len(pdf) > 10_000


@pytest.mark.parametrize(
    ("language", "expected"),
    (
        ("en-US", "No directional position"),
        ("zh-CN", "当前无方向性仓位"),
        ("zh-TW", "目前無方向性部位"),
    ),
)
def test_professional_pdf_internal_codes_are_human_readable(language, expected):
    assert _display_report_code("no_directional_position", language) == expected


@pytest.mark.parametrize("language", SUPPORTED_LANGUAGES)
def test_report_pdf_has_complete_labels_for_every_supported_language(language):
    labels = _report_pdf_labels(language)
    view = _research_view_labels(language)
    assert all(view.values())
    assert "2026-12-18" in view["daily_close"].format(day="2026-12-18")
    if language != "en-US":
        assert view["title"] != _research_view_labels("en-US")["title"]

    required = {
        "title",
        "subtitle",
        "target",
        "generated",
        "decision",
        "confidence",
        "summary",
        "plan",
        "scores",
        "trend",
        "crypto",
        "details",
        "reasons",
        "risks",
        "indicators",
        "rr_warning",
        "rr_warning_text",
        "disclaimer",
        "field_trend",
        "field_direction",
        "field_score",
        "field_strength",
        "field_summary",
        "field_value",
        "field_signal",
        "current_price",
        "change_24h",
        "entry",
        "stop_loss",
        "take_profit",
        "risk_reward",
        "horizon",
        "outlook",
    }

    assert required <= labels.keys()
    assert all(str(labels[key]).strip() for key in required)
    if language != "en-US":
        assert labels["title"] != _report_pdf_labels("en-US")["title"]
        assert labels["rr_warning"] != _report_pdf_labels("en-US")["rr_warning"]


@pytest.mark.parametrize("language", SUPPORTED_LANGUAGES)
def test_report_pdf_renders_for_every_supported_language(language):
    pdf = build_ai_report_pdf(
        {
            "market": "Crypto",
            "symbol": "BTC/USDT",
            "decision": "BUY",
            "confidence": 70,
            "summary": "Test summary",
            "trend_outlook": {"trend": "up", "strength": "moderate"},
            "trading_plan": {
                "entry_price": 100,
                "stop_loss": 92,
                "take_profit": 104,
                "risk_reward_ratio": 0.5,
                "rr_warning": {"code": "risk_reward_below_one"},
            },
        },
        language=language,
    )

    assert pdf.startswith(b"%PDF")
    assert len(pdf) > 1_000

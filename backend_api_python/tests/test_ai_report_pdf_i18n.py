from io import BytesIO

import pytest
from pypdf import PdfReader

from app.services.ai_report_pdf import (
    _display_report_code,
    _format_evidence_observation,
    _format_evidence_provider,
    _professional_pdf_projection,
    _report_pdf_labels,
    _research_view_labels,
    build_ai_report_pdf,
)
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

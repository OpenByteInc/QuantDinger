"""Offline tests for evidence-based presentation of missing report sections."""

from copy import deepcopy

import pytest

from app.professional_report.evidence_recovery import filing_details, recover_report


def _report(key, metrics, *, language="en-US", market="USStock"):
    rows = [
        {"evidence_id": f"ev_{idx:08x}", "metric": metric, **row}
        for idx, (metric, row) in enumerate(metrics.items())
    ]
    return {
        "schema_version": "professional_report_v1",
        "language": language,
        "instrument": {"market": market, "symbol": "EXAMPLE"},
        "decision_profile": {"decision": "HOLD", "confidence": 50},
        "claims": [],
        "methodology": {"scoring_version": "example"},
        "dimensions": [{"key": key, "evidence_refs": [row["evidence_id"] for row in rows], "narrative": ""}],
        "evidence_snapshot": {
            "instrument": {"market": market, "symbol": "EXAMPLE"},
            "retrieved_at": "2025-04-15T00:00:00Z",
            "observations": rows,
        },
    }


def _text(report):
    return recover_report(report)["dimensions"][0]["narrative"]


def test_futures_display_uses_dated_linked_observations_only():
    report = _report("futures_curve_positioning", {
        "futures.curve": {"as_of": "2025-04-14T05:00:00Z", "value": {"front_to_next_spread_pct": 0.169}},
        "futures.positioning": {
            "as_of": "2025-04-08T00:00:00Z", "value": {"participant_group": "money_manager", "net_contracts": -1200},
        },
    }, market="Futures")
    original = deepcopy(report)
    assert "2025-04-14" in _text(report) and "+0.17%" in _text(report)
    assert "2025-04-08" in _text(report) and "-1,200" in _text(report)
    assert report == original
    report["dimensions"][0]["evidence_refs"].pop()
    assert "-1,200" not in _text(report)
    report["data_quality"] = {"invalid_evidence_ids": report["dimensions"][0]["evidence_refs"]}
    assert not _text(report)


def test_crypto_display_respects_units_and_preserves_model_text():
    report = _report("crypto_market_structure", {
        "crypto.volume_change_24h": {"value": -12.1, "unit": "percent"},
        "crypto.long_short_ratio": {"value": 1.356, "unit": "ratio"},
    }, language="zh-CN", market="Crypto")
    assert "-12.10%" in _text(report) and "1.356" in _text(report)
    report["evidence_snapshot"]["observations"][0]["unit"] = "usd"
    assert "-12.10%" not in _text(report)
    report["dimensions"][0]["narrative"] = "Volume fell as interest increased."
    assert _text(report) == report["dimensions"][0]["narrative"]


def _quarter():
    period = {"source": "sec_edgar", "period_start": "2025-01-01", "period_end": "2025-03-31"}
    prefix = "financial.latest_quarter."
    report = _report("fundamental", {
        prefix + "income_statement.total_revenue": {**period, "value": 1200, "currency": "USD"},
        prefix + "income_statement.net_income": {**period, "value": 120, "currency": "USD"},
        prefix + "derived.revenue_growth": {**period, "value": 20, "unit": "percent"},
        prefix + "derived.profit_margin": {**period, "value": 10, "unit": "percent"},
    })
    report["evidence_snapshot"]["collection"] = {"equity": {"fundamental": {"financial_statements": {
        "latest_quarter": {
            **period, "currency": "USD",
            "prior_year_quarter": {"total_revenue": 1000, "period_end": "2024-03-31"},
        },
    }}}}
    return report


def test_recovery_is_local_to_missing_sections_preserves_archive_and_is_idempotent():
    report = _quarter()
    report["dimensions"].append({"key": "technical", "narrative": "Original model text."})
    envelope = {"professional_report": report, "ai_usage": {"tokens": 7}}
    original = deepcopy(envelope)
    view = recover_report(envelope)
    corrected = view["professional_report"]
    assert "SEC" in corrected["executive_summary"]
    text = corrected["dimensions"][0]["narrative"]
    assert all(item in text for item in ["Evidence summary", "1,200 USD", "120 USD", "20.00%", "10.00%"])
    assert corrected["methodology"]["evidence_summary_sections"] == ["fundamental", "executive_summary"]
    assert corrected["dimensions"][1] == report["dimensions"][1]
    for key in ("decision_profile", "claims", "evidence_snapshot"):
        assert corrected[key] == report[key]
    assert view["ai_usage"] == envelope["ai_usage"]
    assert recover_report(view) is view
    assert original == envelope


@pytest.mark.parametrize("field,value", [
    ("period_end", "2024-12-31"), ("currency", "EUR"), ("total_revenue", 1100), ("total_revenue", 0),
])
def test_growth_requires_prior_year_period_currency_and_matching_amount(field, value):
    report = _quarter()
    statements = report["evidence_snapshot"]["collection"]["equity"]["fundamental"]["financial_statements"]
    statements["latest_quarter"]["prior_year_quarter"][field] = value
    assert "year-over-year" not in _text(report)


@pytest.mark.parametrize("field,value", [
    ("period_start", "2024-10-01"), ("currency", "HKD"), ("period_end", "2024-12-31"), ("source", "different"),
])
def test_profit_and_margin_must_match_sales_period_currency_and_source(field, value):
    report = _quarter()
    report["evidence_snapshot"]["observations"][1][field] = value
    assert "revenue" in _text(report)
    assert "net income" not in _text(report) and "net margin" not in _text(report)


def test_hk_interim_report_does_not_become_a_quarter_and_preserves_zero():
    report = _report("fundamental", {
        "financial.latest_report.income_statement.net_income": {
            "value": 0, "currency": "HKD", "period_end": "2024-06-30",
        },
    }, language="zh-CN", market="HKStock")
    text = _text(report)
    assert "报告期" in text and "净利润 0 HKD" in text and "单季" not in text


def test_quote_recovery_preserves_precision_and_does_not_override_valid_model_summary():
    report = _report("technical", {
        "quote.price": {"value": 1.08352},
        "quote.changePercent": {"value": -1.5},
        "indicator.moving_averages.ma20": {"value": 1.08291},
        "indicator.levels.support": {"value": 1.08125},
        "indicator.levels.resistance": {"value": 1.08468},
    }, market="Forex")
    report["executive_summary"] = "Model summary"
    report["dimensions"][0]["narrative"] = "[ev_abcd1234]"
    text = _text(report)
    assert all(value in text for value in ["1.08352", "1.08291", "1.08125", "1.08468", "above", "-1.50%"])
    assert recover_report(report)["executive_summary"] == "Model summary"


@pytest.mark.parametrize("cause", [
    "stale", "conflict", "invalid", "unlinked", "mismatch", "flag", "expired", "future", "not_numeric",
])
def test_no_recovery_without_current_linked_evidence_for_this_instrument(cause):
    report = _report("technical", {"quote.price": {"value": 100}, "quote.changePercent": {"value": 5}})
    row = report["evidence_snapshot"]["observations"][0]
    if cause in {"stale", "invalid"}:
        report["data_quality"] = {cause + "_evidence_ids": [row["evidence_id"]]}
    elif cause == "conflict":
        report["data_quality"] = {"conflicting_metrics": ["quote.price"]}
    elif cause == "mismatch":
        report["instrument"]["symbol"] = "DIFFERENT"
    elif cause == "unlinked":
        report["dimensions"][0]["evidence_refs"] = ["ev_ffffffff"]
    elif cause == "flag":
        row["quality_flags"] = ["stale"]
    elif cause == "not_numeric":
        row["value"] = "nan"
    else:
        row.update(as_of="2025-04-01T00:00:00Z" if cause == "expired" else "2025-05-01T00:00:00Z",
                   freshness_limit_seconds=60)
    assert recover_report(report) is report


def test_direct_news_remains_a_headline_without_article_text():
    report = _report("news_sentiment", {
        "news.0": {"category": "news", "value": {"title": "Unrelated", "asset_relevance": "background"}},
        "news.1": {"category": "news", "as_of": "2025-04-12T01:00:00Z",
                   "value": {"title": "Company announces joint venture", "asset_relevance": "direct",
                             "publication_time_known": True, "publisher": "Example", "evidence_depth": "headline"}},
    })
    text = _text(report)
    assert "Unrelated" not in text
    assert all(term in text for term in ("headline alone", "joint venture", "2025-04-12", "Example"))


def test_filing_index_describes_forms_without_inferring_trading_direction():
    details = filing_details([{"form": "4"}, {"form": "4"}, {"form": "8-K"}], "en-US")
    assert "Form 4 × 2" in details and "8-K × 1" in details and "do not establish" in details


def test_hk_flat_valuation_keeps_currency_market_scope_and_growth_basis_separate():
    report = _report("fundamental", {
        "market_cap": {"value": 5000, "unit": "currency", "currency": "HKD"},
        "hk_market_cap": {"value": 4000, "unit": "currency", "currency": "HKD"},
        "pe_ratio": {"value": 22, "unit": "multiple"},
        "pb_ratio": {"value": 3, "unit": "percent"},
        "revenue_growth_rolling_qoq": {"value": 4, "unit": "percent"},
    }, language="zh", market="HKStock")
    text = _text(report)
    assert "总市值 5,000 HKD" in text and "港股市值 4,000 HKD" in text
    assert "市盈率 22.00 倍" in text and "市净率" not in text
    assert "营收滚动环比 4.00%" in text and "同比" not in text
    del report["evidence_snapshot"]["observations"][0]["currency"]
    assert "总市值" not in _text(report)


def test_filing_details_distinguishes_indexes_from_supplied_excerpts():
    index = {"form": "8-K", "evidence_depth": "filing_index"}
    excerpt = {"form": "10-Q", "evidence_depth": "document_excerpt", "summary": "Issuer filing excerpt."}
    assert "filing text is needed" in filing_details([index], "en-US")
    details = filing_details([index, excerpt], "en-US")
    assert "10-Q × 1" in details and "filing text is needed" not in details

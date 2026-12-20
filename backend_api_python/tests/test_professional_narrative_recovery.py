"""Offline cases for partial model responses and professional report explanations."""

import json
from copy import deepcopy

import pytest

from app.professional_report.llm_contract import validate_llm_analysis
from app.professional_report.narrative import missing_narrative
from app.professional_report.prompt import build_professional_analysis_prompt


FALLBACK = {
    "decision": "HOLD", "confidence": 35, "entry_price": 10, "stop_loss": 9, "take_profit": 11,
    "position_size_pct": 0, "timeframe": "medium", "summary": "Analysis failed",
    "analysis": {"technical": "", "fundamental": "", "sentiment": ""},
}


@pytest.fixture
def response():
    return {
        "decision": "buy", "confidence": 65, "entry_price": 20, "stop_loss": 19, "take_profit": 21,
        "position_size_pct": 5, "timeframe": "short", "summary": "Summary",
        "analysis": {"technical": "Momentum improved.", "fundamental": "Revenue rose.",
                     "sentiment": "Only headlines are available."},
        "evidence_claims": [{"kind": "thesis", "text": "Revenue rose.", "evidence_refs": ["ev_1"]}],
    }


def test_extra_section_and_claim_fields_are_ignored_without_losing_explanations(response):
    response["analysis"]["scores_note"] = "private_value"
    response["evidence_claims"][0]["debug"] = {"more": "private_value"}
    response["internal"] = "private_value"
    original = deepcopy(response)
    result = validate_llm_analysis(response, FALLBACK, known_evidence_ids={"ev_1"})
    assert result["_llm_contract"]["valid"]
    assert set(result["_llm_contract"]["warnings"]) == {
        "unknown_llm_field:analysis.scores_note", "unknown_llm_field:evidence_claims.0.debug",
        "unknown_llm_field:internal",
    }
    assert result["decision"] == "BUY"
    assert result["analysis"]["fundamental"] == "Revenue rose."
    assert result["evidence_claims"][0]["text"] == "Revenue rose."
    assert "private_value" not in json.dumps(result)
    assert response == original


def test_invalid_fields_and_claims_do_not_erase_valid_siblings(response):
    response["analysis"]["technical"] = {"description": "private_value"}
    response["technical_score"] = 150
    response["risks"] = [None, "Risk", 123]
    response["evidence_claims"] += [
        {"text": "Bad type", "evidence_refs": [{}]},
        {"text": "Unsupported", "evidence_refs": ["ev_unknown"]},
        {"text": "Supported", "evidence_refs": ["ev_1", "ev_unknown"]},
    ]
    result = validate_llm_analysis(response, FALLBACK, known_evidence_ids={"ev_1"})
    assert not result["_llm_contract"]["valid"]
    assert "invalid_llm_field:analysis.technical" in result["_llm_contract"]["warnings"]
    assert result["analysis"] == {**response["analysis"], "technical": ""}
    assert result["technical_score"] == 50
    assert result["risks"] == ["Risk"]
    assert [claim["text"] for claim in result["evidence_claims"]] == ["Revenue rose.", "Supported"]
    assert all(claim["evidence_refs"] == ["ev_1"] for claim in result["evidence_claims"])
    assert "private_value" not in json.dumps(result)


def test_claim_reference_must_match_before_text_normalization(response):
    response["evidence_claims"][0]["evidence_refs"] = ["ev_\uff11"]
    result = validate_llm_analysis(response, FALLBACK, known_evidence_ids={"ev_1"})
    assert result["evidence_claims"] == []
    assert "claim_0_unknown_evidence_removed" in result["_llm_contract"]["warnings"]


@pytest.mark.parametrize("key,value", [
    ("decision", "OPEN"), ("decision", None), ("confidence", 101), ("confidence", False),
    ("entry_price", -1), ("stop_loss", "bad"), ("take_profit", float("inf")),
    ("position_size_pct", 1.5), ("timeframe", "always"),
])
def test_invalid_execution_field_replaces_the_entire_plan_but_keeps_text(response, key, value):
    result = validate_llm_analysis({**response, key: value}, FALLBACK)
    assert not result["_llm_contract"]["valid"]
    assert f"invalid_llm_field:{key}" in result["_llm_contract"]["warnings"]
    for field in ("decision", "confidence", "entry_price", "stop_loss", "take_profit", "position_size_pct", "timeframe"):
        assert result[field] == FALLBACK[field]
    assert result["analysis"] == response["analysis"]


@pytest.mark.parametrize("text", ["", "   ", "\x00\ufffd"])
def test_normalized_empty_or_omitted_text_is_incomplete(response, text):
    response["analysis"].update(technical=text)
    del response["analysis"]["sentiment"]
    result = validate_llm_analysis(response, FALLBACK, known_evidence_ids=set())
    assert not result["_llm_contract"]["valid"]
    assert "empty_llm_field:analysis.technical" in result["_llm_contract"]["warnings"]
    assert result["analysis"]["technical"] == ""
    assert "empty_llm_field:analysis.sentiment" in result["_llm_contract"]["warnings"]
    assert result["analysis"]["fundamental"] == "Revenue rose."
    assert not result["evidence_claims"]


@pytest.mark.parametrize("payload", [None, [], {}, {**FALLBACK, "report": "Failed to parse: private_value"}])
def test_model_failures_are_not_marked_successful_or_echoed(payload):
    result = validate_llm_analysis(payload, FALLBACK)
    assert not result["_llm_contract"]["valid"]
    assert result["decision"] == "HOLD"
    assert "private_value" not in json.dumps(result)


def test_prompt_requires_distinct_explanations_even_for_missing_data():
    system, _ = build_professional_analysis_prompt({"market": "USStock", "symbol": "AAPL"}, "en-US")
    assert "three independent, non-empty explanations" in system
    assert "name the specific gap" in system
    for section in ("technical", "fundamental", "sentiment"):
        assert f'"{section}":""' not in system


@pytest.mark.parametrize("placeholder", [
    "[ev_aabbccdd]", "Analysis failed", "Failed to parse response", "   ",
    "ev_12345678ev_abcdef12", "[ev_12345678][ev_abcdef12]",
    "ev_12345678],,\u2003[ev_abcdef12,", "ev_" + "a" * 64,
])
def test_no_valid_contract_for_empty_or_provider_failure_sections(response, placeholder):
    response["analysis"]["technical"] = placeholder
    result = validate_llm_analysis(response, FALLBACK)
    assert not result["_llm_contract"]["valid"]
    assert "empty_llm_field:analysis.technical" in result["_llm_contract"]["warnings"]
    assert result["analysis"]["fundamental"] == "Revenue rose."


@pytest.mark.parametrize("text", [
    "ev_1234567", "ev_" + "a" * 65, ",ev_12345678", "ev_1234567ev_abcdef12",
    "[ev_12345678] Revenue rose.", "Revenue rose [ev_12345678].",
])
def test_evidence_filter_preserves_non_reference_text(text):
    assert not missing_narrative(text)


def test_evidence_filter_handles_long_separators_and_checks_the_entire_text():
    references = "[ev_12345678]" + "\t" * 50_000 + "ev_abcdef12"
    assert missing_narrative(references)
    assert not missing_narrative(references + ", Revenue rose.")


def test_reference_only_summary_preserves_valid_reasons_and_risks(response):
    from app.services.fast_analysis import FastAnalysisService

    response.update(summary="[ev_abcd1234]", key_reasons=["Revenue improved"], risks=["Demand weakened"])
    result = validate_llm_analysis(response, FALLBACK)
    assert not FastAnalysisService._replace_failed_llm_narrative(result, "")
    assert result["summary"] == ""
    assert "missing_llm_summary" in result["_llm_contract"]["warnings"]
    assert result["key_reasons"] == response["key_reasons"]
    assert result["risks"] == response["risks"]

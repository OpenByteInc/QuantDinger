"""Strict schema boundary for the explanatory LLM response."""

from __future__ import annotations

from typing import Any, Literal, Mapping

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from .contracts import ResearchView
from .narrative import missing_narrative, normalize_report_text


class AnalysisSections(BaseModel):
    model_config = ConfigDict(extra="forbid")

    technical: str = ""
    fundamental: str = ""
    sentiment: str = ""


class NarrativeClaim(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: Literal["thesis", "risk", "catalyst", "counter_argument"] = "thesis"
    text: str = Field(min_length=1)
    evidence_refs: list[str] = Field(default_factory=list)


class ResearchExplanation(BaseModel):
    model_config = ConfigDict(extra="forbid")

    text: str = Field(min_length=1, max_length=2500)
    evidence_refs: list[str] = Field(min_length=1, max_length=12)


class FastAnalysisNarrative(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    decision: Literal["BUY", "SELL", "HOLD"] = "HOLD"
    confidence: int = Field(default=50, ge=0, le=100)
    summary: str = ""
    analysis: AnalysisSections = Field(default_factory=AnalysisSections)
    research_view: ResearchView | None = None
    macro_analysis: ResearchExplanation | None = None
    disclosure_analysis: ResearchExplanation | None = None
    entry_price: float | None = Field(default=None, ge=0)
    stop_loss: float | None = Field(default=None, ge=0)
    take_profit: float | None = Field(default=None, ge=0)
    position_size_pct: int = Field(default=0, ge=0, le=100)
    timeframe: Literal["short", "medium", "long"] = "medium"
    key_reasons: list[str] = Field(default_factory=list)
    risks: list[str] = Field(default_factory=list)
    evidence_claims: list[NarrativeClaim] = Field(default_factory=list)
    technical_score: int = Field(default=50, ge=0, le=100)
    fundamental_score: int = Field(default=50, ge=0, le=100)
    sentiment_score: int = Field(default=50, ge=0, le=100)

    @field_validator("decision", mode="before")
    @classmethod
    def normalise_decision(cls, value: Any) -> Any:
        return value.upper() if isinstance(value, str) else value

    @field_validator("confidence", "entry_price", "stop_loss", "take_profit", "position_size_pct", mode="before")
    @classmethod
    def reject_boolean_numbers(cls, value: Any) -> Any:
        if isinstance(value, bool):
            raise ValueError("Boolean is not a trading parameter")
        return value


_PLAN_FIELDS = {"decision", "confidence", "entry_price", "stop_loss", "take_profit", "position_size_pct", "timeframe"}


def _known_fields(source: Mapping, model: type[BaseModel], warnings: list[str], prefix: str = "") -> dict:
    clean = {}
    for key, value in source.items():
        if key in model.model_fields:
            clean[key] = value
        else:
            name = key if isinstance(key, str) and key.isidentifier() and len(key) <= 64 else "unknown_key"
            warnings.append(f"unknown_llm_field:{prefix}{name}")
    return clean


def _clean_payload(source: Mapping, warnings: list[str]) -> dict:
    clean = _known_fields(source, FastAnalysisNarrative, warnings)
    if isinstance(clean.get("analysis"), Mapping):
        clean["analysis"] = _known_fields(clean["analysis"], AnalysisSections, warnings, "analysis.")
    if isinstance(clean.get("research_view"), Mapping):
        clean["research_view"] = _known_fields(clean["research_view"], ResearchView, warnings, "research_view.")
    for section in ("macro_analysis", "disclosure_analysis"):
        if isinstance(clean.get(section), Mapping):
            clean[section] = _known_fields(clean[section], ResearchExplanation, warnings, section + ".")
    if isinstance(clean.get("evidence_claims"), list):
        clean["evidence_claims"] = [
            _known_fields(claim, NarrativeClaim, warnings, f"evidence_claims.{index}.")
            if isinstance(claim, Mapping) else claim
            for index, claim in enumerate(clean["evidence_claims"])
        ]
    return clean


def _repair_fields(clean: dict, exc: ValidationError, fallback: Mapping, warnings: list[str]) -> FastAnalysisNarrative:
    """Discard only broken text or list items, but replace unsafe trading parameters as one unit."""
    rejected_items: dict[str, set[int]] = {}
    invalid_plan = False
    for error in exc.errors(include_input=False):
        path = error["loc"]
        warnings.append("invalid_llm_field:" + ".".join(map(str, path)))
        field = path[0]
        if field in _PLAN_FIELDS:
            invalid_plan = True
        elif field == "analysis" and len(path) > 1:
            clean[field].pop(path[1], None)
        elif field == "research_view" and len(path) > 1:
            clean[field].pop(path[1], None)
        elif len(path) > 1 and isinstance(path[1], int):
            rejected_items.setdefault(field, set()).add(path[1])
        else:
            clean.pop(field, None)
    for field, rejected in rejected_items.items():
        clean[field] = [item for index, item in enumerate(clean[field]) if index not in rejected]
    if invalid_plan:
        for key in _PLAN_FIELDS:
            clean.pop(key, None)
            if key in fallback:
                clean[key] = fallback[key]
        clean.update(decision="HOLD", position_size_pct=0)
    return FastAnalysisNarrative.model_validate(clean)


def validate_llm_analysis(
    payload: Mapping[str, Any] | None,
    fallback: Mapping[str, Any],
    *,
    known_evidence_ids: set[str] | None = None,
) -> dict[str, Any]:
    """Validate the response, reporting repairs by field path without exposing rejected values."""
    warnings: list[str] = []
    valid = isinstance(payload, Mapping)
    if not valid:
        warnings.append("invalid_llm_field:payload")
        payload = fallback
    clean = _clean_payload(payload, warnings)
    try:
        model = FastAnalysisNarrative.model_validate(clean)
    except ValidationError as exc:
        model = _repair_fields(clean, exc, fallback, warnings)
        valid = False

    result = model.model_dump(mode="json")
    if known_evidence_ids is not None:
        filtered_claims = []
        for index, claim in enumerate(result["evidence_claims"]):
            refs = [ref for ref in claim["evidence_refs"] if ref in known_evidence_ids]
            if len(refs) != len(claim["evidence_refs"]):
                warnings.append(f"claim_{index}_unknown_evidence_removed")
            if not refs:
                warnings.append(f"claim_{index}_dropped_without_evidence")
                continue
            filtered_claims.append({**claim, "evidence_refs": refs})
        result["evidence_claims"] = filtered_claims
    for section in ("macro_analysis", "disclosure_analysis"):
        detail = result.get(section)
        if not detail:
            result.pop(section, None)
        elif (missing_narrative(detail["text"]) or known_evidence_ids is None
              or not set(detail["evidence_refs"]).issubset(known_evidence_ids)):
            warnings.append("unsupported_llm_field:" + section)
            result.pop(section)
    result = normalize_report_text(result)
    view = result.pop("research_view", None) or {}
    for name, part in view.items():
        if not part:
            continue
        fields = ("trigger", "invalidation") if name in ("bull_case", "bear_case") else ("rationale",)
        if (any(missing_narrative(part[key]) for key in fields)
                or not set(part["evidence_refs"]).issubset(known_evidence_ids or set())):
            warnings.append("unsupported_llm_field:research_view." + name)
            continue
        result.setdefault("research_view", {})[name] = part
    for key, text in result["analysis"].items():
        if missing_narrative(text):
            result["analysis"][key] = ""
            warnings.append(f"empty_llm_field:analysis.{key}")
            valid = False
    if missing_narrative(result["summary"]):
        provider_failed = result["summary"].lower().startswith(("analysis failed", "failed to parse"))
        result["summary"] = "Analysis failed" if provider_failed else ""
        warnings.append("missing_llm_summary")
        valid = False
    result["_llm_contract"] = {
        "valid": valid,
        "schema_version": "fast_analysis_narrative_v1",
        "warnings": sorted(set(warnings)),
    }
    proposal = payload.get("decision")
    if (isinstance(proposal, str) and proposal.upper() in {"BUY", "SELL", "HOLD"}
            and not missing_narrative(result["summary"])):
        result["_llm_contract"]["model_decision"] = proposal.upper()
    return result


__all__ = ["FastAnalysisNarrative", "validate_llm_analysis"]

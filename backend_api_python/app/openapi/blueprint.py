"""
Human-facing API blueprint with default OpenAPI response envelopes.

Routes that return SSE streams skip the JSON envelope schemas.
"""
from __future__ import annotations

from flask_smorest import Blueprint as SmorestBlueprint

from app.openapi.schemas.common import HumanErrorEnvelopeSchema, HumanSuccessEnvelopeSchema

# Path suffixes that return text/event-stream instead of JSON envelopes.
_SSE_RULE_SUFFIXES = (
    "/aiGenerate",
    "/watchlist/stream",
)


class HumanBlueprint(SmorestBlueprint):
    """flask-smorest Blueprint that documents standard human API envelopes."""

    def route(self, rule: str, *, methods=None, **options):
        skip_envelope = any(rule.endswith(suffix) for suffix in _SSE_RULE_SUFFIXES)

        def decorator(f):
            if getattr(f, "_manual_order_idempotency", False):
                f = self.doc(parameters=[{
                    "in": "header", "name": "Idempotency-Key", "required": False,
                    "schema": {"type": "string", "pattern": "^[A-Za-z0-9_-]{16,100}$"},
                    "description": "One key per intended order. Matching completed requests replay the original response; pending or changed requests return 409. Scoped to the authenticated user and route.",
                }], responses={409: {"description": "This intent is pending or its body/query differs from the original request. Do not automatically resubmit."}})(f)
            if not skip_envelope:
                responses = (
                    getattr(f, "_apidoc", {})
                    .get("response", {})
                    .get("responses", {})
                )
                if 400 not in responses:
                    f = self.response(400, HumanErrorEnvelopeSchema)(f)
                if 200 not in responses:
                    f = self.response(200, HumanSuccessEnvelopeSchema)(f)
            return SmorestBlueprint.route(self, rule, methods=methods, **options)(f)

        return decorator

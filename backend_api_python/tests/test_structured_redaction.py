"""Regression tests for structured secret container detection, redaction, and stripping."""

from __future__ import annotations

import json

import pytest

from app.services.strategy import reject_inline_strategy_secrets
from app.utils.structured_redaction import (
    contains_structured_secret,
    redact_structured_secrets,
    strip_structured_secrets,
)


@pytest.mark.parametrize(
    "payload",
    [
        {"webhook_headers": '{"Authorization":"Bearer private","Content-Type":"application/json"}'},
        {"webhookHeaders": '{"X-Api-Key":"header-secret","Accept":"application/json"}'},
        {"nested": [{"webhook_headers": '{"X-Auth-Token":"tok-secret"}'}]},
        {"webhook_headers": "Bearer raw-token"},
        {"webhook_headers": '["Bearer raw-token"]'},
        {"webhook_headers": '"raw-json-secret"'},
        {"webhook_headers": [{"Authorization": "Bearer private", "Content-Type": "application/json"}]},
        {"webhook_headers": [("Authorization", "Bearer private"), ("Content-Type", "application/json")]},
        {"webhook_headers": ["Authorization: Bearer private", "Content-Type: application/json"]},
        {"webhook_headers": ["Bearer opaque-token"]},
    ],
)
def test_contains_structured_secret_detects_webhook_header_containers(payload):
    assert contains_structured_secret(payload) is True


@pytest.mark.parametrize(
    "payload",
    [
        {"webhook_headers": ""},
        {"webhook_headers": "   "},
        {"webhook_headers": None},
        {"webhook_headers": False},
        {"webhook_headers": {}},
        {"webhook_headers": []},
        {"webhook_headers": {"Content-Type": "application/json", "X-Trace-Id": "trace-1"}},
        {"webhook_headers": '{"Content-Type":"application/json","X-Trace-Id":"trace-1"}'},
        {"webhook_headers": '{"Authorization":""}'},
        {"webhook_headers": [("Content-Type", "application/json")]},
        {"webhook_headers": ["Content-Type: application/json"]},
        {"webhook_headers": ["   "]},
    ],
)
def test_contains_structured_secret_preserves_benign_and_empty_containers(payload):
    assert contains_structured_secret(payload) is False


def test_contains_structured_secret_honors_extra_keys_in_json_webhook_headers():
    payload = {"webhook_headers": '{"brokerCode":"ib-001","Content-Type":"application/json"}'}
    assert contains_structured_secret(payload, extra_keys={"brokercode"}) is True
    assert contains_structured_secret(payload) is False


def test_contains_structured_secret_fails_closed_past_max_depth():
    deep: dict = {"leaf": "v"}
    for _ in range(5):
        deep = {"nested": deep}
    assert contains_structured_secret(deep, max_depth=2) is True
    assert contains_structured_secret({"a": {"leaf": "v"}}, max_depth=0) is True
    assert contains_structured_secret({"a": {}}, max_depth=0) is False


def test_redact_and_strip_handle_webhook_header_sequences_and_json_strings():
    pair_payload = {
        "webhook_headers": [
            ("Authorization", "Bearer private"),
            ("Content-Type", "application/json"),
        ]
    }
    redacted_pairs = redact_structured_secrets(pair_payload)
    assert redacted_pairs["webhook_headers"] == [
        ("Authorization", "***"),
        ("Content-Type", "application/json"),
    ]
    assert strip_structured_secrets(pair_payload) == {
        "webhook_headers": [("Content-Type", "application/json")]
    }
    assert contains_structured_secret(strip_structured_secrets(pair_payload)) is False

    line_payload = {
        "webhook_headers": [
            "Authorization: Bearer private",
            "X-Api-Key: secret-key",
            "Content-Type: application/json",
        ]
    }
    redacted_lines = redact_structured_secrets(line_payload)
    assert redacted_lines["webhook_headers"] == [
        "Authorization: ***",
        "X-Api-Key: ***",
        "Content-Type: application/json",
    ]
    assert strip_structured_secrets(line_payload) == {
        "webhook_headers": ["Content-Type: application/json"]
    }
    assert contains_structured_secret(strip_structured_secrets(line_payload)) is False

    json_payload = {
        "webhook_headers": '{"Authorization":"Bearer private","Content-Type":"application/json"}'
    }
    stripped_json = strip_structured_secrets(json_payload)
    assert json.loads(stripped_json["webhook_headers"]) == {"Content-Type": "application/json"}
    assert contains_structured_secret(stripped_json) is False

    raw_payload = {"webhook_headers": "Bearer raw-secret", "webhook_url": "https://example.com/hook"}
    assert strip_structured_secrets(raw_payload) == {"webhook_url": "https://example.com/hook"}
    assert contains_structured_secret(strip_structured_secrets(raw_payload)) is False


def test_reject_inline_strategy_secrets_blocks_json_encoded_webhook_headers():
    with pytest.raises(ValueError, match="INLINE_STRATEGY_SECRETS_NOT_ALLOWED"):
        reject_inline_strategy_secrets(
            {"webhook_headers": '{"Authorization":"Bearer private","Content-Type":"application/json"}'}
        )

    reject_inline_strategy_secrets(
        {"webhook_headers": '{"Content-Type":"application/json"}'}
    )

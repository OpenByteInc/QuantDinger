"""Archived report evidence is projected at read time only."""

import inspect
import json
from unittest.mock import MagicMock

import pytest
from flask import Flask, g

from app.routes import ai_chat
from app.services import ai_report_pdf, ai_report_share, analysis_memory


@pytest.fixture
def artifact():
    return {
        "schema_version": "professional_report_v1",
        "language": "en-US",
        "instrument": {"symbol": "EXAMPLE"},
        "decision_profile": {"action": "HOLD"},
        "dimensions": [{"key": "technical", "narrative": "", "evidence_refs": ["ev_abcd1234"]}],
        "evidence_snapshot": {"observations": [
            {"evidence_id": "ev_abcd1234", "metric": "quote.price", "value": 123.45, "currency": "USD"}
        ]},
    }


def _assert_view(view, archived):
    assert "123.45" in view["executive_summary"]
    assert "123.45" in view["dimensions"][0]["narrative"]
    assert view["decision_profile"] == archived["decision_profile"]
    assert "executive_summary" not in archived
    assert archived["dimensions"][0]["narrative"] == ""


def _mock_cursor(monkeypatch, module):
    db = MagicMock()
    monkeypatch.setattr(module, "get_db_connection", lambda: db)
    return db.__enter__.return_value.cursor.return_value


def test_public_share_keeps_original_snapshot_and_recovers_on_read(artifact):
    cursor = MagicMock()
    envelope = {"report": artifact, "runtime": {"memory_id": 9}}
    cursor.fetchone.return_value = {"report_json": json.dumps(envelope)}
    share = ai_report_share.create_report_share(cursor, owner_user_id=8, source_message_id=17, language="en-US")
    stored = cursor.execute.call_args.args[1][3]
    assert json.loads(stored) == envelope

    cursor.fetchone.return_value = {"id": 5, "report_json": stored}
    result = ai_report_share.get_public_report_share(cursor, share["token"])
    _assert_view(result["report"]["report"], artifact)
    assert result["report"]["runtime"] == envelope["runtime"]
    assert "SET view_count" in cursor.execute.call_args.args[0]


@pytest.mark.parametrize("encoded", [True, False])
def test_private_chat_history_recovers_only_report_messages(monkeypatch, artifact, encoded):
    cursor = _mock_cursor(monkeypatch, ai_chat)
    monkeypatch.setattr(ai_chat, "_ensure_tables", lambda cur: None)
    monkeypatch.setattr(ai_chat, "_get_session", lambda cur, uid, sid: {"id": sid})
    raw = json.dumps(artifact) if encoded else artifact
    cursor.fetchall.return_value = [
        {"id": 1, "role": "user", "content": "example"},
        {"id": 2, "role": "assistant", "report_json": raw},
    ]
    with Flask(__name__).test_request_context("/chat/history?session_id=19"):
        g.user_id = 8
        response = inspect.unwrap(ai_chat.get_chat_history)()
    messages = response.get_json()["data"]["messages"]
    assert "report" not in messages[0] and "report_json" not in messages[1]
    _assert_view(messages[1]["report"], artifact)
    assert cursor.execute.call_args.args[1] == (19, 8)
    assert cursor.fetchall.return_value[1]["report_json"] == raw


@pytest.mark.parametrize("encoded", [True, False])
def test_analysis_history_preserves_legacy_fields_and_result_shape(monkeypatch, artifact, encoded):
    cursor = _mock_cursor(monkeypatch, analysis_memory)
    cursor.fetchone.return_value = {"cnt": 1}
    envelope = {"professional_report": artifact, "decision": "HOLD", "billing": {"credits": 7}}
    cursor.fetchall.return_value = [{
        "id": 9, "market": "USStock", "symbol": "EXAMPLE", "decision": "HOLD", "confidence": 50,
        "price_at_analysis": None, "summary": "original", "reasons": [], "scores": {},
        "indicators_snapshot": {}, "created_at": None, "was_correct": None, "actual_return_pct": None,
        "raw_result": json.dumps(envelope) if encoded else envelope,
    }]
    memory = analysis_memory.AnalysisMemory.__new__(analysis_memory.AnalysisMemory)
    item = memory.get_all_history(user_id=8)["items"][0]
    _assert_view(item["full_result"]["professional_report"], artifact)
    assert item["summary"] == "original" and item["full_result"]["billing"] == envelope["billing"]
    assert all(call.args[0].strip().startswith("SELECT") for call in cursor.execute.call_args_list)


def test_pdf_renderer_receives_recovered_legacy_artifact(monkeypatch, artifact):
    artifact["schema_version"] = "1.0"
    renderer = MagicMock(return_value=b"pdf")
    monkeypatch.setattr(ai_report_pdf, "_build_professional_report_pdf", renderer)
    assert ai_report_pdf.build_ai_report_pdf({"report": artifact}, {"symbol": "EXAMPLE"}, "en-US") == b"pdf"
    report, target, language = renderer.call_args.args
    _assert_view(report, artifact)
    assert target == {"symbol": "EXAMPLE"} and language == "en-US"

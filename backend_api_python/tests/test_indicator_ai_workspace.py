from pathlib import Path

from app.services.indicator_ai_workspace import (
    ASSET_TYPE,
    RECENT_MESSAGE_LIMIT,
    WORKSPACE_MESSAGE_LIMIT,
    code_hash,
    _owned_indicator,
)
from app.services.indicator_ai_generation import _context_block


def test_indicator_ai_workspace_uses_bounded_indicator_scoped_memory():
    assert ASSET_TYPE == "indicator"
    assert RECENT_MESSAGE_LIMIT == 8
    assert WORKSPACE_MESSAGE_LIMIT >= RECENT_MESSAGE_LIMIT
    assert WORKSPACE_MESSAGE_LIMIT <= 100


def test_indicator_ai_candidate_hash_is_stable_and_content_sensitive():
    assert code_hash("alpha") == code_hash("alpha")
    assert code_hash("alpha") != code_hash("alpha\n")
    assert len(code_hash("alpha")) == 64


def test_indicator_ai_context_preserves_a_share_market_and_symbol():
    context = _context_block({
        "market": "CNStock",
        "symbol": "600519",
        "timeframe": "1D",
    })
    assert "market=CNStock" in context
    assert "symbol=600519" in context
    assert "timeframe=1D" in context


def test_indicator_workspace_uses_explicit_modes_or_discussion_on_router_failure():
    from app.services.ai_authoring_intent import resolve_authoring_intent
    from types import SimpleNamespace

    offline = SimpleNamespace(is_configured=lambda: False)
    for prompt in ("Explain why this signal can repaint", "给我写个双均线策略", "修改失败的原因是什么", "変更しないで"):
        result = resolve_authoring_intent(prompt=prompt, asset_kind="chart_indicator", llm=offline)
        assert result["intent"] == "discussion"
    for mode in ("modify", "discussion"):
        result = resolve_authoring_intent(prompt="RSI", requested_mode=mode, asset_kind="chart_indicator", llm=offline)
        assert result["intent"] == mode and result["source"] == "explicit"


def test_indicator_generator_treats_an_empty_editor_as_a_new_native_indicator():
    contract_path = Path(__file__).parents[1] / "app" / "services" / "ai_generation_contracts.py"
    source = contract_path.read_text(encoding="utf-8")
    assert "empty or missing existing source as a normal new-indicator state" in source
    assert "Never ask the user to repeat, reconfirm, or restate" in source
    assert "translate the requested behavior into this native Python contract" in source


def test_indicator_ai_generation_keeps_candidate_separate_from_saved_code():
    route_path = Path(__file__).parents[1] / "app" / "routes" / "indicator.py"
    source = route_path.read_text(encoding="utf-8")
    assert 'intent=resolved_interaction_mode' in source
    assert 'resolve_authoring_intent(' in source
    assert 'asset_kind="chart_indicator"' in source
    assert 'billing.check_and_consume(' not in source
    assert '@stream_with_context' in source
    assert 'complete_indicator_ai_discussion_turn(' in source
    assert 'complete_indicator_ai_turn(' in source
    assert 'generate_indicator_code_candidate(' in source
    assert 'yield "data: " + _sse_json({"workspace": workspace_result})' in source

    generation_path = Path(__file__).parents[1] / "app" / "services" / "indicator_ai_generation.py"
    generation_source = generation_path.read_text(encoding="utf-8")
    assert 'fit_messages_to_budget(messages, max_tokens=48000)' in generation_source
    assert 'item.get("message_type") or "") == "discussion"' in generation_source

    workspace_path = Path(__file__).parents[1] / "app" / "services" / "indicator_ai_workspace.py"
    workspace_source = workspace_path.read_text(encoding="utf-8")
    assert '"reply_type": "discussion"' in workspace_source
    assert '"reply_type": "candidate"' in workspace_source
    assert 'candidate["base_code_matches_current"]' in workspace_source
    assert 'ValueError("change_is_not_pending")' in workspace_source
    assert "c.status AS change_status" in workspace_source
    assert "LEFT JOIN qd_ai_workspace_changes c ON c.id = m.change_id" in workspace_source


def test_indicator_ai_workspace_migration_has_all_separate_tables():
    migration = Path(__file__).parents[1] / "migrations" / "20260829_indicator_ai_workspace.sql"
    sql = migration.read_text(encoding="utf-8")
    for table in (
        "qd_ai_workspace_threads",
        "qd_ai_workspace_messages",
        "qd_ai_workspace_changes",
    ):
        assert f"CREATE TABLE IF NOT EXISTS {table}" in sql
    assert "qd_indicator_code_versions" not in sql


def test_hidden_purchased_indicator_is_rejected_before_ai_workspace_access():
    class Cursor:
        def execute(self, *_args, **_kwargs):
            return None

        def fetchone(self):
            return {
                "id": 91,
                "user_id": 7,
                "name": "Protected indicator",
                "description": "",
                "code": "secret",
                "is_buy": 1,
                "is_encrypted": 1,
            }

    import pytest

    with pytest.raises(PermissionError, match="indicator_source_hidden"):
        _owned_indicator(Cursor(), 7, 91)

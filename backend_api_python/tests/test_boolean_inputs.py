"""Regression tests for string flags at HTTP, job and authorization boundaries."""

import sqlite3
from inspect import unwrap
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock

import pytest
from flask import Flask, g

from app.services import agent_token_service, backtest_jobs, factor_research_jobs
from app.utils.flags import parse_flag, read_flag


@pytest.mark.parametrize("value", [False, 0, 0.0, "0", " FaLse ", "off", "NO"])
def test_negative_flags_override_true_defaults(value):
    assert parse_flag(value, default=True) is False


@pytest.mark.parametrize("value", [True, 1, 1.0, "1", " TRue ", "On", "YES"])
def test_positive_flags(value):
    assert parse_flag(value) is True


@pytest.mark.parametrize("value", [None, "", "unknown", 2, -1, [], {}, ["true"]])
def test_unknown_flags_do_not_use_python_truthiness(value):
    assert parse_flag(value) is False
    assert parse_flag(value, default=True) is True


def test_publication_aliases_are_consistent():
    assert read_flag({}, "vipFree", "vip_free") is False
    assert read_flag({"vipFree": "false", "vip_free": 0}, "vipFree", "vip_free") is False
    assert read_flag({"hide_code": "yes"}, "hideCode", "hide_code") is True


def invoke(handler, data, *args):
    with Flask(__name__).test_request_context(method="POST", json=data):
        g.user_id = 7
        return unwrap(handler)(*args)


@pytest.mark.parametrize("data", [{"hideCode": True, "codeHidden": "false"}, {"vipFree": "invalid"}])
def test_publication_rejects_ambiguous_flags_before_saving(monkeypatch, data):
    from app.routes import indicator, script_source_routes
    from app.services.settings import capabilities

    monkeypatch.setattr(capabilities, "is_marketplace_enabled", lambda: True)
    for handler in (indicator.save_indicator, script_source_routes.publish_script_source):
        response, status = invoke(handler, {"sourceId": 1, **data})
        assert status == 400
        assert response.json["msg"] == "Invalid or conflicting boolean publication settings."


@pytest.mark.parametrize("value,expected", [("false", False), ("0", False), ("yes", True)])
def test_limit_order_uses_requested_session(monkeypatch, value, expected):
    from app.routes import alpaca

    client = Mock()
    client.place_limit_order.return_value = SimpleNamespace(success=False, message="offline", raw={})
    monkeypatch.setattr(alpaca, "_require_connected_client", lambda: (client, None))
    invoke(alpaca.place_order, {
        "symbol": "AAPL", "side": "buy", "quantity": 1, "orderType": "limit",
        "price": 20, "extendedHours": value,
    })
    client.place_limit_order.assert_called_once()
    assert client.place_limit_order.call_args.kwargs["extended_hours"] is expected


def test_disabling_skill_forwards_a_boolean(monkeypatch):
    from app.routes import ai_chat

    update = Mock()
    monkeypatch.setattr(ai_chat, "set_skill_enabled", update)
    monkeypatch.setattr(ai_chat, "public_registry", Mock(return_value=[]))
    assert invoke(ai_chat.ai_skill_update, {"enabled": "false"}, "demo").json["code"] == 1
    update.assert_called_once_with("demo", False)
    _, status = invoke(ai_chat.ai_skill_update, {"enabled": "maybe"}, "demo")
    assert status == 400
    update.assert_called_once()


def test_sync_analysis_does_not_create_a_background_task(monkeypatch):
    from app.routes import fast_analysis

    service = Mock()
    service.analyze.return_value = {"memory_id": 10}
    monkeypatch.setattr(fast_analysis, "acquire_inflight", Mock(return_value=True))
    monkeypatch.setattr(fast_analysis, "release_inflight", Mock())
    monkeypatch.setattr(fast_analysis, "get_fast_analysis_service", lambda: service)
    monkeypatch.setattr(fast_analysis, "get_analysis_memory", lambda: pytest.fail("unexpected task"))
    response = invoke(fast_analysis.analyze, {"market": "USStock", "symbol": "V", "async_submit": "false"})
    assert response.json["data"]["memory_id"] == 10
    service.analyze.assert_called_once()


def test_disabled_quote_and_candles_do_not_fetch_market_data(monkeypatch):
    from app.routes import ai_chat

    monkeypatch.setattr(ai_chat.equity_client, "enabled", lambda *_: True)
    read = Mock(return_value={})
    monkeypatch.setattr(ai_chat.equity_client, "read", read)
    ai_chat._build_market_snapshot({
        "market": "USStock", "symbol": "V", "include_price": "false", "skip_klines": "yes",
    })
    read.assert_not_called()


def test_snapshot_options_normalize_serialized_flags():
    from app.services.ai_market_query import snapshot_options_from_plan

    options = snapshot_options_from_plan({"force_price_refresh": "no", "include_live_price": "0"})
    assert options["force_price_refresh"] is False
    assert options["include_price"] is False


@pytest.mark.parametrize("value,expected", [("false", 0), ("off", 0), ("true", 1)])
def test_monitor_and_alert_activation(monkeypatch, value, expected):
    from app.routes import portfolio

    connection = MagicMock()
    monkeypatch.setattr(portfolio, "get_db_connection", lambda: connection)
    cursor = connection.__enter__.return_value.cursor.return_value
    for handler in (portfolio.update_monitor, portfolio.update_alert):
        assert invoke(handler, {"is_active": value}, 42).json["code"] == 1
        sql, params = cursor.execute.call_args.args
        assert params[0] == expected
        assert ("is_triggered" in sql) == (handler == portfolio.update_alert and expected == 1)


def test_replacing_an_existing_disabled_alert_preserves_trigger(monkeypatch):
    from app.routes import portfolio

    with sqlite3.connect(":memory:") as db:
        db.row_factory = lambda cursor, row: dict(zip((c[0] for c in cursor.description), row))
        db.create_function("NOW", 0, lambda: 123)
        db.executescript("""
            CREATE TABLE qd_manual_positions (id, user_id, market, symbol);
            INSERT INTO qd_manual_positions VALUES (2, 7, 'USStock', 'V');
            CREATE TABLE qd_position_alerts (id, user_id, position_id, is_active, is_triggered,
                alert_type, threshold, notification_config, repeat_interval, notes, updated_at);
            INSERT INTO qd_position_alerts (id, user_id, position_id, is_active, is_triggered)
                VALUES (3, 7, 2, 1, 1);
        """)
        monkeypatch.setattr(portfolio, "get_db_connection", lambda: db)
        for value, active, triggered in [("false", 0, 1), ("on", 1, 0)]:
            response = invoke(portfolio.add_alert, {"position_id": 2, "threshold": 5, "is_active": value})
            assert response.json["code"] == 1
            assert db.execute("SELECT is_active, is_triggered FROM qd_position_alerts").fetchone() == {
                "is_active": active, "is_triggered": triggered,
            }


@pytest.mark.parametrize("flags,error", [
    ({"is_active": "off"}, "at_least_one_active_plan_required"),
    ({"is_lifetime": "false", "duration_days": 0}, "duration_required_for_fixed_term_plan"),
    ({"is_popular": "unknown"}, "invalid_plan_values"),
    ({"referral_eligible": []}, "invalid_plan_values"),
])
def test_plan_flags_do_not_bypass_validation(flags, error):
    from app.services.billing_service import BillingService

    plan = {"code": "test", "price_usd": 20, "duration_days": 30, **flags}
    assert BillingService().save_membership_plans([plan])[1] == error


DATES = {"startDate": "2025-01-01", "endDate": "2025-01-31"}


@pytest.mark.parametrize("extra,leverage,persist", [
    ({}, 1, True),
    ({"leverageEnabled": "false", "leverage": "stale", "persist": "0"}, 1, False),
    ({"leverageEnabled": "on", "leverage": 3, "persist": "no"}, 3, False),
])
def test_backtest_and_persisted_worker_agree(monkeypatch, extra, leverage, persist):
    from app.routes import backtest_center

    manifest = SimpleNamespace(leverage_allowed=True, max_leverage=5)
    monkeypatch.setattr(backtest_center, "_source", lambda *_: ("code", 1, 2, "test"))
    monkeypatch.setattr(backtest_center, "inspect_strategy_v2", lambda _: SimpleNamespace(manifest=manifest))
    body = {**DATES, **extra}
    job = backtest_center._job_payload(backtest_center._prepare_run(body, 7), body)
    assert job["leverageEnabled"] is (leverage > 1)
    assert job["leverage"] == leverage
    assert job["persist"] is persist
    service = Mock()
    service.run.return_value = (1, {})
    for payload in (job, {**job, **extra}):
        backtest_jobs.run_backtest_job(payload, service=service)
        sent = service.run.call_args.kwargs
        assert sent["leverage_enabled"] is (leverage > 1)
        assert sent["leverage"] == leverage
        assert sent["persist"] is persist


def test_factor_research_and_stored_result_use_same_flag():
    service, repository = Mock(), Mock()
    service.research_factor.return_value = {}
    factor_research_jobs.run_factor_research_job(
        {**DATES, "__user_id": 7, "neutralizeIndustry": "false"}, service=service, repository=repository
    )
    for method in (service.research_factor, repository.persist_run):
        assert method.call_args.kwargs["neutralize_industry"] is False


def test_issuance_log_uses_token_id_without_disclosing_name_or_token(monkeypatch):
    connection = MagicMock()
    cursor = connection.__enter__.return_value.cursor.return_value
    cursor.fetchone.return_value = {"id": 42}
    log = Mock()
    monkeypatch.setattr(agent_token_service, "ensure_agent_gateway_schema", lambda: None)
    monkeypatch.setattr(agent_token_service, "get_db_connection", lambda: connection)
    monkeypatch.setattr(agent_token_service, "is_saas_mode", lambda: True)
    monkeypatch.setattr(agent_token_service.logger, "info", log)
    body = {"name": "private display name\nforged log line", "scopes": ["R"]}
    issued = agent_token_service.issue_agent_token(7, body, allow_c_scope=True)
    assert issued["name"] == body["name"]
    template, *args = log.call_args.args
    message = template % tuple(args)
    assert "user_id=7 token_id=42" in message
    assert "private display name" not in message
    assert "\n" not in message
    assert issued["token"] not in message


def trading_token(**fields):
    return agent_token_service._parse_issue_body({"name": "test", "scopes": ["T"], **fields}, allow_c_scope=True)


@pytest.mark.parametrize("value", ["false", "true", 0, 1, None, [], {}])
def test_paper_only_requires_a_boolean(value):
    with pytest.raises(agent_token_service.TokenIssueError, match="paper_only"):
        trading_token(paper_only=value, ack_live_trading_risk=True)


@pytest.mark.parametrize("value", [False, "false", "true", 1, None, ["yes"]])
def test_live_acknowledgement_must_be_literal_true(value):
    with pytest.raises(agent_token_service.TokenIssueError, match="ack_live_trading_risk"):
        trading_token(paper_only=False, ack_live_trading_risk=value)


def test_live_scope_requires_explicit_opt_in():
    assert trading_token()["paper_only"] is True
    assert trading_token(paper_only=False, ack_live_trading_risk=True)["paper_only"] is False

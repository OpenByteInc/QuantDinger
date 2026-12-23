from app.routes.agent_v1 import quick_trade


def test_agent_live_trading_requires_global_live_execution(monkeypatch):
    monkeypatch.setenv("AGENT_LIVE_TRADING_ENABLED", "true")
    monkeypatch.setattr(quick_trade, "is_live_trading_enabled", lambda: False)

    assert quick_trade._live_trading_kill_switch() is False


def test_agent_live_trading_requires_agent_switch(monkeypatch):
    monkeypatch.setenv("AGENT_LIVE_TRADING_ENABLED", "false")
    monkeypatch.setattr(quick_trade, "is_live_trading_enabled", lambda: True)

    assert quick_trade._live_trading_kill_switch() is False


def test_agent_live_trading_is_enabled_only_when_both_switches_are_on(monkeypatch):
    monkeypatch.setenv("AGENT_LIVE_TRADING_ENABLED", "true")
    monkeypatch.setattr(quick_trade, "is_live_trading_enabled", lambda: True)

    assert quick_trade._live_trading_kill_switch() is True


def test_agent_live_trading_defaults_match_settings_and_token_policy(monkeypatch):
    from app.services.agent_token_service import agent_live_trading_enabled
    from app.services.settings.schema.trading import SCHEMA

    monkeypatch.delenv("AGENT_LIVE_TRADING_ENABLED", raising=False)
    monkeypatch.delenv("LIVE_TRADING_ENABLED", raising=False)
    field = next(i for i in SCHEMA["trading"]["items"] if i["key"] == "AGENT_LIVE_TRADING_ENABLED")
    assert field["default"].lower() == "true"
    assert agent_live_trading_enabled() and quick_trade._live_trading_kill_switch()
    for value in ("false", "0", "off", "invalid", ""):
        monkeypatch.setenv("AGENT_LIVE_TRADING_ENABLED", value)
        assert not agent_live_trading_enabled()
        assert not quick_trade._live_trading_kill_switch()

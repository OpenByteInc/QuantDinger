import pytest

import app.utils.config_loader as config_loader
from app.utils.config_loader import _convert_config_value, clear_config_cache, load_addon_config


@pytest.fixture(autouse=True)
def reset_config_cache():
    clear_config_cache()
    config_loader._env_loaded = True
    yield
    clear_config_cache()
    config_loader._env_loaded = True


@pytest.mark.parametrize("raw", ["false", "0", "no", "off", "FALSE", " False "])
def test_boolean_config_false_values_stay_false(raw):
    assert _convert_config_value(raw, "bool") is False


@pytest.mark.parametrize("raw", ["true", "1", "yes", "on", "TRUE", " True "])
def test_boolean_config_true_values_stay_true(raw):
    assert _convert_config_value(raw, "bool") is True


def test_boolean_environment_flags_can_be_disabled(monkeypatch):
    monkeypatch.setenv("ENABLE_CACHE", "false")
    monkeypatch.setenv("ENABLE_REQUEST_LOG", "off")
    monkeypatch.setenv("FINNHUB_FREE_ONLY", "0")
    monkeypatch.setenv("LLM_USE_SYSTEM_PROXY", "no")
    clear_config_cache()
    config_loader._env_loaded = True

    config = load_addon_config()

    assert config["app"]["enable_cache"] is False
    assert config["app"]["enable_request_log"] is False
    assert config["finnhub"]["free_only"] is False
    assert config["llm"]["use_system_proxy"] is False

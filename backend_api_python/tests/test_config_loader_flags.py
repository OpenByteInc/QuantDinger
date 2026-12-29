"""Exercise the environment mapping and the cached configuration seen by callers."""
import pytest

from app.config.settings import Config
from app.utils import config_loader


@pytest.fixture
def isolated_flags(monkeypatch):
    monkeypatch.setattr(config_loader, "_config_cache", None)
    monkeypatch.setattr(config_loader, "_load_env_files_once", lambda: None)
    for key in ("ENABLE_CACHE", "ENABLE_REQUEST_LOG", "FINNHUB_FREE_ONLY", "LLM_USE_SYSTEM_PROXY"):
        monkeypatch.delenv(key, raising=False)


@pytest.mark.parametrize("raw", ("1", "true", " YeS ", "oN", " TRUE "))
def test_explicit_true_flags(raw, isolated_flags, monkeypatch):
    monkeypatch.setenv("ENABLE_CACHE", raw)
    assert Config.ENABLE_CACHE is True


@pytest.mark.parametrize("raw", ("0", "false", "no", " off ", " FaLsE ", "disabled", "unexpected"))
def test_non_affirmative_flags_remain_off(raw, isolated_flags, monkeypatch):
    monkeypatch.setenv("ENABLE_REQUEST_LOG", raw)
    assert Config.ENABLE_REQUEST_LOG is False


def test_config_maps_each_flag_and_preserves_defaults(isolated_flags, monkeypatch):
    assert Config.ENABLE_CACHE is False
    assert Config.ENABLE_REQUEST_LOG is True
    monkeypatch.setenv("ENABLE_REQUEST_LOG", "yes")
    monkeypatch.setattr(config_loader, "_env_loaded", True)
    config_loader.clear_config_cache()
    assert Config.ENABLE_REQUEST_LOG is True
    monkeypatch.setenv("ENABLE_CACHE", "false")
    monkeypatch.setenv("ENABLE_REQUEST_LOG", "0")
    monkeypatch.setenv("FINNHUB_FREE_ONLY", "no")
    monkeypatch.setenv("LLM_USE_SYSTEM_PROXY", "off")
    assert Config.ENABLE_REQUEST_LOG is True  # Cached until the next reload.
    config_loader.clear_config_cache()
    cfg = config_loader.load_addon_config()
    assert Config.ENABLE_CACHE is False
    assert Config.ENABLE_REQUEST_LOG is False
    assert cfg["finnhub"]["free_only"] is False
    assert cfg["llm"]["use_system_proxy"] is False

from types import SimpleNamespace
from unittest.mock import Mock

from app.services import search as search_module
from app.services.search_models import SearchResponse, SearchResult
from app.utils.config_loader import clear_config_cache


def _set_search_env(monkeypatch, **overrides):
    values = {
        "SEARCH_PROVIDER": "tavily",
        "SEARCH_MAX_RESULTS": "10",
        "TAVILY_API_KEYS": "",
        "SERPAPI_KEYS": "",
        "ALPHA_VANTAGE_API_KEY": "",
        "SEARCH_GOOGLE_API_KEY": "",
        "SEARCH_GOOGLE_CX": "",
        "SEARCH_GOOGLE_BASE_URL": "",
        "SEARCH_SEARXNG_BASE_URL": "",
        "GDELT_MAX_RESULTS": "10",
    }
    values.update(overrides)
    for key, value in values.items():
        monkeypatch.setenv(key, value)
    clear_config_cache()


def test_stock_news_keeps_request_fields_out_of_logs(monkeypatch):
    logger = Mock()
    monkeypatch.setattr(search_module, "logger", logger)
    service = SimpleNamespace(search_with_fallback=Mock())
    name, code, market = "Company\nName", "AB\rCD", "Other\r\nMarket"

    search_module.SearchService.search_stock_news(service, code, name, market)

    query, limit, days = service.search_with_fallback.call_args.args
    assert query == f"{name} {code} latest news"
    assert limit == 5 and days in (1, 2, 3)
    logger.info.assert_called_once_with("Searching stock news, days=%d", days)


def test_settings_schema_exposes_only_supported_search_providers():
    from app.services.settings.schema import CONFIG_SCHEMA

    fields = {item['key']: item for group in CONFIG_SCHEMA.values() for item in group['items']}
    assert fields['SEARCH_PROVIDER']['options'] == [
        'tavily', 'searxng', 'gdelt', 'serpapi', 'google', 'duckduckgo', 'none',
    ]
    assert 'SEARCH_BING_API_KEY' not in fields


def test_selected_provider_runs_first_then_registered_fallbacks(monkeypatch):
    _set_search_env(
        monkeypatch,
        SEARCH_PROVIDER="google",
        SEARCH_GOOGLE_API_KEY="google-key",
        SEARCH_GOOGLE_CX="google-cx",
        TAVILY_API_KEYS="tavily-key",
        SERPAPI_KEYS="serp-key",
        ALPHA_VANTAGE_API_KEY="alpha-key",
    )
    try:
        service = search_module.SearchService()
        assert [provider.name for provider in service._providers] == [
            "Google",
            "Tavily",
            "GDELT",
            "SerpAPI",
            "AlphaVantage",
            "DuckDuckGo",
        ]
    finally:
        clear_config_cache()


def test_global_result_limit_caps_every_fallback_attempt():
    calls = []

    def provider(name, succeeds):
        def run(query, max_results, days):
            calls.append((name, max_results))
            results = [SearchResult(name, "snippet", "https://example.com", name)] if succeeds else []
            return SearchResponse(query, results, name, success=succeeds)

        return SimpleNamespace(name=name, is_available=True, search=run)

    service = object.__new__(search_module.SearchService)
    service.max_results = 3
    service._providers = [provider("First", False), provider("Second", True)]

    response = service.search_with_fallback("query", max_results=10)

    assert response.provider == "Second"
    assert calls == [("First", 3), ("Second", 3)]


def test_legacy_search_honours_date_restrict_when_days_is_not_given():
    calls = []

    def run(query, max_results, days):
        calls.append(days)
        return SearchResponse(query, [], "Stub", success=False)

    service = object.__new__(search_module.SearchService)
    service.max_results = 10
    service._providers = [SimpleNamespace(name="Stub", is_available=True, search=run)]

    service.search("query", num_results=5, date_restrict="d1")
    service.search("query", num_results=5, date_restrict="w2")
    service.search("query", num_results=5)
    service.search("query", num_results=5, date_restrict="d1", days=30)
    service.search("query", num_results=5, date_restrict="invalid")

    assert calls == [1, 14, 7, 30, 7]


def test_gdelt_result_limit_is_effective(monkeypatch):
    _set_search_env(monkeypatch, GDELT_MAX_RESULTS="2")
    captured = {}

    def get(url, **kwargs):
        captured.update(kwargs.get("params") or {})
        return SimpleNamespace(
            raise_for_status=lambda: None,
            json=lambda: {
                "articles": [
                    {"title": f"Article {index}", "url": f"https://example.com/{index}"}
                    for index in range(5)
                ]
            },
        )

    monkeypatch.setattr(search_module.requests, "get", get)
    try:
        response = search_module.GDELTSearchProvider()._do_search("query", "free", 10)
        assert response.success
        assert captured["maxrecords"] == 2
        assert len(response.results) == 2
    finally:
        clear_config_cache()


def test_google_search_base_url_defaults_and_overrides(monkeypatch):
    from app.services.settings.schema import CONFIG_SCHEMA

    fields = {item['key']: item for group in CONFIG_SCHEMA.values() for item in group['items']}
    assert fields['SEARCH_GOOGLE_BASE_URL']['default'] == "https://www.googleapis.com/customsearch/v1"
    assert search_module.DEFAULT_GOOGLE_SEARCH_BASE_URL == "https://www.googleapis.com/customsearch/v1"

    captured = []

    class _DummyResponse:
        status_code = 200
        def raise_for_status(self):
            return None
        def json(self):
            return {"items": []}

    def _fake_get(url, params=None, timeout=None):
        captured.append((url, params))
        return _DummyResponse()

    monkeypatch.setattr(search_module.requests, "get", _fake_get)

    default_provider = search_module.GoogleSearchProvider("dummy", "cx-id")
    default_provider._do_search("nvda", "dummy", 5)
    assert captured[-1][0] == "https://www.googleapis.com/customsearch/v1"

    override = "http://localhost:8080/customsearch/v1"
    custom_provider = search_module.GoogleSearchProvider("dummy", "cx-id", base_url=override)
    custom_provider._do_search("nvda", "dummy", 5)
    assert captured[-1][0] == override


def test_tavily_rest_fallback_uses_tavily_endpoint(monkeypatch):
    captured = []

    class _DummyResponse:
        status_code = 200
        def raise_for_status(self):
            return None
        def json(self):
            return {"results": []}

    def _fake_post(url, headers=None, json=None, timeout=None):
        captured.append(url)
        return _DummyResponse()

    monkeypatch.setattr(search_module.requests, "post", _fake_post)

    provider = search_module.TavilySearchProvider(["dummy-key"])
    provider._do_search_rest("nvda", "dummy-key", 5)
    assert captured == ["https://api.tavily.com/search"]

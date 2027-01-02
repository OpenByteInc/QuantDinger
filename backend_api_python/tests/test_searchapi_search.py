import json
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import requests

from app.config import APIKeys
from app.services import search as search_module
from app.services import searchapi_search as module
from app.services.market_data_collector import MarketDataCollector
from app.utils.config_loader import clear_config_cache

KEY = "searchapi-secret-key"
IMAGE = "data:image/png;base64,iVBORw0KGgo="
GOTO = "https://www.google.com/goto?url=CAES"
NO_RESULTS = "Google didn't return any results."
ROW = {
    "title": "Cloudflare earnings",
    "link": "https://www.example.com/a",
    "domain": "www.example.com",
    "snippet": "Text",
    "date": "2 days ago",
}


def _payload(*rows, **extra):
    return {"search_metadata": {"status": "Success"}, "organic_results": list(rows), **extra}


def _reply(body, status=200):
    return SimpleNamespace(status_code=status, json=lambda: body)


@pytest.fixture
def get(monkeypatch):
    mock = Mock(return_value=_reply(_payload(ROW)))
    monkeypatch.setattr(module.requests, "get", mock)
    return mock


@pytest.fixture
def log(monkeypatch):
    logger = Mock()
    monkeypatch.setattr(module, "logger", logger)
    return logger


@pytest.fixture
def provider():
    return module.SearchApiSearchProvider([KEY])


def test_request_and_result(get, provider):
    response = provider.search("Cloudflare NET", max_results=5, days=1)

    get.assert_called_once_with(
        "https://www.searchapi.io/api/v1/search",
        headers={"Authorization": f"Bearer {KEY}"},
        params={"engine": "google", "q": "Cloudflare NET", "time_period": "last_day"},
        timeout=15,
    )
    assert response.success
    assert response.provider == "SearchApi"
    assert response.to_list() == [
        {
            "title": "Cloudflare earnings",
            "link": "https://www.example.com/a",
            "snippet": "Text",
            "source": "example.com",
            "published": "2 days ago",
            "sentiment": "neutral",
        }
    ]


@pytest.mark.parametrize(
    ("days", "period"),
    [(1, "last_day"), (3, "last_week"), (7, "last_week"), (14, "last_month"), (90, "last_year"), (3650, None)],
)
def test_time_period_covers_the_requested_days(get, provider, days, period):
    provider.search("query", days=days)
    assert get.call_args.kwargs["params"].get("time_period") == period


def test_result_limit(get, provider):
    get.return_value = _reply(_payload(*[ROW] * 9))
    assert len(provider.search("query", max_results=3).results) == 3


def test_image_data_never_reaches_the_results(get, provider):
    row = {**ROW, "favicon": IMAGE, "thumbnail": IMAGE, "rich_snippet": {"images": [IMAGE]}}
    get.return_value = _reply(_payload(row, knowledge_graph={"image": IMAGE}))

    response = provider.search("query")

    assert "data:image" not in json.dumps(response.to_list()) + response.to_context()
    assert response.results[0].title == ROW["title"]


def test_source_names_the_site_behind_a_redirect_link(get, provider):
    get.return_value = _reply(
        _payload(
            {**ROW, "link": GOTO, "domain": "www.cnbc.net"},
            {"title": "", "link": GOTO},
            {"title": "No link"},
            {"title": "Script", "link": "javascript:alert(1)"},
        )
    )

    results = provider.search("query").results

    assert [(r.source, r.title, r.url) for r in results] == [
        ("cnbc.net", ROW["title"], GOTO),
        ("google.com", GOTO, GOTO),
    ]
    # A site name in the title would make this article look like news about the ticker NET.
    news = {"title": "Oil prices rise", "snippet": "Text"}
    get.return_value = _reply(_payload({**ROW, **news, "link": GOTO, "domain": "www.cnbc.net"}))
    title = provider.search("query").results[0].title
    assert MarketDataCollector._news_relevance("USStock", "NET", "Cloudflare", title) == "background"


@pytest.mark.parametrize(
    "body",
    [
        _payload(),
        {"search_metadata": {"status": "Success"}},
        {"search_metadata": {"status": "Success"}, "error": NO_RESULTS},
    ],
)
def test_empty_search_is_not_a_failure(get, provider, body):
    get.return_value = _reply(body)
    response = provider.search("query")
    assert response.success
    assert response.results == []


@pytest.mark.parametrize(
    ("status", "body", "message"),
    [
        (401, {"error": "Invalid API key."}, "HTTP 401, check SEARCHAPI_API_KEYS. Invalid API key."),
        (429, {"error": "Too many requests."}, "HTTP 429. Too many requests."),
        (500, None, "HTTP 500."),
        (200, _payload(ROW, error="Search failed."), "Search failed."),
        (200, {"error": NO_RESULTS}, NO_RESULTS),
        (200, {"search_metadata": {}}, "Unexpected response"),
        (200, {"search_metadata": {"status": "Success"}, "organic_results": "x"}, "Unexpected response"),
        (200, [], "Unexpected response"),
        (200, _payload({"title": "No link"}), "No result has a usable link"),
    ],
)
def test_failure_is_not_an_empty_search(get, provider, log, status, body, message):
    get.return_value = _reply(body, status)

    response = provider.search("query")

    assert not response.success
    assert response.error_message == message
    log.warning.assert_called_once_with("[%s] %s", "SearchApi", message)


def test_timeout_and_invalid_json(get, provider, log):
    get.side_effect = requests.ReadTimeout("Read timed out")
    assert provider.search("query").error_message == "Request failed: ReadTimeout"

    get.side_effect = None
    get.return_value = SimpleNamespace(status_code=200, json=Mock(side_effect=ValueError("not JSON")))
    assert provider.search("query").error_message == "Unexpected response"


@pytest.mark.parametrize("key", ["bad\nkey", "clé"])
def test_invalid_key_characters_are_not_repeated(get, log, key):
    response = module.SearchApiSearchProvider([key])._do_search("query", key, 5)

    assert response.error_message == "SEARCHAPI_API_KEYS contains invalid characters"
    assert key not in str(log.mock_calls)
    get.assert_not_called()


def test_concurrent_searches_keep_their_own_results(get, provider):
    get.side_effect = lambda *args, **kwargs: _reply(_payload({**ROW, "title": kwargs["params"]["q"]}))
    queries = [f"query {index}" for index in range(20)]

    with ThreadPoolExecutor(4) as pool:
        titles = list(pool.map(lambda query: provider.search(query).results[0].title, queries))

    assert titles == queries


def test_service_uses_searchapi_when_it_is_selected(get, monkeypatch):
    for name in ("TAVILY_API_KEYS", "SERPAPI_KEYS", "SEARCH_SEARXNG_BASE_URL"):
        monkeypatch.setenv(name, "")
    monkeypatch.setenv("SEARCH_PROVIDER", "searchapi")
    monkeypatch.setenv("SEARCHAPI_API_KEYS", f"{KEY}, second-key")
    clear_config_cache()
    try:
        assert APIKeys.SEARCHAPI_API_KEYS == [KEY, "second-key"]
        service = search_module.SearchService()
        assert service._providers[0].name == "SearchApi"
        assert service.search("query", num_results=5)[0]["title"] == ROW["title"]
        assert next(p for p in service.provider_status() if p["provider"] == "SearchApi")["note"] == "ready"
    finally:
        clear_config_cache()


def test_searchapi_is_off_without_a_key(monkeypatch):
    monkeypatch.setenv("SEARCHAPI_API_KEYS", "")
    clear_config_cache()
    try:
        service = search_module.SearchService()
        assert "SearchApi" not in [provider.name for provider in service._providers]
        status = next(p for p in service.provider_status() if p["provider"] == "SearchApi")
        assert "SEARCHAPI_API_KEYS" in status["note"]
        assert not status["configured"]
    finally:
        clear_config_cache()

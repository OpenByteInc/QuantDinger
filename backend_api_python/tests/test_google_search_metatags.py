from unittest.mock import MagicMock, patch

from app.services.search import GoogleSearchProvider


def _response(items):
    resp = MagicMock()
    resp.status_code = 200
    resp.json.return_value = {"items": items}
    return resp


def test_google_result_with_empty_metatags_is_kept():
    items = [
        {"title": "A", "snippet": "a", "link": "https://a.example", "pagemap": {"metatags": []}},
        {"title": "B", "snippet": "b", "link": "https://b.example",
         "pagemap": {"metatags": [{"article:published_time": "2026-01-02"}]}},
        {"title": "C", "snippet": "c", "link": "https://c.example", "pagemap": None},
    ]
    with patch("app.services.search.requests.get", return_value=_response(items)):
        out = GoogleSearchProvider("key", "cx")._do_search("q", "key", 5)
    assert out.success, out.error_message
    assert [r.title for r in out.results] == ["A", "B", "C"]
    assert out.results[1].published_date == "2026-01-02"

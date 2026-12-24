"""Google web search through SearchApi (https://www.searchapi.io/)."""
from typing import Any, Dict, List, Optional

import requests

from app.services.search_models import BaseSearchProvider, SearchResponse, SearchResult
from app.utils.logger import get_logger

logger = get_logger(__name__)

SEARCHAPI_URL = "https://www.searchapi.io/api/v1/search"
_NO_RESULTS_ERROR = "didn't return any results"


def _time_period(days: int) -> Optional[str]:
    """Return the shortest SearchApi period that covers the requested days."""
    for limit, period in ((1, "last_day"), (7, "last_week"), (30, "last_month"), (365, "last_year")):
        if days <= limit:
            return period
    return None


class SearchApiSearchProvider(BaseSearchProvider):
    """Search Google with SearchApi."""

    def __init__(self, api_keys: List[str]):
        super().__init__(api_keys, "SearchApi")

    def _do_search(self, query: str, api_key: str, max_results: int, days: int = 7) -> SearchResponse:
        """Query SearchApi and report a failed request as a failure, not as an empty search."""
        # requests quotes an invalid header value in its error, and with it the key.
        if not (api_key.isascii() and api_key.isprintable()):
            return self._failure(query, "SEARCHAPI_API_KEYS contains invalid characters")

        params = {"engine": "google", "q": query}
        period = _time_period(days)
        if period:
            params["time_period"] = period

        try:
            response = requests.get(
                SEARCHAPI_URL,
                headers={"Authorization": f"Bearer {api_key}"},
                params=params,
                timeout=15,
            )
        except requests.RequestException as exc:
            return self._failure(query, f"Request failed: {type(exc).__name__}")

        try:
            data = response.json()
        except ValueError:
            data = None
        data = data if isinstance(data, dict) else {}
        metadata = data.get("search_metadata")
        succeeded = isinstance(metadata, dict) and metadata.get("status") == "Success"
        error = str(data.get("error") or "")
        rows = data.get("organic_results")

        if response.status_code in (401, 403):
            return self._failure(query, f"HTTP {response.status_code}, check SEARCHAPI_API_KEYS. {error}")
        if response.status_code != 200:
            return self._failure(query, f"HTTP {response.status_code}. {error}")
        if error and not (succeeded and _NO_RESULTS_ERROR in error):
            return self._failure(query, error)
        if not isinstance(rows, list):
            if rows is not None or not succeeded:
                return self._failure(query, "Unexpected response")
            rows = []

        results = [self._parse_row(row) for row in rows if self._has_web_link(row)]
        if rows and not results:
            return self._failure(query, "No result has a usable link")
        return SearchResponse(query=query, results=results[:max_results], provider=self.name)

    @staticmethod
    def _has_web_link(row: Any) -> bool:
        link = row.get("link") if isinstance(row, dict) else None
        return isinstance(link, str) and link.startswith(("http://", "https://"))

    def _parse_row(self, row: Dict[str, Any]) -> SearchResult:
        # Rows also carry base64 favicons and thumbnails, so only the text fields are copied.
        link = row["link"]
        # Some links are Google redirects, so the site comes from the domain field. It stays out of
        # the title, because news relevance matches tickers such as NET against the title.
        domain = str(row.get("domain") or "").removeprefix("www.")
        return SearchResult(
            title=row.get("title") or link,
            snippet=str(row.get("snippet") or "")[:500],
            url=link,
            source=domain or self._extract_domain(link),
            published_date=row.get("date"),
        )

    def _failure(self, query: str, message: str) -> SearchResponse:
        message = message.strip()
        logger.warning("[%s] %s", self.name, message)
        return SearchResponse(
            query=query, results=[], provider=self.name, success=False, error_message=message
        )

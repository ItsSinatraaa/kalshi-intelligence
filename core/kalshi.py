"""Minimal public market-data client. This module never places orders."""
import logging
import requests
from .config import BASE_URL

logger = logging.getLogger(__name__)


class KalshiClient:
    """Read-only client for Kalshi's public market-data endpoints."""

    def __init__(self):
        self.session = requests.Session()
        self.session.headers.update({
            "User-Agent": "KalshiIntelligence/2.1 (+read-only market data)",
            "Accept": "application/json",
        })
        self.base_url = BASE_URL.rstrip("/")

    def close(self):
        self.session.close()

    def _get(self, path, params=None, timeout=(8, 25)):
        url = f"{self.base_url}/{path.lstrip('/')}"
        try:
            response = self.session.get(url, params=params, timeout=timeout)
        except requests.exceptions.ConnectTimeout:
            logger.warning("Kalshi connect timeout: host=%s endpoint=/%s", self.base_url.split("/")[2], path)
            raise
        except requests.exceptions.ReadTimeout:
            logger.warning("Kalshi read timeout: host=%s endpoint=/%s", self.base_url.split("/")[2], path)
            raise
        if response.status_code == 429:
            retry_after = response.headers.get("Retry-After")
            logger.warning("Kalshi HTTP 429: endpoint=/%s retry_after=%s", path, retry_after or "not supplied")
            raise requests.HTTPError(
                f"Kalshi rate limit (HTTP 429) on /{path}; Retry-After={retry_after or 'not supplied'}",
                response=response,
            )
        try:
            response.raise_for_status()
        except requests.HTTPError:
            logger.exception("Kalshi HTTP request failed: endpoint=/%s status=%s", path, response.status_code)
            raise
        return response

    def get_series_categories(self, max_pages=20):
        """Return the complete series-ticker -> discovery-category catalog.

        Kalshi's public GET /series endpoint returns the series catalog; unlike
        /markets and /events, its documented list response does not require a
        cursor/limit walk. We still follow a cursor if the server supplies one,
        but never assume that a requested page size creates pagination.
        """
        mapping = {}
        cursor = None
        page_limit = max(1, min(int(max_pages), 20))
        for _ in range(page_limit):
            params = {"cursor": cursor} if cursor else None
            payload = self._get("series", params=params, timeout=(8, 25)).json()
            for item in payload.get("series", []):
                ticker = item.get("ticker")
                if not ticker:
                    continue
                category = item.get("category")
                categories = item.get("categories") or []
                if not category and isinstance(categories, str):
                    category = categories
                if not category and isinstance(categories, list) and categories:
                    first = categories[0]
                    category = first.get("name") or first.get("category") if isinstance(first, dict) else first
                if category and str(category).strip():
                    mapping[str(ticker)] = str(category).strip()
            cursor = payload.get("cursor")
            if not cursor:
                break
        if not mapping:
            raise ValueError("Kalshi series catalog returned no categorized series")
        logger.info("Loaded %s categorized series across %s request(s)", len(mapping), _ + 1)
        return mapping

    def get_open_markets(self, max_pages=1):
        """Fetch up to 1,000 open markets in one request to avoid pagination bursts."""
        found, cursor = {}, None
        page_limit = max(1, min(int(max_pages), 2))
        for _ in range(page_limit):
            # Kalshi's markets endpoint accepts a page limit up to 1,000.
            # A larger page gives the category scanner broader coverage without
            # multiplying requests and increasing the chance of HTTP 429.
            params = {"status": "open", "limit": 1000}
            if cursor:
                params["cursor"] = cursor
            payload = self._get("markets", params=params).json()
            for market in payload.get("markets", []):
                ticker = market.get("ticker")
                if ticker:
                    found[ticker] = market
            cursor = payload.get("cursor")
            if not cursor:
                break
        return list(found.values())

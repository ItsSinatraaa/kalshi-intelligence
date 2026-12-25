"""Read-only Kalshi market-data client.

The regular market feed explicitly excludes multivariate combo markets. A separate,
slower MVE feed keeps Exotics visible without allowing newly-created combo markets
to crowd every other category out of the first market-list page.
"""
import logging
import requests
from urllib.parse import quote
from .config import BASE_URL

logger = logging.getLogger(__name__)


class KalshiClient:
    """Read-only client for Kalshi's public market-data endpoints."""

    def __init__(self):
        self.session = requests.Session()
        self.session.headers.update({
            "User-Agent": "KalshiIntelligence/2.2 (+read-only market data)",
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

    @staticmethod
    def _category_value(item):
        """Extract the primary series category, tolerating the categories array shape."""
        category = item.get("category")
        if isinstance(category, dict):
            category = category.get("name") or category.get("category")
        if category and str(category).strip():
            return str(category).strip()
        categories = item.get("categories") or []
        if isinstance(categories, str):
            return categories.strip() or None
        if isinstance(categories, list):
            for value in categories:
                if isinstance(value, dict):
                    value = value.get("name") or value.get("category") or value.get("title")
                if value and str(value).strip():
                    return str(value).strip()
        return None

    def get_market(self, ticker):
        """Fetch one market's official lifecycle status and settlement result."""
        safe_ticker = quote(str(ticker), safe="")
        payload = self._get(f"markets/{safe_ticker}").json()
        market = payload.get("market")
        if not isinstance(market, dict):
            raise ValueError(f"Kalshi returned no market object for {ticker}")
        return market

    def get_event(self, event_ticker):
        """Fetch event metadata for a selected market so its matchup is identifiable."""
        safe_ticker = quote(str(event_ticker), safe="")
        payload = self._get(f"events/{safe_ticker}").json()
        event = payload.get("event")
        if not isinstance(event, dict):
            raise ValueError(f"Kalshi returned no event object for {event_ticker}")
        return event

    def get_series_categories(self):
        """Fetch the series catalog once; /series is a catalog response, not a cursor page."""
        payload = self._get("series", timeout=(8, 25)).json()
        mapping = {}
        for item in payload.get("series", []):
            ticker = item.get("ticker")
            category = self._category_value(item)
            if ticker and category:
                mapping[str(ticker)] = category
        if not mapping:
            raise ValueError("Kalshi series catalog returned no categorized series")
        distinct = sorted({v for v in mapping.values()})
        logger.info("Loaded %s categorized series across %s categories: %s",
                    len(mapping), len(distinct), ", ".join(distinct[:20]))
        return mapping

    def _get_open_markets(self, mve_filter, max_pages=1):
        """Fetch one or two bounded pages for exactly one MVE class."""
        found, cursor = {}, None
        page_limit = max(1, min(int(max_pages), 2))
        for _ in range(page_limit):
            params = {"status": "open", "limit": 1000, "mve_filter": mve_filter}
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

    def get_open_markets(self, max_pages=1):
        """Get ordinary (non-multivariate) open markets across the regular catalog."""
        markets = self._get_open_markets("exclude", max_pages=max_pages)
        logger.info("Fetched %s regular open markets (mve_filter=exclude)", len(markets))
        return markets

    
    def get_open_multivariate_markets(self, max_pages=1):
        """Fetch Exotics/combo markets through Kalshi's dedicated MVE endpoint."""
        found = {}
        cursor = None
        page_limit = max(1, min(int(max_pages), 2))

        for _ in range(page_limit):
            params = {
                "limit": 100,
                "with_nested_markets": "true",
            }
            if cursor:
                params["cursor"] = cursor

            payload = self._get(
                "events/multivariate",
                params=params,
            ).json()

            for event in payload.get("events", []):
                for market in event.get("markets", []):
                    ticker = market.get("ticker")
                    if not ticker:
                        continue

                    # Important: Kalshi's nested MVE response uses the lifecycle
                    # status "active" for a tradable market. The /markets query
                    # filter value "open" is not the response status vocabulary.
                    market_status = str(market.get("status") or "").strip().lower()
                    if market_status not in {"active", "open"}:
                        continue

                    item = dict(market)
                    item.setdefault("event_ticker", event.get("event_ticker"))
                    item.setdefault("series_ticker", event.get("series_ticker"))
                    item.setdefault("event_title", event.get("title", ""))
                    item.setdefault("category", "Exotics")
                    found[ticker] = item

            cursor = payload.get("cursor")
            if not cursor:
                break

        logger.info(
            "Fetched %s tradable Exotics markets from /events/multivariate",
            len(found),
        )
        return list(found.values())

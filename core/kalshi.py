import logging
import requests
from .config import BASE_URL

logger = logging.getLogger(__name__)

class KalshiClient:
    """Public market-data client only. No order placement or account actions."""
    def __init__(self):
        self.session = requests.Session()
        self.session.headers["User-Agent"] = "KalshiIntelligence/2.0"
        self.base_url = BASE_URL.rstrip("/")

    def _get(self, path, params=None, timeout=(8, 30)):
        url = f"{self.base_url}/{path.lstrip('/')}"
        response = self.session.get(url, params=params, timeout=timeout)
        if response.status_code == 429:
            retry_after = response.headers.get("Retry-After")
            raise requests.HTTPError(f"Kalshi rate limit (HTTP 429); Retry-After={retry_after or 'not supplied'}", response=response)
        response.raise_for_status()
        return response

    def get_series_categories(self):
        payload = self._get("series", timeout=(8, 40)).json()
        mapping = {}
        for item in payload.get("series", []):
            ticker = item.get("ticker")
            if ticker:
                cats = item.get("categories") or []
                mapping[ticker] = item.get("category") or (cats[0] if cats else "Uncategorized")
        return mapping

    def get_open_markets(self, max_pages=1):
        found, cursor = {}, None
        for _ in range(max(1, min(int(max_pages), 2))):
            params = {"status": "open", "limit": 100}
            if cursor:
                params["cursor"] = cursor
            payload = self._get("markets", params=params).json()
            for market in payload.get("markets", []):
                if market.get("ticker"):
                    found[market["ticker"]] = market
            cursor = payload.get("cursor")
            if not cursor:
                break
        categories = self.get_series_categories()
        for market in found.values():
            series = market.get("series_ticker") or (market.get("event_ticker", "").split("-")[0])
            market["category"] = categories.get(series, market.get("category") or "Uncategorized")
        return list(found.values())

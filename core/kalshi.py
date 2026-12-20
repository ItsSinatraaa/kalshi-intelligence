import logging
import time
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import requests
from .config import BASE_URL

logger = logging.getLogger(__name__)
ALTERNATE_PROD_URL = "https://api.elections.kalshi.com/trade-api/v2"

class KalshiClient:
    """Public market-data client; intentionally contains no live order methods."""
    def __init__(self):
        self.session = requests.Session()
        self.session.headers["User-Agent"] = "KalshiIntelligence/1.2"
        self.base_url = BASE_URL.rstrip("/")
        self.alternate_url = (ALTERNATE_PROD_URL if self.base_url != ALTERNATE_PROD_URL else
                              "https://external-api.kalshi.com/trade-api/v2") if self.base_url.startswith("https://") and "demo" not in self.base_url else None
        self.using_alternate = False

    def _get(self, path, params=None, timeout=(5, 25)):
        urls = [f"{self.base_url}/{path.lstrip('/')}" ]
        if self.alternate_url:
            urls.append(f"{self.alternate_url}/{path.lstrip('/')}" )
        last_error = None
        for index, url in enumerate(urls):
            try:
                response = self.session.get(url, params=params, timeout=timeout)
                if response.status_code == 429 and index + 1 < len(urls):
                    logger.warning("Kalshi primary host rate-limited; trying alternate host %s", self.alternate_url)
                    last_error = requests.HTTPError(f"429 rate limited by {url}", response=response)
                    continue
                response.raise_for_status()
                if index == 1:
                    self.using_alternate = True
                return response
            except requests.RequestException as exc:
                last_error = exc
                if index + 1 < len(urls) and (getattr(getattr(exc, "response", None), "status_code", None) == 429):
                    continue
                logger.exception("Kalshi request failed: %s", url)
                raise
        raise last_error or RuntimeError("Kalshi request failed")

    def get_series_categories(self):
        response = self._get("series", timeout=(5, 40))
        mapping = {}
        for item in response.json().get("series", []):
            ticker = item.get("ticker")
            if not ticker:
                continue
            cats = item.get("categories") or []
            if item.get("category"):
                mapping[ticker] = item["category"]
            elif cats:
                mapping[ticker] = cats[0]
        logger.info("Loaded %s Kalshi series category mappings", len(mapping))
        return mapping

    def get_open_markets(self, max_pages=5):
        found, cursor = {}, None
        for page in range(max_pages):
            params = {"status": "open", "limit": 100}
            if cursor:
                params["cursor"] = cursor
            payload = self._get("markets", params=params, timeout=(5, 25)).json()
            markets = payload.get("markets", [])
            for market in markets:
                if market.get("ticker"):
                    found[market["ticker"]] = market
            cursor = payload.get("cursor")
            logger.info("Kalshi page %s/%s loaded; page_markets=%s; unique_markets=%s; has_next=%s; alternate_host=%s", page+1, max_pages, len(markets), len(found), bool(cursor), self.using_alternate)
            if not cursor:
                break
            time.sleep(1.5)
        categories = self.get_series_categories()
        for market in found.values():
            series = market.get("series_ticker")
            if not series:
                event = market.get("event_ticker", "")
                series = event.split("-")[0] if event else ""
            market["category"] = categories.get(series, market.get("category") or "Uncategorized")
        return list(found.values())

    def get_orderbook(self, ticker, depth=10):
        return self._get(f"markets/{ticker}/orderbook", params={"depth": depth}, timeout=(5, 20)).json().get("orderbook_fp", {})

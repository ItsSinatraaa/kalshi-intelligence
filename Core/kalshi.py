import logging
import time
from email.utils import parsedate_to_datetime
from datetime import datetime, timezone
import requests
from .config import BASE_URL

logger = logging.getLogger(__name__)

class KalshiClient:
    """Public market-data client; intentionally contains no live order methods."""
    def __init__(self):
        self.session = requests.Session()
        self.session.headers["User-Agent"] = "KalshiIntelligence/1.1"

    @staticmethod
    def _retry_delay(response, attempt):
        value = response.headers.get("Retry-After")
        if value:
            try:
                return min(120.0, max(1.0, float(value)))
            except ValueError:
                try:
                    dt = parsedate_to_datetime(value)
                    if dt.tzinfo is None: dt = dt.replace(tzinfo=timezone.utc)
                    return min(120.0, max(1.0, (dt-datetime.now(timezone.utc)).total_seconds()))
                except Exception:
                    pass
        return min(60.0, 2.0 ** attempt * 2.0)

    def _get(self, url, params=None, timeout=(5, 25), attempts=3):
        for attempt in range(attempts):
            try:
                response = self.session.get(url, params=params, timeout=timeout)
            except requests.RequestException:
                logger.exception("Kalshi network request failed: %s", url)
                raise
            if response.status_code == 429:
                if attempt == attempts-1:
                    logger.error("Kalshi rate limit persisted after %s attempts; endpoint=%s; retry_after=%s", attempts, url, response.headers.get("Retry-After", "not supplied"))
                    response.raise_for_status()
                delay = self._retry_delay(response, attempt)
                logger.warning("Kalshi HTTP 429; waiting %.1fs before retry %s/%s; endpoint=%s", delay, attempt+2, attempts, url)
                time.sleep(delay)
                continue
            if response.status_code >= 500 and attempt < attempts-1:
                delay = min(30.0, 2.0 ** attempt)
                logger.warning("Kalshi HTTP %s; retrying in %.1fs; endpoint=%s", response.status_code, delay, url)
                time.sleep(delay)
                continue
            try:
                response.raise_for_status()
            except requests.HTTPError:
                logger.exception("Kalshi API returned HTTP %s for %s", response.status_code, response.url)
                raise
            return response
        raise RuntimeError("Kalshi request ended without a response")

    def get_open_markets(self, max_pages=2):
        """Fetch a bounded number of pages to avoid exhausting the API limit."""
        found, cursor = {}, None
        for page in range(max_pages):
            params = {"status": "open", "limit": 200}
            if cursor: params["cursor"] = cursor
            response = self._get(f"{BASE_URL}/markets", params=params, timeout=(5, 25))
            payload = response.json()
            markets = payload.get("markets", [])
            for market in markets:
                if market.get("ticker"): found[market["ticker"]] = market
            cursor = payload.get("cursor")
            logger.info("Kalshi page %s/%s loaded; page_markets=%s; unique_markets=%s; has_next=%s", page+1, max_pages, len(markets), len(found), bool(cursor))
            if not cursor: break
            time.sleep(0.5)
        return list(found.values())

    def get_orderbook(self, ticker, depth=10):
        response = self._get(f"{BASE_URL}/markets/{ticker}/orderbook", params={"depth": depth}, timeout=(5, 20))
        return response.json().get("orderbook_fp", {})

import requests
from .config import BASE_URL

class KalshiClient:
    """Public market-data client; intentionally contains no live order methods."""
    def __init__(self):
        self.session = requests.Session()
        self.session.headers["User-Agent"] = "KalshiIntelligence/1.0"

    def get_open_markets(self, max_pages=30):
        found, cursor = {}, None
        for _ in range(max_pages):
            params = {"status": "open", "limit": 1000, "mve_filter": "exclude"}
            if cursor: params["cursor"] = cursor
            r = self.session.get(f"{BASE_URL}/markets", params=params, timeout=(5, 25))
            r.raise_for_status()
            payload = r.json()
            for m in payload.get("markets", []):
                if m.get("ticker"): found[m["ticker"]] = m
            cursor = payload.get("cursor")
            if not cursor: break
        return list(found.values())

    def get_orderbook(self, ticker, depth=10):
        r = self.session.get(f"{BASE_URL}/markets/{ticker}/orderbook",
                             params={"depth": depth}, timeout=(5, 20))
        r.raise_for_status()
        return r.json().get("orderbook_fp", {})

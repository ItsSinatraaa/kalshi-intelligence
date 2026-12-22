import unittest
from unittest.mock import Mock
from datetime import datetime, timezone, timedelta

from core.kalshi import KalshiClient
from core import collector


class ExoticsStatusTests(unittest.TestCase):
    def _fetch(self, nested_markets):
        response = Mock()
        response.json.return_value = {
            "events": [{
                "event_ticker": "KXMVECROSSCATEGORY-TEST",
                "series_ticker": "KXMVECROSSCATEGORY",
                "title": "Example combo event",
                "markets": nested_markets,
            }],
            "cursor": "",
        }
        client = KalshiClient()
        client._get = Mock(return_value=response)
        try:
            return client.get_open_multivariate_markets(max_pages=1), client._get
        finally:
            client.close()

    def test_active_nested_markets_are_included_and_nontrading_states_excluded(self):
        markets, _ = self._fetch([
            {"ticker": "MVE-ACTIVE", "status": "active", "title": "Tradable"},
            {"ticker": "MVE-INITIALIZED", "status": "initialized"},
            {"ticker": "MVE-INACTIVE", "status": "inactive"},
            {"ticker": "MVE-CLOSED", "status": "closed"},
        ])
        self.assertEqual([m["ticker"] for m in markets], ["MVE-ACTIVE"])
        self.assertEqual(markets[0]["category"], "Exotics")
        self.assertEqual(markets[0]["event_ticker"], "KXMVECROSSCATEGORY-TEST")

    def test_legacy_open_status_is_also_accepted(self):
        markets, _ = self._fetch([{"ticker": "MVE-OPEN", "status": "open"}])
        self.assertEqual([m["ticker"] for m in markets], ["MVE-OPEN"])

    def test_empty_cache_retries_after_five_minutes(self):
        now = datetime.now(timezone.utc)
        saved = (now - timedelta(minutes=50)).isoformat()
        recent_attempt = (now - timedelta(minutes=2)).isoformat()
        old_attempt = (now - timedelta(minutes=6)).isoformat()
        self.assertFalse(collector._mve_refresh_due(saved, recent_attempt, []))
        self.assertTrue(collector._mve_refresh_due(saved, old_attempt, []))

    def test_populated_cache_keeps_hourly_refresh(self):
        now = datetime.now(timezone.utc)
        fresh = (now - timedelta(minutes=20)).isoformat()
        stale = (now - timedelta(minutes=70)).isoformat()
        old_attempt = (now - timedelta(minutes=70)).isoformat()
        markets = [{"ticker": "MVE-1"}]
        self.assertFalse(collector._mve_refresh_due(fresh, old_attempt, markets))
        self.assertTrue(collector._mve_refresh_due(stale, old_attempt, markets))


if __name__ == "__main__":
    unittest.main()

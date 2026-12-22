import os
import sqlite3
import tempfile
import unittest
from unittest.mock import Mock, patch

import requests

from core import collector, storage
from core.kalshi import KalshiClient


class CollectorBackoffTests(unittest.TestCase):
    def test_backoff_progression_is_bounded(self):
        with patch.object(collector.random, "randint", return_value=0):
            self.assertEqual(collector._retry_seconds(Exception("429"), 1), 30)
            self.assertEqual(collector._retry_seconds(Exception("429"), 2), 60)
            self.assertEqual(collector._retry_seconds(Exception("429"), 3), 120)
            self.assertEqual(collector._retry_seconds(Exception("429"), 4), 300)
            self.assertEqual(collector._retry_seconds(Exception("429"), 99), 900)

    def test_retry_after_header_is_honored_and_capped(self):
        response = Mock()
        response.headers = {"Retry-After": "45"}
        exc = requests.HTTPError("429", response=response)
        self.assertEqual(collector._retry_seconds(exc, 1), 45)
        response.headers = {"Retry-After": "99999"}
        self.assertEqual(collector._retry_seconds(exc, 1), 3600)

    def test_retry_after_missing_uses_short_backoff(self):
        response = Mock()
        response.headers = {}
        exc = requests.HTTPError("429", response=response)
        with patch.object(collector.random, "randint", return_value=0):
            self.assertEqual(collector._retry_seconds(exc, 1), 30)


class MarketClientTests(unittest.TestCase):
    def test_market_fetch_does_not_make_implicit_series_request(self):
        client = KalshiClient()
        fake_response = Mock()
        fake_response.json.return_value = {
            "markets": [{"ticker": "TEST-MARKET", "event_ticker": "TEST-EVENT"}],
            "cursor": "",
        }
        client._get = Mock(return_value=fake_response)
        try:
            markets = client.get_open_markets(max_pages=1)
            self.assertEqual(len(markets), 1)
            self.assertEqual(client._get.call_count, 1)
            self.assertEqual(client._get.call_args.args[0], "markets")
        finally:
            client.close()


class StorageMigrationTests(unittest.TestCase):
    def test_legacy_collector_state_gets_failure_count_column(self):
        with tempfile.TemporaryDirectory() as td:
            db_path = os.path.join(td, "legacy.sqlite3")
            with sqlite3.connect(db_path) as conn:
                conn.execute("""CREATE TABLE collector_state(
                    id INTEGER PRIMARY KEY CHECK(id=1), state TEXT, checked TEXT,
                    message TEXT, cooldown_until REAL)""")
            with patch.object(storage, "DATABASE_PATH", db_path):
                self.assertIsNone(storage.get_collector_status())
                with sqlite3.connect(db_path) as conn:
                    columns = {r[1] for r in conn.execute("PRAGMA table_info(collector_state)")}
                self.assertIn("failure_count", columns)
                storage.save_collector_status({
                    "state": "rate_limited", "message": "retry soon", "failure_count": 2,
                    "cooldown_until": 123.0,
                })
                status = storage.get_collector_status()
                self.assertEqual(status["failure_count"], 2)
                self.assertEqual(status["state"], "rate_limited")


class CollectorFlowTests(unittest.TestCase):
    def test_market_success_is_saved_even_if_category_refresh_fails(self):
        fake_client = Mock()
        fake_client.get_open_markets.return_value = [
            {"ticker": "TEST-MARKET", "event_ticker": "TEST-SERIES-26DEC"}
        ]
        fake_client.get_series_categories.side_effect = requests.ConnectionError("category endpoint unavailable")
        status_updates = []
        with patch.object(collector, "KalshiClient", return_value=fake_client), \
             patch.object(collector, "get_collector_status", return_value={"failure_count": 0}), \
             patch.object(collector, "get_series_categories_snapshot", return_value=(None, {})), \
             patch.object(collector, "save_series_categories") as save_categories, \
             patch.object(collector, "save_market_snapshot") as save_snapshot, \
             patch.object(collector, "log_scan") as log_scan, \
             patch.object(collector, "save_collector_status", side_effect=status_updates.append):
            delay = collector._collect_once()
        self.assertEqual(delay, collector.COLLECT_INTERVAL)
        save_categories.assert_not_called()
        save_snapshot.assert_called_once()
        saved_markets = save_snapshot.call_args.args[0]
        self.assertEqual(saved_markets[0]["category"], "Uncategorized")
        self.assertEqual(status_updates[-1]["state"], "partial")
        self.assertIn("Series-category refresh unavailable", status_updates[-1]["message"])
        log_scan.assert_called_once()
        fake_client.close.assert_called_once()


    def test_failed_exotics_fetch_uses_five_minute_retry_window(self):
        self.assertEqual(collector.MVE_FAILED_RETRY_SECONDS, 300)
        # A failed first attempt is blocked only briefly, not for the full hourly cadence.
        self.assertLess(collector.MVE_FAILED_RETRY_SECONDS, collector.MVE_REFRESH_SECONDS)

    def test_429_sets_first_retry_in_short_backoff(self):
        fake_response = Mock()
        fake_response.status_code = 429
        fake_response.headers = {}
        error = requests.HTTPError("429 Client Error", response=fake_response)
        fake_client = Mock()
        fake_client.get_open_markets.side_effect = error
        status_updates = []
        with patch.object(collector, "KalshiClient", return_value=fake_client), \
             patch.object(collector, "get_collector_status", return_value={"failure_count": 0}), \
             patch.object(collector, "save_collector_status", side_effect=status_updates.append), \
             patch.object(collector.random, "randint", return_value=0):
            delay = collector._collect_once()
        self.assertEqual(delay, 30)
        self.assertEqual(status_updates[-1]["state"], "rate_limited")
        self.assertEqual(status_updates[-1]["failure_count"], 1)
        self.assertGreater(status_updates[-1]["cooldown_until"], 0)
        fake_client.close.assert_called_once()


    def test_regular_429_does_not_block_exotics_refresh(self):
        fake_response = Mock()
        fake_response.status_code = 429
        fake_response.headers = {}
        error = requests.HTTPError("429 Client Error", response=fake_response)
        fake_client = Mock()
        fake_client.get_open_markets.side_effect = error
        fake_client.get_open_multivariate_markets.return_value = [
            {"ticker": "MVE-TEST", "status": "open"}
        ]
        status_updates = []
        with patch.object(collector, "KalshiClient", return_value=fake_client), \
             patch.object(collector, "get_collector_status", return_value={"failure_count": 0}), \
             patch.object(collector, "get_multivariate_market_snapshot", return_value=(None, None, [])), \
             patch.object(collector, "mark_multivariate_attempt"), \
             patch.object(collector, "save_multivariate_market_snapshot") as save_mve, \
             patch.object(collector, "save_collector_status", side_effect=status_updates.append), \
             patch.object(collector.random, "randint", return_value=0):
            delay = collector._collect_once()
        self.assertEqual(delay, 30)
        fake_client.get_open_multivariate_markets.assert_called_once_with(max_pages=1)
        save_mve.assert_called_once()
        self.assertEqual(save_mve.call_args.args[0][0]["ticker"], "MVE-TEST")
        self.assertEqual(status_updates[-1]["state"], "rate_limited")
        fake_client.close.assert_called_once()


if __name__ == "__main__":
    unittest.main()

import os
import tempfile
import unittest
from datetime import date, timedelta
from unittest.mock import patch

from core import storage
from core.stock_forward_outcomes import (
    get_stock_forward_performance,
    resolve_stock_forward_outcomes,
    sync_stock_forward_outcomes,
)


class StockForwardOutcomeTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.original_path = storage.DATABASE_PATH
        storage.DATABASE_PATH = os.path.join(self.temp_dir.name, "outcomes.db")

    def tearDown(self):
        storage.DATABASE_PATH = self.original_path
        self.temp_dir.cleanup()

    def _save_buy_signal(self):
        storage.save_equity_research_scan({
            "scanned_at": "2026-01-05T15:00:00+00:00",
            "stock_candidates": [{"ticker": "AAPL", "price": 100.0}],
            "assessment": {"best_stock_buys": [{
                "ticker": "AAPL", "action": "BUY", "confidence": "MEDIUM",
                "thesis": "Test", "source_urls": [],
            }]},
        })

    def test_sync_queues_three_unique_horizons_for_buy_signal(self):
        self._save_buy_signal()
        self.assertEqual(sync_stock_forward_outcomes(), 3)
        self.assertEqual(sync_stock_forward_outcomes(), 0)
        performance = get_stock_forward_performance()
        self.assertEqual([row["horizon_sessions"] for row in performance["horizons"]], [5, 20, 60])

    def test_resolver_uses_forward_trading_sessions_and_entry_price(self):
        self._save_buy_signal()
        start = date(2026, 1, 6)
        bars = []
        day = start
        while len(bars) < 60:
            if day.weekday() < 5:
                bars.append((day, 100.0 + len(bars)))
            day += timedelta(days=1)
        with patch("core.stock_forward_outcomes._fetch_daily_bars", return_value=bars):
            result = resolve_stock_forward_outcomes()
        self.assertEqual(result["symbols_checked"], 1)
        self.assertEqual(result["resolved"], 3)
        performance = get_stock_forward_performance()
        returns = {row["horizon_sessions"]: row["mean_return_pct"] for row in performance["horizons"]}
        self.assertAlmostEqual(returns[5], 4.0)
        self.assertAlmostEqual(returns[20], 19.0)
        self.assertAlmostEqual(returns[60], 59.0)

    def test_non_buy_signals_are_not_scored_as_long_recommendations(self):
        storage.save_equity_research_scan({
            "scanned_at": "2026-01-05T15:00:00+00:00",
            "stock_candidates": [{"ticker": "AAPL", "price": 100.0}],
            "assessment": {"best_stock_buys": [{
                "ticker": "AAPL", "action": "WATCH", "confidence": "LOW",
            }]},
        })
        self.assertEqual(sync_stock_forward_outcomes(), 0)


if __name__ == "__main__":
    unittest.main()

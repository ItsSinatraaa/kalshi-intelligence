import os
import tempfile
import unittest

from core import storage


class EquityResearchLoggingTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.original_path = storage.DATABASE_PATH
        storage.DATABASE_PATH = os.path.join(self.temp_dir.name, "test.db")

    def tearDown(self):
        storage.DATABASE_PATH = self.original_path
        self.temp_dir.cleanup()

    def test_saves_scan_and_each_recommendation_with_entry_price_and_sources(self):
        record = {
            "scanned_at": "2026-12-26T20:00:00+00:00",
            "stocks_screened": 150,
            "stock_candidates": [{"ticker": "AAPL", "price": 200.0}],
            "assessment": {
                "best_stock_buys": [{
                    "ticker": "AAPL", "action": "BUY", "confidence": "MEDIUM",
                    "time_horizon": "medium", "thesis": "Evidence-backed thesis",
                    "source_urls": ["https://example.com/aapl"],
                }],
                "kalshi_perps": [{
                    "ticker": "KX-AAPL-PERP", "direction": "LONG",
                    "confidence": "LOW", "market_ask": 101.2,
                    "thesis": "Perps thesis", "source_urls": [],
                }],
                "kalshi_event_contracts": [{
                    "ticker": "KX-SPX-ABOVE", "side": "YES",
                    "confidence": "HIGH", "displayed_side_ask": 0.45,
                    "thesis": "Event thesis", "source_urls": [],
                }],
            },
        }
        saved = storage.save_equity_research_scan(record)
        self.assertEqual(saved["signals_saved"], 3)

        performance = storage.get_equity_research_performance()
        self.assertEqual(len(performance["scans"]), 1)
        self.assertEqual(performance["total_signals"], 3)
        self.assertEqual(performance["stocks"], 1)
        self.assertEqual(performance["perps"], 1)
        self.assertEqual(performance["events"], 1)

        by_ticker = {row["ticker"]: row for row in performance["signals"]}
        self.assertEqual(by_ticker["AAPL"]["entry_price"], 200.0)
        self.assertEqual(by_ticker["AAPL"]["action"], "BUY")
        self.assertEqual(by_ticker["KX-AAPL-PERP"]["entry_price"], 101.2)
        self.assertEqual(by_ticker["KX-SPX-ABOVE"]["entry_price"], 0.45)

    def test_scan_without_recommendations_is_still_recorded(self):
        saved = storage.save_equity_research_scan({
            "scanned_at": "2026-12-26T20:00:00+00:00",
            "stocks_screened": 10,
            "assessment": {},
        })
        self.assertEqual(saved["signals_saved"], 0)
        performance = storage.get_equity_research_performance()
        self.assertEqual(len(performance["scans"]), 1)
        self.assertEqual(performance["total_signals"], 0)


if __name__ == "__main__":
    unittest.main()

import os
import tempfile
import unittest
from unittest.mock import patch

from core import storage
from core.equity_outcomes import (
    sync_equity_event_predictions,
    resolve_equity_event_predictions,
    get_equity_event_performance,
)


class EquityEventOutcomeTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.original_path = storage.DATABASE_PATH
        storage.DATABASE_PATH = os.path.join(self.temp_dir.name, "test.db")

    def tearDown(self):
        storage.DATABASE_PATH = self.original_path
        self.temp_dir.cleanup()

    def _save_event_signal(self, ticker="KX-TEST", probability=0.8, side="YES"):
        storage.save_equity_research_scan({
            "scanned_at": "2026-12-27T20:00:00+00:00",
            "assessment": {
                "kalshi_event_contracts": [{
                    "ticker": ticker,
                    "side": side,
                    "confidence": "MEDIUM",
                    "estimated_yes_probability": probability,
                    "displayed_side_ask": 0.4,
                    "thesis": "Test forecast",
                    "source_urls": [],
                }]
            },
        })

    def test_sync_records_only_eligible_binary_recommendations(self):
        self._save_event_signal()
        self._save_event_signal(ticker="KX-NOTRADE", side="NO_TRADE")
        self.assertEqual(sync_equity_event_predictions(), 1)
        self.assertEqual(sync_equity_event_predictions(), 0)
        performance = get_equity_event_performance()
        self.assertEqual(performance["total"], 1)
        self.assertEqual(performance["outstanding"], 1)

    def test_official_settlement_is_scored_with_brier(self):
        self._save_event_signal(probability=0.8)
        sync_equity_event_predictions()

        class FakeClient:
            def get_market(self, ticker):
                return {"status": "settled", "result": "YES"}

            def close(self):
                pass

        with patch("core.equity_outcomes.KalshiClient", return_value=FakeClient()):
            result = resolve_equity_event_predictions()
        self.assertEqual(result["resolved"], 1)
        performance = get_equity_event_performance()
        self.assertEqual(performance["resolved"], 1)
        self.assertAlmostEqual(performance["mean_brier"], 0.04)
        self.assertEqual(performance["directional_accuracy"], 1.0)


if __name__ == "__main__":
    unittest.main()

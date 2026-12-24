import os
import tempfile
import unittest
from unittest.mock import patch

from core import storage


class PredictionLedgerTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.temp_dir.name, "predictions.db")
        self.path_patch = patch.object(storage, "DATABASE_PATH", self.db_path)
        self.path_patch.start()
        storage.init()

    def tearDown(self):
        self.path_patch.stop()
        self.temp_dir.cleanup()

    def _research(self, ticker, decision="REVIEW", probability=0.72, confidence="HIGH"):
        return {
            "ticker": ticker,
            "title": f"Question for {ticker}",
            "researched_at": "2026-12-24T12:00:00+00:00",
            "assessment": {
                "decision": decision,
                "fair_yes": probability,
                "confidence": confidence,
            },
        }

    def test_valid_review_forecast_is_recorded_once(self):
        research_id = storage.save_ai_research(self._research("TICKER-A"))
        performance = storage.get_prediction_performance()
        self.assertEqual(performance["total"], 1)
        self.assertEqual(performance["outstanding"], 1)
        self.assertEqual(performance["forecasts"][0]["research_id"], research_id)
        self.assertAlmostEqual(performance["forecasts"][0]["predicted_yes"], 0.72)

    def test_pass_or_invalid_probability_is_not_recorded(self):
        storage.save_ai_research(self._research("TICKER-B", decision="PASS"))
        storage.save_ai_research(self._research("TICKER-C", probability=1.2))
        storage.save_ai_research(self._research("TICKER-D", probability=None))
        self.assertEqual(storage.get_prediction_performance()["total"], 0)

    def test_only_yes_or_no_can_be_resolved_and_brier_is_correct(self):
        storage.save_ai_research(self._research("TICKER-E", probability=0.8))
        prediction = storage.get_prediction_performance()["forecasts"][0]
        with self.assertRaises(ValueError):
            storage.resolve_prediction(prediction["id"], "VOID")
        self.assertTrue(storage.resolve_prediction(prediction["id"], "YES"))
        self.assertFalse(storage.resolve_prediction(prediction["id"], "NO"))
        performance = storage.get_prediction_performance()
        self.assertEqual(performance["resolved"], 1)
        self.assertAlmostEqual(performance["mean_brier"], 0.04)
        self.assertEqual(performance["directional_accuracy"], 1.0)

    def test_no_result_is_not_scored(self):
        storage.save_ai_research(self._research("TICKER-F", probability=0.25))
        performance = storage.get_prediction_performance()
        self.assertEqual(performance["resolved"], 0)
        self.assertIsNone(performance["mean_brier"])


if __name__ == "__main__":
    unittest.main()

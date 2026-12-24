import os
import tempfile
import unittest
from unittest.mock import patch

from core import storage
from core.ai_research import _estimate_usage_cost


class AIUsageTrackingTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.temp_dir.name, "usage.db")
        self.path_patch = patch.object(storage, "DATABASE_PATH", self.db_path)
        self.path_patch.start()

    def tearDown(self):
        self.path_patch.stop()
        self.temp_dir.cleanup()

    def test_records_tokens_and_estimated_cost(self):
        usage = {
            "prompt_tokens": 1000,
            "completion_tokens": 500,
            "total_tokens": 1500,
            "prompt_tokens_details": {"cached_tokens": 200},
        }
        cost, source = _estimate_usage_cost("gpt-4.1-mini", usage)
        self.assertAlmostEqual(cost, (800 * 0.40 + 200 * 0.10 + 500 * 1.60) / 1_000_000)
        self.assertIn("gpt-4.1-mini", source)

        storage.record_ai_usage({
            "model": "gpt-4.1-mini",
            "input_tokens": 1000,
            "cached_input_tokens": 200,
            "output_tokens": 500,
            "total_tokens": 1500,
            "estimated_cost_usd": cost,
            "pricing_source": source,
        })
        summary = storage.get_ai_usage_summary()
        self.assertEqual(summary["day"]["requests"], 1)
        self.assertEqual(summary["day"]["input_tokens"], 1000)
        self.assertEqual(summary["day"]["output_tokens"], 500)
        self.assertAlmostEqual(summary["day"]["estimated_cost_usd"], cost)
        self.assertEqual(summary["month"]["requests"], 1)

    def test_unknown_model_is_not_assigned_incorrect_price(self):
        cost, source = _estimate_usage_cost("some-other-model", {
            "prompt_tokens": 100, "completion_tokens": 50
        })
        self.assertIsNone(cost)
        self.assertIn("No configured price", source)

    def test_other_model_can_use_explicit_environment_pricing(self):
        with patch.dict(os.environ, {
            "AI_INPUT_PRICE_PER_MILLION": "2",
            "AI_OUTPUT_PRICE_PER_MILLION": "8",
        }):
            cost, source = _estimate_usage_cost("custom-model", {
                "prompt_tokens": 1000, "completion_tokens": 500
            })
        self.assertAlmostEqual(cost, (1000 * 2 + 500 * 8) / 1_000_000)
        self.assertEqual(source, "Render-configured AI token pricing")


if __name__ == "__main__":
    unittest.main()

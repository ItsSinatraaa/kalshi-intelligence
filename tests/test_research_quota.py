import os
import tempfile
import unittest
from unittest.mock import patch

from core import storage


class DailyResearchQuotaTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.temp_dir.name, "quota.db")
        self.path_patch = patch.object(storage, "DATABASE_PATH", self.db_path)
        self.path_patch.start()

    def tearDown(self):
        self.path_patch.stop()
        self.temp_dir.cleanup()

    def test_allows_attempts_up_to_daily_limit(self):
        self.assertTrue(storage.reserve_daily_research_slot(2)["allowed"])
        self.assertTrue(storage.reserve_daily_research_slot(2)["allowed"])
        blocked = storage.reserve_daily_research_slot(2)
        self.assertFalse(blocked["allowed"])
        self.assertEqual(blocked["attempts"], 2)

    def test_attempt_is_reserved_persistently(self):
        storage.reserve_daily_research_slot(1)
        blocked = storage.reserve_daily_research_slot(1)
        self.assertFalse(blocked["allowed"])
        self.assertEqual(blocked["limit"], 1)

    def test_attempt_source_and_completion_status_are_tracked(self):
        automatic = storage.reserve_daily_research_slot(4, source="automatic", ticker="AUTO1", title="Automatic market")
        self.assertTrue(automatic["allowed"])
        self.assertEqual(automatic["remaining"], 3)

        # The first automatic attempt consumes its single daily allowance.
        blocked_automatic = storage.reserve_daily_research_slot(4, source="automatic", ticker="AUTO2", title="Second automatic market")
        self.assertFalse(blocked_automatic["allowed"])
        self.assertEqual(blocked_automatic["reason"], "automatic_daily_limit")

        # Manual research retains the remaining three slots.
        manual = storage.reserve_daily_research_slot(4, source="manual", ticker="MANUAL1", title="Manual market")
        self.assertTrue(manual["allowed"])
        self.assertEqual(manual["remaining"], 2)

        storage.mark_daily_research_attempt(manual["attempt_id"], "COMPLETED")
        storage.mark_daily_research_attempt(automatic["attempt_id"], "FAILED", "Search provider timed out")

        usage = storage.get_daily_research_usage(4)
        self.assertEqual(usage["attempts"], 2)
        self.assertEqual(usage["manual"], 1)
        self.assertEqual(usage["automatic"], 1)
        self.assertEqual(usage["automatic_limit"], 1)
        self.assertEqual(usage["automatic_remaining"], 0)
        self.assertEqual(usage["manual_remaining"], 2)
        records = {row["ticker"]: row for row in usage["recent"]}
        self.assertEqual(records["MANUAL1"]["status"], "COMPLETED")
        self.assertEqual(records["AUTO1"]["status"], "FAILED")
        self.assertEqual(records["AUTO1"]["error"], "Search provider timed out")
        self.assertIsNotNone(records["MANUAL1"]["finished_at"])

    def test_manual_research_takes_priority_when_started_first(self):
        # Even with a larger configured automatic allowance, the first manual
        # attempt pauses automation for the rest of the UTC day.
        with patch.dict(os.environ, {"MAX_AUTO_RESEARCH_PER_DAY": "2"}):
            first = storage.reserve_daily_research_slot(4, source="manual", ticker="MANUAL1")
            automatic = storage.reserve_daily_research_slot(4, source="automatic", ticker="AUTO1")
        self.assertTrue(first["allowed"])
        self.assertFalse(automatic["allowed"])
        self.assertEqual(automatic["reason"], "automatic_daily_limit")

        manual_attempts = [first]
        for index in range(3):
            attempt = storage.reserve_daily_research_slot(4, source="manual", ticker=f"MANUAL{index+2}")
            self.assertTrue(attempt["allowed"])
            manual_attempts.append(attempt)

        blocked = storage.reserve_daily_research_slot(4, source="manual", ticker="MANUAL5")
        self.assertFalse(blocked["allowed"])
        self.assertEqual(blocked["reason"], "daily_limit")
        usage = storage.get_daily_research_usage(4)
        self.assertEqual(usage["attempts"], 4)
        self.assertEqual(usage["manual"], 4)
        self.assertEqual(usage["automatic"], 0)

    def test_invalid_attempt_status_is_rejected(self):
        attempt = storage.reserve_daily_research_slot(1)
        with self.assertRaises(ValueError):
            storage.mark_daily_research_attempt(attempt["attempt_id"], "PENDING")


if __name__ == "__main__":
    unittest.main()

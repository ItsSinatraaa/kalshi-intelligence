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
        manual = storage.reserve_daily_research_slot(4, source="manual", ticker="MANUAL1", title="Manual market")
        automatic = storage.reserve_daily_research_slot(4, source="automatic", ticker="AUTO1", title="Automatic market")
        self.assertTrue(manual["allowed"])
        self.assertTrue(automatic["allowed"])
        self.assertEqual(manual["remaining"], 3)
        self.assertEqual(automatic["remaining"], 2)

        storage.mark_daily_research_attempt(manual["attempt_id"], "COMPLETED")
        storage.mark_daily_research_attempt(automatic["attempt_id"], "FAILED", "Search provider timed out")

        usage = storage.get_daily_research_usage(4)
        self.assertEqual(usage["attempts"], 2)
        self.assertEqual(usage["manual"], 1)
        self.assertEqual(usage["automatic"], 1)
        records = {row["ticker"]: row for row in usage["recent"]}
        self.assertEqual(records["MANUAL1"]["status"], "COMPLETED")
        self.assertEqual(records["AUTO1"]["status"], "FAILED")
        self.assertEqual(records["AUTO1"]["error"], "Search provider timed out")
        self.assertIsNotNone(records["MANUAL1"]["finished_at"])

    def test_invalid_attempt_status_is_rejected(self):
        attempt = storage.reserve_daily_research_slot(1)
        with self.assertRaises(ValueError):
            storage.mark_daily_research_attempt(attempt["attempt_id"], "PENDING")


if __name__ == "__main__":
    unittest.main()

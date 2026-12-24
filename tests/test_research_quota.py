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


if __name__ == "__main__":
    unittest.main()

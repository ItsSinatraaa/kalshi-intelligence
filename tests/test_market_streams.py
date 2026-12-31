import json
import os
import tempfile
import unittest

from core import storage
from core.market_streams import _decode_messages


class MarketStreamTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.original_path = storage.DATABASE_PATH
        storage.DATABASE_PATH = os.path.join(self.temp_dir.name, "streams.db")

    def tearDown(self):
        storage.DATABASE_PATH = self.original_path
        self.temp_dir.cleanup()

    def test_decode_single_message_and_batch(self):
        single = {"T": "q", "S": "KX-TEST", "t": "2026-12-30T12:00:00Z"}
        self.assertEqual(_decode_messages(json.dumps(single)), [single])
        batch = [single, {"T": "t", "S": "KX-TEST"}]
        self.assertEqual(_decode_messages(json.dumps(batch)), batch)

    def test_latest_message_is_upserted_by_feed_symbol_and_type(self):
        storage.save_stream_message("kalshi_event_contracts", "KX-TEST", "q",
                                    {"T": "q", "S": "KX-TEST", "t": "2026-12-30T12:00:00Z", "yap": 0.42})
        storage.save_stream_message("kalshi_event_contracts", "KX-TEST", "q",
                                    {"T": "q", "S": "KX-TEST", "t": "2026-12-30T12:01:00Z", "yap": 0.44})
        rows = storage.get_latest_stream_messages("kalshi_event_contracts")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["data"]["yap"], 0.44)

    def test_stream_status_round_trips_without_credentials(self):
        status = {"state": "connected", "message": "Receiving q updates.", "symbols": 25}
        storage.save_stream_status("kalshi_event_contracts", status)
        self.assertEqual(storage.get_stream_status()["kalshi_event_contracts"], status)


if __name__ == "__main__":
    unittest.main()

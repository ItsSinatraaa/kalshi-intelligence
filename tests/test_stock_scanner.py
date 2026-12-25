import unittest
from unittest.mock import patch

from core import stock_scanner


class StockScannerTests(unittest.TestCase):
    def test_universe_merges_index_memberships(self):
        with patch.object(stock_scanner, "_symbols_from_wikipedia", side_effect=[
            ["AAPL", "MSFT"], ["MSFT", "NVDA"]
        ]):
            universe = stock_scanner.get_stock_universe()
        self.assertEqual(universe["MSFT"], ["Nasdaq 100", "S&P 500"])
        self.assertEqual(universe["AAPL"], ["S&P 500"])
        self.assertEqual(universe["NVDA"], ["Nasdaq 100"])

    def test_missing_credentials_fails_closed(self):
        with patch.dict("os.environ", {"ALPACA_API_KEY": "", "ALPACA_API_SECRET": ""}):
            with self.assertRaises(RuntimeError):
                stock_scanner._headers()


if __name__ == "__main__":
    unittest.main()

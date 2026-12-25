import unittest
from unittest.mock import Mock, patch

import pandas as pd

from core import stock_scanner


class StockScannerTests(unittest.TestCase):
    def setUp(self):
        stock_scanner._universe_cache = None
        stock_scanner._universe_cached_at = 0.0

    @staticmethod
    def _response(content=b"", payload=None):
        response = Mock()
        response.content = content
        response.json.return_value = payload
        response.raise_for_status.return_value = None
        return response

    def test_spy_reader_extracts_tickers_from_state_street_workbook(self):
        tickers = [f"S{i:03d}" for i in range(500)]
        rows = [
            ["SPDR S&P 500 ETF Trust"],
            ["Daily holdings"],
            ["Name", "Ticker", "Weight"],
        ] + [[f"Company {i}", ticker, 0.1] for i, ticker in enumerate(tickers)]
        frame = pd.DataFrame(rows)
        with patch.object(stock_scanner.requests, "get", return_value=self._response(b"xlsx")):
            with patch.object(stock_scanner.pd, "read_excel", return_value=frame):
                actual = stock_scanner._download_spy_tickers()
        self.assertEqual(len(actual), 500)
        self.assertIn("S000", actual)
        self.assertIn("S499", actual)

    def test_qqq_reader_uses_common_stock_rows_from_invesco_json(self):
        holdings = [
            {"ticker": f"Q{i:03d}", "securityTypeName": "Common Stock"}
            for i in range(100)
        ]
        holdings.extend([
            {"ticker": "USD", "securityTypeName": "Cash"},
            {"ticker": "SWAP1", "securityTypeName": "Total Return Swap"},
        ])
        response = self._response(payload={"holdings": holdings})
        with patch.object(stock_scanner.requests, "get", return_value=response):
            actual = stock_scanner._download_qqq_tickers()
        self.assertEqual(len(actual), 100)
        self.assertNotIn("USD", actual)
        self.assertNotIn("SWAP1", actual)

    def test_universe_merges_holdings_memberships_and_caches(self):
        spy = [f"S{i:03d}" for i in range(500)]
        qqq = ["S000"] + [f"Q{i:03d}" for i in range(99)]
        with patch.object(stock_scanner, "_download_spy_tickers", return_value=spy) as spy_fetch:
            with patch.object(stock_scanner, "_download_qqq_tickers", return_value=qqq) as qqq_fetch:
                universe = stock_scanner.get_stock_universe()
                cached = stock_scanner.get_stock_universe()
        self.assertEqual(universe["S000"], [
            "QQQ holdings (Nasdaq-100 proxy)",
            "SPY holdings (S&P 500 proxy)",
        ])
        self.assertEqual(universe["Q001"], ["QQQ holdings (Nasdaq-100 proxy)"])
        self.assertEqual(len(universe), 599)
        self.assertEqual(cached, universe)
        spy_fetch.assert_called_once()
        qqq_fetch.assert_called_once()

    def test_missing_credentials_fails_closed(self):
        with patch.dict("os.environ", {"ALPACA_API_KEY": "", "ALPACA_API_SECRET": ""}):
            with self.assertRaises(RuntimeError):
                stock_scanner._headers()


if __name__ == "__main__":
    unittest.main()

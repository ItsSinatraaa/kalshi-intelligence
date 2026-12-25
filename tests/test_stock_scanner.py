import unittest
from unittest.mock import Mock, patch

import pandas as pd
import requests

from core import stock_scanner


class StockScannerTests(unittest.TestCase):
    def setUp(self):
        stock_scanner._spy_symbols_cache = None
        stock_scanner._nasdaq_symbols_cache = None
        stock_scanner._spy_next_refresh = 0.0
        stock_scanner._nasdaq_next_refresh = 0.0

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
            ["SPDR S&P 500 ETF Trust", None, None],
            ["Daily holdings", None, None],
            ["Name", "Ticker", "Weight"],
        ] + [[f"Company {i}", ticker, 0.1] for i, ticker in enumerate(tickers)]
        frame = pd.DataFrame(rows)
        with patch.object(stock_scanner.requests, "get", return_value=self._response(b"xlsx")):
            with patch.object(stock_scanner.pd, "read_excel", return_value=frame):
                actual = stock_scanner._download_spy_tickers()
        self.assertEqual(len(actual), 500)
        self.assertIn("S000", actual)
        self.assertIn("S499", actual)

    def test_nasdaq_reader_uses_public_constituent_json(self):
        rows = [
            {"symbol": f"Q{i:03d}", "companyName": f"Company {i}"}
            for i in range(100)
        ]
        response = self._response(payload={"data": {"data": {"rows": rows}}})
        with patch.object(stock_scanner.requests, "get", return_value=response) as get:
            actual = stock_scanner._download_qqq_tickers()
        self.assertEqual(len(actual), 100)
        self.assertIn("Q000", actual)
        self.assertIn("Q099", actual)
        self.assertIn("api.nasdaq.com/api/quote/list-type/nasdaq100", get.call_args.args[0])

    def test_universe_merges_sources_and_caches_them(self):
        spy = [f"S{i:03d}" for i in range(500)]
        nasdaq = ["S000"] + [f"Q{i:03d}" for i in range(99)]
        with patch.object(stock_scanner, "_download_spy_tickers", return_value=spy) as spy_fetch:
            with patch.object(stock_scanner, "_download_qqq_tickers", return_value=nasdaq) as nasdaq_fetch:
                universe = stock_scanner.get_stock_universe()
                cached = stock_scanner.get_stock_universe()
        self.assertEqual(universe["S000"], [
            "Nasdaq 100 constituents",
            "SPY holdings (S&P 500 proxy)",
        ])
        self.assertEqual(universe["Q001"], ["Nasdaq 100 constituents"])
        self.assertEqual(len(universe), 599)
        self.assertEqual(cached, universe)
        spy_fetch.assert_called_once()
        nasdaq_fetch.assert_called_once()

    def test_spy_scanning_continues_when_nasdaq_source_times_out(self):
        spy = [f"S{i:03d}" for i in range(500)]
        with patch.object(stock_scanner, "_download_spy_tickers", return_value=spy):
            with patch.object(
                stock_scanner, "_download_qqq_tickers",
                side_effect=requests.exceptions.Timeout("Nasdaq timed out"),
            ) as nasdaq_fetch:
                universe = stock_scanner.get_stock_universe()
                cached = stock_scanner.get_stock_universe()
        self.assertEqual(len(universe), 500)
        self.assertEqual(universe["S000"], ["SPY holdings (S&P 500 proxy)"])
        self.assertEqual(cached, universe)
        nasdaq_fetch.assert_called_once()

    def test_nasdaq_only_fallback_works_if_spy_source_fails(self):
        nasdaq = [f"Q{i:03d}" for i in range(100)]
        with patch.object(
            stock_scanner, "_download_spy_tickers",
            side_effect=requests.exceptions.HTTPError("SPY unavailable"),
        ):
            with patch.object(stock_scanner, "_download_qqq_tickers", return_value=nasdaq):
                universe = stock_scanner.get_stock_universe()
        self.assertEqual(len(universe), 100)
        self.assertEqual(universe["Q000"], ["Nasdaq 100 constituents"])

    def test_missing_credentials_fails_closed(self):
        with patch.dict("os.environ", {"ALPACA_API_KEY": "", "ALPACA_API_SECRET": ""}):
            with self.assertRaises(RuntimeError):
                stock_scanner._headers()


if __name__ == "__main__":
    unittest.main()

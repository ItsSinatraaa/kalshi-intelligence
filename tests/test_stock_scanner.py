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
        response.text = content.decode("utf-8", errors="replace") if isinstance(content, bytes) else str(content)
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

    def test_iqq_reader_uses_blackrock_holdings_csv(self):
        lines = [
            'iShares Nasdaq 100 ETF',
            'Fund Holdings as of,"Dec 24, 2026"',
            'Inception Date,"Jul 08, 2026"',
            'Shares Outstanding,"64,000,000.00"',
            'Stock,"-"',
            'Bond,"-"',
            'Cash,"-"',
            'Other,"-"',
            'Ticker,Name,Type,Sector,Asset Class,Market Value,Weight (%)',
        ]
        lines.extend(
            f'"Q{i:03d}","Company {i}","EQUITY","Technology","Equity",1000,1.0'
            for i in range(100)
        )
        lines.append('"USD","Cash","CASH","-","Cash",100,0.1')
        response = self._response(content=("\n".join(lines)).encode("utf-8"))
        with patch.object(stock_scanner.requests, "get", return_value=response) as get:
            actual = stock_scanner._download_iqq_tickers()
        self.assertEqual(len(actual), 100)
        self.assertIn("Q000", actual)
        self.assertIn("Q099", actual)
        self.assertNotIn("USD", actual)
        self.assertIn("latest-holdings.csv", get.call_args.args[0])

    def test_universe_merges_sources_and_caches_them(self):
        spy = [f"S{i:03d}" for i in range(500)]
        nasdaq = ["S000"] + [f"Q{i:03d}" for i in range(99)]
        with patch.object(stock_scanner, "_download_spy_tickers", return_value=spy) as spy_fetch:
            with patch.object(stock_scanner, "_download_iqq_tickers", return_value=nasdaq) as nasdaq_fetch:
                universe = stock_scanner.get_stock_universe()
                cached = stock_scanner.get_stock_universe()
        self.assertEqual(universe["S000"], [
            "IQQ holdings (Nasdaq-100 proxy)",
            "SPY holdings (S&P 500 proxy)",
        ])
        self.assertEqual(universe["Q001"], ["IQQ holdings (Nasdaq-100 proxy)"])
        self.assertEqual(len(universe), 599)
        self.assertEqual(cached, universe)
        spy_fetch.assert_called_once()
        nasdaq_fetch.assert_called_once()

    def test_spy_scanning_continues_when_nasdaq_source_times_out(self):
        spy = [f"S{i:03d}" for i in range(500)]
        with patch.object(stock_scanner, "_download_spy_tickers", return_value=spy):
            with patch.object(
                stock_scanner, "_download_iqq_tickers",
                side_effect=requests.exceptions.Timeout("Nasdaq timed out"),
            ) as nasdaq_fetch:
                universe = stock_scanner.get_stock_universe()
                cached = stock_scanner.get_stock_universe()
        self.assertEqual(len(universe), 500)
        self.assertEqual(universe["S000"], ["SPY holdings (S&P 500 proxy)"])
        self.assertEqual(cached, universe)
        nasdaq_fetch.assert_called_once()

    def test_iqq_only_fallback_works_if_spy_source_fails(self):
        nasdaq = [f"Q{i:03d}" for i in range(100)]
        with patch.object(
            stock_scanner, "_download_spy_tickers",
            side_effect=requests.exceptions.HTTPError("SPY unavailable"),
        ):
            with patch.object(stock_scanner, "_download_iqq_tickers", return_value=nasdaq):
                universe = stock_scanner.get_stock_universe()
        self.assertEqual(len(universe), 100)
        self.assertEqual(universe["Q000"], ["IQQ holdings (Nasdaq-100 proxy)"])

    def test_missing_credentials_fails_closed(self):
        with patch.dict("os.environ", {"ALPACA_API_KEY": "", "ALPACA_API_SECRET": ""}):
            with self.assertRaises(RuntimeError):
                stock_scanner._headers()


if __name__ == "__main__":
    unittest.main()

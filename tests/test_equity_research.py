import unittest

from core.equity_research import (
    _is_equity_perps_market,
    match_equity_event_contracts,
    parse_portfolio_positions,
    rank_stock_candidates,
    _validate_assessment,
)


class EquityResearchTests(unittest.TestCase):
    def test_parse_portfolio_positions_and_weight_duplicate_costs(self):
        positions, errors = parse_portfolio_positions(
            "AAPL, 2, 100\nAAPL, 1, 130\n# comment\nMSFT, 0, 50\nBAD LINE"
        )
        self.assertEqual(len(positions), 1)
        self.assertEqual(positions[0]["ticker"], "AAPL")
        self.assertAlmostEqual(positions[0]["shares"], 3.0)
        self.assertAlmostEqual(positions[0]["average_cost"], 110.0)
        self.assertEqual(len(errors), 2)

    def test_empty_positions_are_valid_and_not_imputed(self):
        positions, errors = parse_portfolio_positions("")
        self.assertEqual(positions, [])
        self.assertEqual(errors, [])

    def test_rank_stock_candidates_uses_momentum_and_volume_without_buy_label(self):
        rows = [
            {"symbol": "AAA", "price": 10, "change_pct": 2, "volume_ratio": 4},
            {"symbol": "BBB", "price": 20, "change_pct": -3, "volume_ratio": 1},
            {"symbol": "CCC", "price": 0, "change_pct": 40, "volume_ratio": 8},
            {"symbol": "DDD", "price": 12, "change_pct": None, "volume_ratio": 2},
        ]
        ranked = rank_stock_candidates(rows, limit=10)
        self.assertEqual([row["ticker"] for row in ranked], ["AAA", "BBB"])
        self.assertEqual(ranked[0]["screen_direction"], "UP")
        self.assertEqual(ranked[1]["screen_direction"], "DOWN")
        self.assertNotIn("BUY", ranked[0])

    def test_equity_event_contract_match_uses_exact_symbol_or_equity_terms(self):
        stocks = [{"ticker": "AAPL"}, {"ticker": "NVDA"}]
        markets = [
            {"ticker": "KX-AAPL-EARNINGS", "title": "Will AAPL beat earnings?",
             "volume_24h_fp": 100, "open_interest_fp": 10},
            {"ticker": "KX-SPX-ABOVE", "title": "S&P 500 above 6000?",
             "volume_24h_fp": 200, "open_interest_fp": 20},
            {"ticker": "KX-APP-THING", "title": "Will APP be mentioned?",
             "volume_24h_fp": 500, "open_interest_fp": 50},
            {"ticker": "KX-SPORTS", "title": "Will a team win?",
             "volume_24h_fp": 999, "open_interest_fp": 999},
        ]
        matches = match_equity_event_contracts(markets, stocks)
        self.assertEqual({row["ticker"] for row in matches}, {"KX-AAPL-EARNINGS", "KX-SPX-ABOVE"})

    def test_equity_perps_filter_excludes_crypto_and_accepts_stock_or_known_index(self):
        known = {"AAPL", "NVDA"}
        self.assertTrue(_is_equity_perps_market({"asset_class": "equity"}, known))
        self.assertTrue(_is_equity_perps_market({"asset_class": "Stocks and ETFs"}, known))
        self.assertTrue(_is_equity_perps_market({"asset_class": "Equity Indices"}, known))
        self.assertTrue(_is_equity_perps_market({"underlying_ticker": "SPY"}, known))
        self.assertTrue(_is_equity_perps_market({"underlying_ticker": "AAPL"}, known))
        self.assertFalse(_is_equity_perps_market({"asset_class": "crypto", "underlying_ticker": "BTC"}, known))

    def test_validation_discards_unknown_assets_and_calculates_fee_aware_event_edge(self):
        stocks = [{"ticker": "AAPL"}]
        perps = [{
            "ticker": "KX-AAPL-PERP", "underlying_ticker": "AAPL",
            "bid": 99.0, "ask": 100.0, "status": "active", "schedule_is_open": True,
        }]
        events = [{
            "ticker": "KX-SPX-ABOVE",
            "yes_ask": 0.40,
            "no_ask": 0.62,
        }]
        evidence = [{"url": "https://source.example/article"}]
        assessment = {
            "best_stock_buys": [
                {"ticker": "AAPL", "action": "BUY", "source_urls": ["https://source.example/article", "https://invented.example"]},
                {"ticker": "MSFT", "action": "BUY"},
            ],
            "kalshi_perps": [
                {"ticker": "KX-AAPL-PERP", "direction": "LONG"},
                {"ticker": "KX-BTC-PERP", "direction": "LONG"},
            ],
            "kalshi_event_contracts": [
                {"ticker": "KX-SPX-ABOVE", "side": "YES", "estimated_yes_probability": 0.70}
            ],
        }
        result = _validate_assessment(assessment, stocks, perps, events, evidence)
        self.assertEqual([row["ticker"] for row in result["best_stock_buys"]], ["AAPL"])
        self.assertEqual(result["best_stock_buys"][0]["source_urls"], ["https://source.example/article"])
        self.assertEqual([row["ticker"] for row in result["kalshi_perps"]], ["KX-AAPL-PERP"])
        self.assertEqual(result["kalshi_perps"][0]["direction"], "LONG")
        event = result["kalshi_event_contracts"][0]
        self.assertEqual(event["side"], "YES")
        self.assertAlmostEqual(event["estimated_net_edge_cents"], 28.0)

    def test_perps_direction_becomes_no_trade_when_quotes_are_missing(self):
        perps = [{
            "ticker": "KX-AAPL-PERP", "underlying_ticker": "AAPL",
            "bid": None, "ask": None, "status": "active", "schedule_is_open": True,
        }]
        result = _validate_assessment(
            {"kalshi_perps": [
                {"ticker": "KX-AAPL-PERP", "direction": "LONG"}
            ]},
            [], perps, [], [],
        )
        self.assertEqual(result["kalshi_perps"][0]["direction"], "NO_TRADE")

    def test_non_positive_fee_adjusted_edge_becomes_no_trade(self):
        events = [{"ticker": "KX-SPX", "yes_ask": 0.65, "no_ask": 0.40}]
        result = _validate_assessment(
            {"kalshi_event_contracts": [
                {"ticker": "KX-SPX", "side": "YES", "estimated_yes_probability": 0.66}
            ]},
            [], [], events, [],
        )
        self.assertEqual(result["kalshi_event_contracts"][0]["side"], "NO_TRADE")

    def test_event_contract_without_valid_ask_cannot_be_recommended(self):
        events = [{"ticker": "KX-SPX", "yes_ask": None, "no_ask": None}]
        result = _validate_assessment(
            {"kalshi_event_contracts": [
                {"ticker": "KX-SPX", "side": "YES", "estimated_yes_probability": 0.90}
            ]},
            [], [], events, [],
        )
        self.assertEqual(result["kalshi_event_contracts"][0]["side"], "NO_TRADE")
        self.assertIsNone(result["kalshi_event_contracts"][0]["displayed_side_ask"])


if __name__ == "__main__":
    unittest.main()

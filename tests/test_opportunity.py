import unittest
from decimal import Decimal

from core.analytics import evaluate, fee_estimate
from core.opportunity import assess_market_opportunity


class OpportunityTests(unittest.TestCase):
    def test_standard_taker_fee_rounds_up_to_cent(self):
        self.assertEqual(fee_estimate("0.50", 1), Decimal("0.02"))
        self.assertEqual(fee_estimate("0.50", 100), Decimal("1.75"))

    def test_market_multiplier_is_applied(self):
        self.assertEqual(fee_estimate("0.50", 100, multiplier=Decimal("0")), Decimal("0.00"))
        self.assertEqual(fee_estimate("0.50", 100, multiplier=Decimal("2")), Decimal("3.50"))

    def test_yes_opportunity_is_selected_when_net_ev_is_positive(self):
        market = {"yes_ask_dollars": "0.50", "no_ask_dollars": "0.52"}
        assessment = {"decision": "REVIEW", "fair_yes": 0.60, "confidence": "HIGH"}
        result = assess_market_opportunity(market, assessment)
        self.assertIsNotNone(result)
        self.assertEqual(result["side"], "YES")
        self.assertGreater(result["unit"]["net_ev"], Decimal("0"))

    def test_low_confidence_is_not_recommended(self):
        market = {"yes_ask_dollars": "0.40", "no_ask_dollars": "0.60"}
        assessment = {"decision": "REVIEW", "fair_yes": 0.70, "confidence": "LOW"}
        self.assertIsNone(assess_market_opportunity(market, assessment))

    def test_no_trade_when_fees_consume_the_edge(self):
        market = {"yes_ask_dollars": "0.50", "no_ask_dollars": "0.50"}
        assessment = {"decision": "REVIEW", "fair_yes": 0.51, "confidence": "HIGH"}
        self.assertIsNone(assess_market_opportunity(market, assessment))

    def test_no_trade_when_assessment_is_pass(self):
        market = {"yes_ask_dollars": "0.20", "no_ask_dollars": "0.80"}
        assessment = {"decision": "PASS", "fair_yes": 0.90, "confidence": "HIGH"}
        self.assertIsNone(assess_market_opportunity(market, assessment))


if __name__ == "__main__":
    unittest.main()

"""Deterministic opportunity evaluation helpers.

These calculations are estimates for research and paper proposals only. The
standard Kalshi taker fee is used unless a market-specific multiplier is supplied.
"""
from .analytics import D, evaluate


def assess_market_opportunity(market, assessment):
    """Evaluate YES and NO at displayed asks and return the stronger candidate.

    Returns None unless the AI assessment is REVIEW with a usable probability
    and at least MEDIUM confidence. The result is not an instruction to trade.
    """
    if not isinstance(assessment, dict):
        return None
    fair_yes = assessment.get("fair_yes")
    confidence = str(assessment.get("confidence") or "LOW").upper()
    if assessment.get("decision") != "REVIEW" or fair_yes is None:
        return None
    if confidence not in {"MEDIUM", "HIGH"}:
        return None

    try:
        fair = D(fair_yes)
        if not (D("0") <= fair <= D("1")):
            return None
    except Exception:
        return None

    multiplier = D(market.get("fee_multiplier", 1))
    if multiplier <= 0:
        multiplier = D("1")

    choices = []
    for side, key in (("YES", "yes_ask_dollars"), ("NO", "no_ask_dollars")):
        price = D(market.get(key))
        if not (D("0") < price < D("1")):
            continue
        unit = evaluate(side, price, fair, 1, fee_multiplier=multiplier)
        if unit["net_ev"] <= 0:
            continue
        # Rank on net expected value relative to capital at risk, not raw edge.
        roi = unit["net_ev"] / unit["max_cost"] if unit["max_cost"] > 0 else D("0")
        confidence_factor = D("1") if confidence == "HIGH" else D("0.75")
        score = roi * confidence_factor
        choices.append({
            "side": side,
            "price": price,
            "unit": unit,
            "rank_score": score,
            "confidence": confidence,
            "fee_multiplier": multiplier,
        })
    if not choices:
        return None
    return max(choices, key=lambda item: item["rank_score"])

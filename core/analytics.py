from decimal import Decimal, ROUND_CEILING

def D(x):
    try: return Decimal(str(x))
    except Exception: return Decimal("0")

def fee_estimate(price, quantity, rate=Decimal("0.07"), multiplier=Decimal("1")):
    """Estimate standard taker fees; market-specific schedules may differ."""
    raw = D(multiplier) * rate * D(quantity) * D(price) * (Decimal(1) - D(price))
    return raw.quantize(Decimal("0.01"), rounding=ROUND_CEILING)

def evaluate(side, entry, fair_yes, quantity, fee_multiplier=Decimal("1")):
    side, p, fair, q = side.upper(), D(entry), D(fair_yes), D(quantity)
    if side not in {"YES", "NO"}: raise ValueError("Side must be YES or NO")
    if not (0 < p < 1 and 0 <= fair <= 1 and q > 0):
        raise ValueError("Invalid price, probability, or quantity")
    side_fair = fair if side == "YES" else Decimal(1) - fair
    gross = q * (side_fair - p)
    fees = fee_estimate(p, q, multiplier=fee_multiplier)
    return {"gross_ev": gross, "fee": fees, "net_ev": gross-fees,
            "max_cost": q*p+fees, "edge": side_fair-p}

def market_row(m):
    def n(k): return D(m.get(k))
    bid, ask = n("yes_bid_dollars"), n("yes_ask_dollars")
    spread = (ask-bid)*100 if bid and ask >= bid else None
    return {"ticker":m.get("ticker",""), "title":m.get("title") or m.get("subtitle") or "",
            "category":m.get("category") or "Uncategorized",
            "yes_bid":float(bid) if bid else None, "yes_ask":float(ask) if ask else None,
            "no_bid":float(n("no_bid_dollars")) if n("no_bid_dollars") else None,
            "no_ask":float(n("no_ask_dollars")) if n("no_ask_dollars") else None,
            "spread_cents":float(spread) if spread is not None else None,
            "volume_24h":float(n("volume_24h_fp")), "open_interest":float(n("open_interest_fp")),
            "close_time":m.get("close_time",""), "rules":m.get("rules_primary","")}

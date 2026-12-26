"""Scheduled, paper-only market research and proposal generation."""
import logging
import os
import threading
import time
from datetime import datetime, timezone, timedelta
from decimal import Decimal

from .analytics import D, evaluate
from .opportunity import assess_market_opportunity
from .ai_research import screen_candidate, research_candidate
from .discord_alerts import notify
from .prediction_resolver import resolve_pending_predictions
from .storage import (
    get_market_snapshot, get_multivariate_market_snapshot, get_ai_research,
    get_daily_research_usage, save_ai_research, add_proposal,
    has_proposal_for_ticker, get_proposals,
)

logger = logging.getLogger(__name__)
_lock = threading.Lock()
_started = False
INTERVAL_SECONDS = 2 * 60 * 60
MAX_RESEARCH_PER_CYCLE = 2
RESEARCH_COOLDOWN_HOURS = 12
MAX_TRADE_LOSS = Decimal("1")
MAX_POSITION_COST = Decimal("3")
MAX_TOTAL_EXPOSURE = Decimal("10")
MIN_NET_EV = Decimal("0.25")


def _market_age_ok(saved_at, max_age_minutes=30):
    if not saved_at:
        return False
    try:
        stamp = datetime.fromisoformat(str(saved_at).replace("Z", "+00:00"))
        return datetime.now(timezone.utc) - stamp <= timedelta(minutes=max_age_minutes)
    except (TypeError, ValueError):
        return False


def _proposal_from_research(market, research):
    assessment = research.get("assessment") or {}
    fair_yes = assessment.get("fair_yes")
    if (assessment.get("decision") != "REVIEW" or fair_yes is None
            or assessment.get("confidence") not in {"MEDIUM", "HIGH"}):
        return None
    ticker = market.get("ticker", "")
    if has_proposal_for_ticker(ticker):
        return None

    opportunity = assess_market_opportunity(market, assessment)
    if not opportunity:
        return None
    side = opportunity["side"]
    price = opportunity["price"]
    unit = opportunity["unit"]
    qty_by_loss = int(MAX_TRADE_LOSS / unit["max_cost"]) if unit["max_cost"] > 0 else 0
    qty_by_position = int(MAX_POSITION_COST / unit["max_cost"]) if unit["max_cost"] > 0 else 0
    qty = max(0, min(5, qty_by_loss, qty_by_position))
    if qty < 1:
        return None
    result = evaluate(side, price, D(fair_yes), qty, fee_multiplier=opportunity["fee_multiplier"])
    if result["net_ev"] < MIN_NET_EV:
        return None
    current_exposure = sum(
        D(item.get("max_cost") or 0)
        for item in get_proposals()
        if item.get("status") in {"PENDING", "APPROVED_FOR_PAPER"}
    )
    if current_exposure + result["max_cost"] > MAX_TOTAL_EXPOSURE:
        return None

    evidence = research.get("evidence") or []
    sources = "\n".join(f'- {item.get("title") or item.get("url")}: {item.get("url")}' for item in evidence[:4])
    rationale = (
        "AUTOMATIC RESEARCH PROPOSAL — PAPER/APPROVAL QUEUE ONLY. "
        f'AI confidence: {assessment.get("confidence")}. '
        f'AI fair YES probability: {float(fair_yes):.1%}. '
        f'{assessment.get("summary", "")} '
        f'Counterarguments: {"; ".join(assessment.get("counterarguments") or [])}. '
        f'Resolution risks: {"; ".join(assessment.get("resolution_risks") or [])}. '
        f'Sources:\n{sources}'
    )
    proposal = {
        "ticker": ticker,
        "title": market.get("title") or market.get("subtitle") or "",
        "side": side,
        "entry": float(price),
        "fair_yes": float(fair_yes),
        "qty": qty,
        "gross": float(result["gross_ev"]),
        "fee": float(result["fee"]),
        "net": float(result["net_ev"]),
        "max_cost": float(result["max_cost"]),
        "rationale": rationale[:5000],
    }
    return add_proposal(proposal), proposal


def run_research_cycle():
    if os.getenv("AUTO_RESEARCH_ENABLED", "false").strip().lower() not in {"1", "true", "yes", "on"}:
        return {"state": "disabled", "researched": 0, "proposals": 0}
    saved_at, regular = get_market_snapshot()
    mve_saved_at, _, exotics = get_multivariate_market_snapshot()
    if not _market_age_ok(saved_at) and not _market_age_ok(mve_saved_at):
        return {"state": "stale_market_data", "researched": 0, "proposals": 0}

    # Never research a stale feed merely because the other feed is fresh.
    markets = (list(regular or []) if _market_age_ok(saved_at) else [])
    markets += (list(exotics or []) if _market_age_ok(mve_saved_at) else [])
    unique = {}
    for market in markets:
        ticker = market.get("ticker")
        if ticker:
            unique.setdefault(ticker, market)

    recent = get_ai_research(200)
    cutoff = datetime.now(timezone.utc) - timedelta(hours=RESEARCH_COOLDOWN_HOURS)
    recently_researched = set()
    for item in recent:
        try:
            stamp = datetime.fromisoformat(str(item.get("researched", "")).replace("Z", "+00:00"))
            if stamp >= cutoff:
                recently_researched.add(item.get("ticker"))
        except (TypeError, ValueError):
            continue

    candidates = []
    for market in unique.values():
        candidate = screen_candidate(market, min_volume=100, max_spread_cents=12)
        if candidate and candidate["ticker"] not in recently_researched:
            candidates.append((candidate["screen_score"], market))
    candidates.sort(key=lambda item: item[0], reverse=True)

    daily_limit = int(os.getenv("MAX_RESEARCH_PER_DAY", "4"))
    quota = get_daily_research_usage(daily_limit)
    automatic_slots = min(MAX_RESEARCH_PER_CYCLE, quota.get("automatic_remaining", 0))
    if automatic_slots <= 0:
        state = "manual_capacity_protected" if quota.get("remaining", 0) > 0 else "daily_quota_exhausted"
        return {"state": state, "researched": 0, "proposals": 0}

    researched = proposals = 0
    for _, market in candidates[:automatic_slots]:
        try:
            result = research_candidate(market, source="automatic")
            save_ai_research(result)
            researched += 1
            generated = _proposal_from_research(market, result)
            if generated:
                pid, proposal = generated
                proposals += 1
                try:
                    notify(
                        f'Kalshi proposal #{pid} needs your approval\n'
                        f'{proposal["ticker"]} · {proposal["side"]} @ ${proposal["entry"]:.3f}\n'
                        f'{proposal["qty"]} contracts · estimated net EV ${proposal["net"]:+.2f}\n'
                        f'Max estimated cost ${proposal["max_cost"]:.2f}. No order was placed.'
                    )
                except Exception as exc:
                    logger.warning("Discord proposal alert failed: %s", exc)
        except Exception as exc:
            logger.warning("Automatic research failed for %s: %s", market.get("ticker"), exc)
    return {"state": "ok", "researched": researched, "proposals": proposals}


def _worker():
    while True:
        try:
            result = run_research_cycle()
            if result.get("state") not in {"disabled"}:
                logger.info("Automatic research cycle: %s", result)
            settlement_result = resolve_pending_predictions(max_markets=25)
            if settlement_result.get("checked"):
                logger.info("Prediction settlement check: %s", settlement_result)
        except Exception:
            logger.exception("Automatic research cycle failed")
        time.sleep(INTERVAL_SECONDS)


def start_automation():
    global _started
    with _lock:
        if _started:
            return
        thread = threading.Thread(target=_worker, name="kalshi-auto-research", daemon=True)
        thread.start()
        _started = True

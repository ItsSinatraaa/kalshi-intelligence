"""One-click, read-only equity and Kalshi stock-market research.

The scan uses the existing SPY/Nasdaq constituent snapshot, public Kalshi event
markets, and Kalshi's separate Perps market-data read API. It never submits orders.
"""
import json
import logging
import math
import os
import re
from datetime import datetime, timezone

import requests

from .ai_research import _estimate_usage_cost
from .analytics import D, fee_estimate
from .config import KALSHI_ENV
from .storage import (
    mark_daily_research_attempt,
    save_equity_research_scan,
    record_ai_usage,
    reserve_daily_research_slot,
)

logger = logging.getLogger(__name__)

TICKER_PATTERN = re.compile(r"^[A-Z][A-Z0-9.-]{0,9}$")
EQUITY_ASSET_CLASS_TERMS = ("equity", "equities", "stock", "stocks", "etf", "index", "indices")
INDEX_UNDERLYINGS = {"SPX", "SP500", "SPY", "NDX", "NASDAQ100", "QQQ", "DJI", "DJIA", "DIA", "RUT", "IWM"}
EQUITY_TERMS = (
    "s&p 500", "s&p", "nasdaq", "dow jones", "russell 2000",
    "stock market", "equity", "equities", "shares", "wall street",
)


def _number(value):
    try:
        number = float(value)
        return number if math.isfinite(number) else None
    except (TypeError, ValueError):
        return None


def parse_portfolio_positions(text):
    """Parse manual positions: one CSV row per line: TICKER, shares, average cost."""
    positions = {}
    errors = []
    for line_number, raw_line in enumerate(str(text or "").splitlines(), start=1):
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        parts = [part.strip() for part in line.split(",")]
        if len(parts) != 3:
            errors.append(f"Line {line_number}: use TICKER, SHARES, AVERAGE_COST.")
            continue
        ticker = parts[0].upper()
        shares = _number(parts[1])
        average_cost = _number(parts[2])
        if not TICKER_PATTERN.fullmatch(ticker):
            errors.append(f"Line {line_number}: invalid ticker '{parts[0]}'.")
            continue
        if shares is None or shares <= 0 or average_cost is None or average_cost <= 0:
            errors.append(f"Line {line_number}: shares and average cost must be positive numbers.")
            continue
        current = positions.get(ticker)
        if current:
            total_shares = current["shares"] + shares
            weighted_cost = (
                current["shares"] * current["average_cost"] + shares * average_cost
            ) / total_shares
            positions[ticker] = {"ticker": ticker, "shares": total_shares, "average_cost": weighted_cost}
        else:
            positions[ticker] = {"ticker": ticker, "shares": shares, "average_cost": average_cost}
    return list(positions.values()), errors


def rank_stock_candidates(stock_rows, limit=20):
    """Select a balanced set of active movers for research, not a buy recommendation."""
    candidates = []
    for row in stock_rows or []:
        symbol = str(row.get("symbol") or "").strip().upper()
        price = _number(row.get("price"))
        change = _number(row.get("change_pct"))
        if not TICKER_PATTERN.fullmatch(symbol) or price is None or price <= 0 or change is None:
            continue
        volume_ratio = _number(row.get("volume_ratio"))
        if volume_ratio is None or volume_ratio <= 0:
            volume_ratio = 1.0
        # Cap the volume multiplier so a noisy or bad volume field cannot dominate.
        volume_factor = min(max(volume_ratio, 0.25), 4.0)
        score = abs(change) * math.sqrt(volume_factor)
        candidates.append({
            "ticker": symbol,
            "price": round(price, 4),
            "change_pct": round(change, 4),
            "volume": int(_number(row.get("volume")) or 0),
            "volume_ratio": round(volume_ratio, 3),
            "indices": str(row.get("indices") or ""),
            "screen_score": round(score, 4),
            "screen_direction": "UP" if change > 0 else ("DOWN" if change < 0 else "FLAT"),
            "quote_timestamp": str(row.get("timestamp") or ""),
            "feed": str(row.get("feed") or "unknown"),
        })
    return sorted(candidates, key=lambda item: item["screen_score"], reverse=True)[:max(1, int(limit))]


def _equity_perps_read_url():
    override = os.getenv("KALSHI_PERPS_READ_BASE_URL", "").strip()
    if override:
        return override.rstrip("/")
    if KALSHI_ENV == "demo":
        return "https://external-api-read.demo.kalshi.co/trade-api/v2"
    return "https://external-api-read.kalshi.com/trade-api/v2"


def _is_equity_perps_market(market, known_tickers):
    asset_class = str(market.get("asset_class") or "").strip().lower()
    underlying = str(market.get("underlying_ticker") or "").strip().upper()
    has_equity_class = any(term in asset_class for term in EQUITY_ASSET_CLASS_TERMS)
    return has_equity_class or underlying in (known_tickers | INDEX_UNDERLYINGS)


def fetch_active_equity_perps(known_tickers=None, session=None):
    """Read active Kalshi margin markets; return only equity/index underlyings."""
    own_session = session is None
    http = session or requests.Session()
    known = {str(ticker).upper() for ticker in (known_tickers or set())}
    try:
        response = http.get(
            f"{_equity_perps_read_url()}/margin/markets",
            params={"status": "active"},
            headers={"Accept": "application/json", "User-Agent": "KalshiIntelligence/1.0 (read-only)"},
            timeout=(8, 25),
        )
        response.raise_for_status()
        payload = response.json()
        markets = payload.get("markets")
        if not isinstance(markets, list):
            raise ValueError("Kalshi Perps response did not include a markets list.")
        result = []
        for market in markets:
            if not isinstance(market, dict) or not _is_equity_perps_market(market, known):
                continue
            ticker = str(market.get("ticker") or "").strip()
            underlying = str(market.get("underlying_ticker") or "").strip().upper()
            if not ticker or not underlying:
                continue
            result.append({
                "ticker": ticker,
                "underlying_ticker": underlying,
                "title": str(market.get("title") or ""),
                "asset_class": str(market.get("asset_class") or ""),
                "status": str(market.get("status") or ""),
                "price": _number(market.get("price")),
                "bid": _number(market.get("bid")),
                "ask": _number(market.get("ask")),
                "volume_24h": _number(market.get("volume_24h")),
                "open_interest": _number(market.get("open_interest")),
                "leverage_estimate": _number(market.get("leverage_estimate")),
                "long_leverage_estimates": market.get("long_leverage_estimates") or {},
                "short_leverage_estimates": market.get("short_leverage_estimates") or {},
                "contract_size": str(market.get("contract_size") or ""),
                "underlying_multiplier": str(market.get("underlying_multiplier") or ""),
                "schedule_is_open": (market.get("schedule") or {}).get("is_open"),
                "reference_price": (market.get("reference_price") or {}).get("price"),
                "settlement_mark_price": (market.get("settlement_mark_price") or {}).get("price"),
            })
        return result
    finally:
        if own_session:
            http.close()


def match_equity_event_contracts(event_markets, stock_candidates, limit=20):
    """Find visible event contracts tied to equities, indexes, or candidate tickers."""
    candidate_tickers = {item["ticker"] for item in (stock_candidates or [])}
    result = []
    for market in event_markets or []:
        ticker = str(market.get("ticker") or "").strip()
        title = str(market.get("title") or market.get("subtitle") or "")
        rules = str(market.get("rules_primary") or "")
        haystack = f" {ticker} {title} {rules} ".upper()
        matched_symbols = [
            symbol for symbol in candidate_tickers
            if re.search(rf"(?<![A-Z0-9]){re.escape(symbol)}(?![A-Z0-9])", haystack)
        ]
        lower_text = haystack.lower()
        matched_terms = [term for term in EQUITY_TERMS if term in lower_text]
        if not matched_symbols and not matched_terms:
            continue
        yes_bid = _number(market.get("yes_bid_dollars", market.get("yes_bid")))
        yes_ask = _number(market.get("yes_ask_dollars", market.get("yes_ask")))
        no_bid = _number(market.get("no_bid_dollars", market.get("no_bid")))
        no_ask = _number(market.get("no_ask_dollars", market.get("no_ask")))
        volume = _number(market.get("volume_24h_fp", market.get("volume_24h"))) or 0.0
        open_interest = _number(market.get("open_interest_fp", market.get("open_interest"))) or 0.0
        result.append({
            "ticker": ticker,
            "title": title,
            "category": str(market.get("category") or "Uncategorized"),
            "matched_stock_symbols": matched_symbols,
            "matched_equity_terms": matched_terms,
            "yes_bid": yes_bid,
            "yes_ask": yes_ask,
            "no_bid": no_bid,
            "no_ask": no_ask,
            "volume_24h": volume,
            "open_interest": open_interest,
            "close_time": str(market.get("close_time") or ""),
            "rules": rules[:1200],
        })
    result.sort(key=lambda item: (item["volume_24h"] + item["open_interest"]), reverse=True)
    return result[:max(1, int(limit))]


def _fetch_tavily_evidence(stock_candidates, perps_markets, event_contracts):
    api_key = os.getenv("TAVILY_API_KEY", "").strip()
    if not api_key:
        raise RuntimeError("TAVILY_API_KEY is not configured; the full research scan cannot run.")
    symbols = [item["ticker"] for item in (stock_candidates or [])[:12]]
    themes = [item["title"] for item in (event_contracts or [])[:4] if item.get("title")]
    query_parts = [
        "latest company earnings, financial results, guidance, material filings and market-moving news for",
        ", ".join(symbols) if symbols else "the current S&P 500 and Nasdaq 100 market",
    ]
    if themes:
        query_parts.extend(["Also research these listed stock-market event contracts:", "; ".join(themes)])
    response = requests.post(
        "https://api.tavily.com/search",
        json={
            "api_key": api_key,
            "query": " ".join(query_parts),
            "search_depth": "advanced",
            "max_results": 10,
            "include_answer": False,
        },
        timeout=(10, 35),
    )
    response.raise_for_status()
    results = response.json().get("results") or []
    evidence = []
    for item in results:
        if not item.get("url") or not item.get("content"):
            continue
        evidence.append({
            "title": str(item.get("title") or "")[:250],
            "url": str(item["url"])[:1000],
            "content": str(item["content"])[:2200],
        })
    if not evidence:
        raise RuntimeError("Tavily returned no usable research evidence.")
    return evidence


def _call_research_model(stock_candidates, perps_markets, event_contracts, portfolio_positions, evidence):
    api_key = os.getenv("AI_API_KEY", "").strip()
    model = os.getenv("AI_MODEL", "").strip()
    if not api_key or not model:
        raise RuntimeError("AI_API_KEY and AI_MODEL must be configured.")
    base_url = os.getenv("AI_BASE_URL", "https://api.openai.com/v1").rstrip("/")
    allowed = {
        "stocks": [item["ticker"] for item in stock_candidates],
        "perps": [item["ticker"] for item in perps_markets],
        "event_contracts": [item["ticker"] for item in event_contracts],
    }
    instructions = {
        "task": (
            "Produce a cautious research comparison of individual stocks/ETFs to buy, "
            "Kalshi equity/index perpetual futures, and Kalshi event contracts about "
            "stocks or equity indexes. Keep the three instruments distinct."
        ),
        "candidate_universe": {
            "stocks_and_etfs": stock_candidates,
            "kalshi_equity_perpetual_futures": perps_markets,
            "kalshi_equity_event_contracts": event_contracts,
        },
        "user_portfolio_positions": portfolio_positions,
        "evidence": evidence,
        "allowed_identifiers": allowed,
        "rules": [
            "Only recommend identifiers contained in the matching allowed_identifiers list. Never invent an instrument.",
            "Treat stock screening inputs as one-day activity indicators, not long-term fundamentals or a complete technical history.",
            "Do not state that a stock is undervalued, has a particular P/E, or has a target price unless supplied evidence directly supports it.",
            "Separate sourced facts from interpretation. Cite only URLs included in the evidence list.",
            "Use BUY only for a stock with a defensible evidence-backed thesis; otherwise use WATCH or AVOID.",
            "For perpetual futures, use LONG, SHORT, or NO_TRADE and discuss leverage, liquidation, funding, gaps and trading-session risks. Never imply the leverage estimate is a safe recommendation.",
            "For event contracts, use YES, NO, or NO_TRADE. Give an estimated YES probability only when evidence is sufficient; otherwise use null and NO_TRADE.",
            "A displayed market price is not guaranteed execution. Flag missing or stale quotes and poor liquidity.",
            "Assess portfolio overlap and concentration using only the positions supplied. An empty position list means holdings are unknown, not zero.",
            "Do not infer the user's cash balance, affordability, risk tolerance, tax position, or position size.",
            "Respect a small account: prefer WATCH or NO_TRADE where minimum notional, leverage or uncertainty makes risk disproportionate.",
            "It is acceptable and preferred to return no qualifying opportunities.",
            "This is research only. Never instruct the app to submit an order."
        ],
        "required_json": {
            "market_overview": "brief market regime summary with evidence caveats",
            "best_stock_buys": [{
                "ticker": "exact allowed stock ticker",
                "action": "BUY, WATCH, or AVOID",
                "confidence": "LOW, MEDIUM, or HIGH",
                "time_horizon": "short, medium, or long term",
                "thesis": "concise evidence-backed thesis",
                "catalysts": ["..."],
                "risks": ["..."],
                "portfolio_fit": "fit, overlap, or unknown with explanation",
                "source_urls": ["exact URLs from supplied evidence"]
            }],
            "kalshi_perps": [{
                "ticker": "exact allowed perps ticker",
                "underlying_ticker": "underlying",
                "direction": "LONG, SHORT, or NO_TRADE",
                "confidence": "LOW, MEDIUM, or HIGH",
                "thesis": "why, or why no trade",
                "risks": ["include leverage, funding, liquidation and liquidity risks"],
                "source_urls": ["exact URLs from supplied evidence"]
            }],
            "kalshi_event_contracts": [{
                "ticker": "exact allowed event market ticker",
                "side": "YES, NO, or NO_TRADE",
                "confidence": "LOW, MEDIUM, or HIGH",
                "estimated_yes_probability": "0 to 1, or null",
                "thesis": "reasoning tied to the exact contract and its rules",
                "risks": ["..."],
                "source_urls": ["exact URLs from supplied evidence"]
            }],
            "portfolio_assessment": {
                "known_positions": ["..."],
                "concentration_risks": ["..."],
                "overlapping_exposures": ["..."],
                "missing_information": ["..."]
            },
            "no_trade_reasons": ["..."],
            "data_limitations": ["..."]
        }
    }
    response = requests.post(
        f"{base_url}/chat/completions",
        headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
        json={
            "model": model,
            "temperature": 0.1,
            "response_format": {"type": "json_object"},
            "messages": [
                {
                    "role": "system",
                    "content": (
                        "You are a conservative equity and prediction-market research analyst. "
                        "Never fabricate a fact, data point, market, source or certainty. "
                        "Return only valid JSON matching the requested structure."
                    ),
                },
                {"role": "user", "content": json.dumps(instructions, ensure_ascii=False)},
            ],
        },
        timeout=(15, 120),
    )
    if not response.ok:
        try:
            error_body = response.json()
            detail = error_body.get("error", error_body)
            if isinstance(detail, dict):
                detail = detail.get("message") or detail.get("code") or str(detail)
            else:
                detail = str(detail)
        except ValueError:
            detail = response.text[:1000]
        raise RuntimeError(
            f"AI API returned HTTP {response.status_code}: {str(detail)[:1000]}"
        )
    payload = response.json()
    usage = payload.get("usage") or {}
    actual_model = payload.get("model") or model
    estimated_cost, pricing_source = _estimate_usage_cost(model, usage)
    record_ai_usage({
        "model": actual_model,
        "input_tokens": usage.get("prompt_tokens"),
        "cached_input_tokens": (usage.get("prompt_tokens_details") or {}).get("cached_tokens", 0),
        "output_tokens": usage.get("completion_tokens"),
        "total_tokens": usage.get("total_tokens"),
        "estimated_cost_usd": estimated_cost,
        "request_id": payload.get("id") or response.headers.get("x-request-id"),
        "pricing_source": pricing_source,
    })
    content = payload["choices"][0]["message"]["content"]
    result = json.loads(content)
    if not isinstance(result, dict):
        raise ValueError("AI research response was not a JSON object.")
    return result


def _validate_assessment(assessment, stock_candidates, perps_markets, event_contracts, evidence):
    stock_ids = {item["ticker"] for item in stock_candidates}
    perps_ids = {item["ticker"] for item in perps_markets}
    event_by_id = {item["ticker"]: item for item in event_contracts}
    evidence_urls = {item["url"] for item in evidence}

    def clean_urls(item):
        urls = item.get("source_urls") or []
        return [url for url in urls if isinstance(url, str) and url in evidence_urls]

    valid_stocks = []
    for item in assessment.get("best_stock_buys") or []:
        if not isinstance(item, dict) or item.get("ticker") not in stock_ids:
            continue
        action = str(item.get("action") or "WATCH").upper()
        if action not in {"BUY", "WATCH", "AVOID"}:
            action = "WATCH"
        confidence = str(item.get("confidence") or "LOW").upper()
        if confidence not in {"LOW", "MEDIUM", "HIGH"}:
            confidence = "LOW"
        valid_stocks.append({
            **item, "ticker": item["ticker"], "action": action,
            "confidence": confidence, "source_urls": clean_urls(item),
        })

    valid_perps = []
    for item in assessment.get("kalshi_perps") or []:
        if not isinstance(item, dict) or item.get("ticker") not in perps_ids:
            continue
        direction = str(item.get("direction") or "NO_TRADE").upper()
        if direction not in {"LONG", "SHORT", "NO_TRADE"}:
            direction = "NO_TRADE"
        market = next(market for market in perps_markets if market["ticker"] == item["ticker"])
        bid, ask = market.get("bid"), market.get("ask")
        quote_is_valid = (
            bid is not None and ask is not None and bid > 0 and ask > 0 and ask >= bid
        )
        if (
            direction in {"LONG", "SHORT"}
            and (
                not quote_is_valid
                or str(market.get("status") or "").lower() != "active"
                or market.get("schedule_is_open") is False
            )
        ):
            direction = "NO_TRADE"
        confidence = str(item.get("confidence") or "LOW").upper()
        if confidence not in {"LOW", "MEDIUM", "HIGH"}:
            confidence = "LOW"
        valid_perps.append({
            **item,
            "ticker": item["ticker"],
            "underlying_ticker": market.get("underlying_ticker"),
            "direction": direction,
            "market_bid": bid,
            "market_ask": ask,
            "confidence": confidence,
            "source_urls": clean_urls(item),
        })

    valid_events = []
    for item in assessment.get("kalshi_event_contracts") or []:
        if not isinstance(item, dict) or item.get("ticker") not in event_by_id:
            continue
        side = str(item.get("side") or "NO_TRADE").upper()
        if side not in {"YES", "NO", "NO_TRADE"}:
            side = "NO_TRADE"
        probability = _number(item.get("estimated_yes_probability"))
        if probability is not None and not 0 <= probability <= 1:
            probability = None
        market = event_by_id[item["ticker"]]
        ask = market.get("yes_ask") if side == "YES" else market.get("no_ask")
        net_edge_cents = None
        estimated_fee = None
        if side in {"YES", "NO"}:
            if probability is None or ask is None or not 0 < ask < 1:
                side = "NO_TRADE"
            else:
                side_probability = probability if side == "YES" else 1.0 - probability
                estimated_fee = float(fee_estimate(D(ask), 1))
                net_edge_cents = round((side_probability - ask - estimated_fee) * 100, 2)
                if net_edge_cents <= 0:
                    side = "NO_TRADE"
        confidence = str(item.get("confidence") or "LOW").upper()
        if confidence not in {"LOW", "MEDIUM", "HIGH"}:
            confidence = "LOW"
        valid_events.append({
            **item,
            "ticker": item["ticker"],
            "side": side,
            "estimated_yes_probability": probability,
            "displayed_side_ask": ask if side in {"YES", "NO"} else None,
            "estimated_fee_per_contract": estimated_fee,
            "estimated_net_edge_cents": net_edge_cents,
            "confidence": confidence,
            "source_urls": clean_urls(item),
        })

    portfolio = assessment.get("portfolio_assessment")
    if not isinstance(portfolio, dict):
        portfolio = {}
    return {
        **assessment,
        "best_stock_buys": valid_stocks,
        "kalshi_perps": valid_perps,
        "kalshi_event_contracts": valid_events,
        "portfolio_assessment": {
            "known_positions": portfolio.get("known_positions") or [],
            "concentration_risks": portfolio.get("concentration_risks") or [],
            "overlapping_exposures": portfolio.get("overlapping_exposures") or [],
            "missing_information": portfolio.get("missing_information") or [],
        },
        "no_trade_reasons": assessment.get("no_trade_reasons") or [],
        "data_limitations": assessment.get("data_limitations") or [],
    }


def run_equity_research_scan(stock_rows, event_markets, portfolio_positions=None, daily_limit=None):
    """Run one quota-counted, single-model-call scan over a bounded research shortlist."""
    stock_candidates = rank_stock_candidates(stock_rows, limit=20)
    if not stock_candidates:
        raise RuntimeError("No usable stock snapshots are available. Check the Alpaca stock scanner.")
    known_tickers = {str(row.get("symbol") or "").upper() for row in (stock_rows or [])}
    try:
        perps_markets = fetch_active_equity_perps(known_tickers=known_tickers)
        perps_warning = None
    except Exception as exc:
        logger.warning("Kalshi equity Perps feed unavailable: %s", exc)
        perps_markets = []
        perps_warning = f"Kalshi Perps market data unavailable ({type(exc).__name__}: {exc})."
    full_stock_universe = [
        {"ticker": str(row.get("symbol") or "").strip().upper()}
        for row in (stock_rows or [])
        if str(row.get("symbol") or "").strip()
    ]
    event_contracts = match_equity_event_contracts(event_markets, full_stock_universe, limit=20)
    limit = daily_limit or int(os.getenv("MAX_RESEARCH_PER_DAY", "4"))
    quota = reserve_daily_research_slot(
        limit, source="manual", ticker="EQUITY_SCAN", title="Full equity and Kalshi market scan"
    )
    if not quota["allowed"]:
        raise RuntimeError(
            f"Daily AI research limit reached ({quota['attempts']}/{quota['limit']} UTC). "
            "The full scan did not send a Tavily or AI request."
        )
    attempt_id = quota.get("attempt_id")
    try:
        evidence = _fetch_tavily_evidence(stock_candidates, perps_markets, event_contracts)
        assessment = _call_research_model(
            stock_candidates, perps_markets, event_contracts,
            portfolio_positions or [], evidence,
        )
        assessment = _validate_assessment(
            assessment, stock_candidates, perps_markets, event_contracts, evidence
        )
        result = {
            "scanned_at": datetime.now(timezone.utc).isoformat(),
            "stocks_screened": len(stock_rows or []),
            "stock_candidates": stock_candidates,
            "perps_markets": perps_markets,
            "event_contracts": event_contracts,
            "portfolio_positions_supplied": len(portfolio_positions or []),
            "perps_warning": perps_warning,
            "evidence": evidence,
            "assessment": assessment,
            "quota": {
                "attempts": quota["attempts"],
                "limit": quota["limit"],
                "remaining": quota["remaining"],
                "day": quota["day"],
            },
        }
        persistence = save_equity_research_scan(result)
        result["performance_record"] = persistence
        if attempt_id is not None:
            mark_daily_research_attempt(attempt_id, "COMPLETED")
        return result
    except Exception as exc:
        if attempt_id is not None:
            mark_daily_research_attempt(
                attempt_id, "FAILED", f"{type(exc).__name__}: {exc}"
            )
        raise

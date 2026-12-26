"""Hybrid candidate screening and evidence-backed AI research.

The deterministic screen ranks markets before expensive research. Tavily supplies
source snippets and an OpenAI-compatible chat model assesses them. This module
never places orders and returns PASS when required evidence/configuration is absent.
"""
import json
import os
from datetime import datetime, timezone

import requests

from .analytics import D
from .storage import reserve_daily_research_slot, record_ai_usage, mark_daily_research_attempt


def screen_candidate(market, min_volume=100, max_spread_cents=12):
    """Return a deterministic screening record or None; this is not a forecast."""
    ticker = str(market.get("ticker") or "")
    title = str(market.get("title") or market.get("subtitle") or "")
    bid = D(market.get("yes_bid_dollars", market.get("yes_bid")))
    ask = D(market.get("yes_ask_dollars", market.get("yes_ask")))
    volume = D(market.get("volume_24h_fp", market.get("volume_24h")))
    oi = D(market.get("open_interest_fp", market.get("open_interest")))
    if not ticker or not title or not (0 < bid < 1 and 0 < ask < 1 and ask >= bid):
        return None
    spread = (ask - bid) * 100
    if volume < D(min_volume) or spread > D(max_spread_cents):
        return None
    midpoint = (bid + ask) / 2
    volume_score = min(float(volume) / max(float(min_volume), 100.0), 5.0)
    oi_score = min(float(oi) / 100.0, 3.0)
    spread_score = max(0.0, 1.0 - float(spread) / max(float(max_spread_cents), 1.0))
    price_score = 1.0 - abs(float(midpoint) - 0.5) * 0.5
    return {
        "ticker": ticker,
        "title": title,
        "rules": str(market.get("rules_primary") or ""),
        "category": str(market.get("category") or "Uncategorized"),
        "event_ticker": str(market.get("event_ticker") or ""),
        "series_ticker": str(market.get("series_ticker") or ""),
        "event_title": str(market.get("event_title") or ""),
        "yes_bid": float(bid),
        "yes_ask": float(ask),
        "midpoint": float(midpoint),
        "spread_cents": float(spread),
        "volume_24h": float(volume),
        "open_interest": float(oi),
        "screen_score": round(volume_score + oi_score + spread_score + price_score, 3),
        "close_time": str(market.get("close_time") or ""),
    }


def _get_evidence(query, limit=6):
    api_key = os.getenv("TAVILY_API_KEY", "").strip()
    if not api_key:
        raise RuntimeError("TAVILY_API_KEY is not configured")
    response = requests.post(
        "https://api.tavily.com/search",
        json={"api_key": api_key, "query": query, "search_depth": "advanced",
              "max_results": limit, "include_answer": False},
        timeout=(10, 35),
    )
    response.raise_for_status()
    results = response.json().get("results") or []
    evidence = []
    for item in results:
        if item.get("url") and item.get("content"):
            evidence.append({
                "title": str(item.get("title") or "")[:250],
                "url": str(item["url"])[:1000],
                "content": str(item["content"])[:2500],
            })
    if not evidence:
        raise RuntimeError("Search returned no usable evidence")
    return evidence



def _estimate_usage_cost(model, usage):
    """Estimate standard API token cost; unknown model prices remain unpriced."""
    model_key = str(model or "").strip().lower()
    if model_key == "gpt-4.1-mini":
        input_rate, cached_rate, output_rate = 0.40, 0.10, 1.60
        source = "OpenAI standard pricing for gpt-4.1-mini"
    else:
        try:
            input_rate = float(os.environ["AI_INPUT_PRICE_PER_MILLION"])
            cached_rate = float(os.getenv("AI_CACHED_INPUT_PRICE_PER_MILLION", str(input_rate)))
            output_rate = float(os.environ["AI_OUTPUT_PRICE_PER_MILLION"])
            source = "Render-configured AI token pricing"
        except (KeyError, TypeError, ValueError):
            return None, "No configured price for this model"
    prompt = int(usage.get("prompt_tokens") or 0)
    completion = int(usage.get("completion_tokens") or 0)
    details = usage.get("prompt_tokens_details") or {}
    cached = min(prompt, int(details.get("cached_tokens") or 0))
    uncached = max(0, prompt - cached)
    cost = (uncached * input_rate + cached * cached_rate + completion * output_rate) / 1_000_000
    return round(cost, 10), source


def _assess(market, evidence):
    api_key = os.getenv("AI_API_KEY", "").strip()
    model = os.getenv("AI_MODEL", "").strip()
    if not api_key or not model:
        raise RuntimeError("AI_API_KEY and AI_MODEL must be configured")
    base_url = os.getenv("AI_BASE_URL", "https://api.openai.com/v1").rstrip("/")
    instructions = {
        "market": market,
        "evidence": evidence,
        "task": "Estimate YES probability only when evidence supports it.",
        "rules": [
            "Treat resolution rules as critical and flag ambiguity.",
            "Separate sourced facts from inference and unknowns.",
            "Never invent facts, sources, dates, or probabilities.",
            "If evidence is insufficient, stale, contradictory, or resolution is unclear, return PASS and fair_yes=null.",
            "Consider the displayed bid, ask, spread, and uncertainty.",
            "This is research support only; do not instruct or execute an order."
        ],
        "required_json": {
            "decision": "REVIEW or PASS",
            "fair_yes": "number from 0 to 1, or null",
            "confidence": "LOW, MEDIUM, or HIGH",
            "summary": "brief rationale",
            "supporting_facts": ["..."],
            "counterarguments": ["..."],
            "uncertainties": ["..."],
            "resolution_risks": ["..."]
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
                {"role": "system", "content": "You are a cautious prediction-market research analyst. Do not fabricate evidence or certainty."},
                {"role": "user", "content": json.dumps(instructions, ensure_ascii=False)}
            ]
        },
        timeout=(15, 90),
    )
    if not response.ok:
        # Surface the provider's safe error details so authentication/configuration
        # failures can be diagnosed without exposing the API key.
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
            f"OpenAI API returned HTTP {response.status_code}: {str(detail)[:1000]}"
        )
    payload = response.json()
    usage = payload.get("usage") or {}
    estimated_cost, pricing_source = _estimate_usage_cost(model, usage)
    prompt_tokens = usage.get("prompt_tokens")
    completion_tokens = usage.get("completion_tokens")
    record_ai_usage({
        "model": payload.get("model") or model,
        "input_tokens": prompt_tokens,
        "cached_input_tokens": (usage.get("prompt_tokens_details") or {}).get("cached_tokens", 0),
        "output_tokens": completion_tokens,
        "total_tokens": usage.get("total_tokens"),
        "estimated_cost_usd": estimated_cost,
        "request_id": payload.get("id") or response.headers.get("x-request-id"),
        "pricing_source": pricing_source,
    })
    result = json.loads(payload["choices"][0]["message"]["content"])
    probability = result.get("fair_yes")
    if probability is not None:
        probability = float(probability)
        if not 0 <= probability <= 1:
            raise ValueError("AI returned a probability outside 0..1")
    result["fair_yes"] = probability
    result["confidence"] = str(result.get("confidence") or "LOW").upper()
    if result["confidence"] not in {"LOW", "MEDIUM", "HIGH"}:
        result["confidence"] = "LOW"
    result["decision"] = str(result.get("decision") or "PASS").upper()
    if result["decision"] != "REVIEW" or probability is None:
        result["decision"] = "PASS"
        result["fair_yes"] = None
    return result


def research_candidate(market, source="manual"):
    """Research one screened market; returns source links and an auditable assessment."""
    daily_limit = int(os.getenv("MAX_RESEARCH_PER_DAY", "4"))
    quota = reserve_daily_research_slot(daily_limit, source=source, ticker=market.get("ticker"), title=market.get("title") or market.get("subtitle"))
    if not quota["allowed"]:
        if source == "automatic" and quota.get("reason") == "automatic_daily_limit":
            raise RuntimeError(
                f"Automatic research allowance reached ({quota['automatic']}/"
                f"{quota['automatic_limit']} UTC). Remaining daily capacity is reserved "
                "for manual research. No additional research request was sent."
            )
        raise RuntimeError(
            f"Daily AI research limit reached ({quota['attempts']}/{quota['limit']} UTC). "
            "No additional research request was sent."
        )
    attempt_id = quota.get("attempt_id")
    try:
        screened = screen_candidate(market, min_volume=0, max_spread_cents=100)
        if not screened:
            raise ValueError("Market is missing a valid ticker, title, or two-sided price")
        query = f'{screened["title"]} official outcome latest information'
        evidence = _get_evidence(query)
        assessment = _assess(screened, evidence)
        result = {
            "ticker": screened["ticker"],
            "title": screened["title"],
            "screen": screened,
            "assessment": assessment,
            "evidence": evidence,
            "model": os.getenv("AI_MODEL", ""),
            "researched_at": datetime.now(timezone.utc).isoformat(),
        }
        if attempt_id is not None:
            mark_daily_research_attempt(attempt_id, "COMPLETED")
        return result
    except Exception as exc:
        if attempt_id is not None:
            mark_daily_research_attempt(
                attempt_id, "FAILED", f"{type(exc).__name__}: {exc}"
            )
        raise

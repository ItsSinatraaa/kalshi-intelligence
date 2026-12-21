"""Single-flight background collector with persistent snapshots and bounded backoff."""
import logging
import random
import threading
import time
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime

from .kalshi import KalshiClient
from .storage import (
    save_market_snapshot,
    save_collector_status,
    get_collector_status,
    log_scan,
    get_series_categories_snapshot,
    save_series_categories,
)
from .config import KALSHI_ENV

logger = logging.getLogger(__name__)
COLLECT_INTERVAL = 900  # normal scan cadence: 15 minutes
# Bounded delays for repeated failures. The first retry is quick; continued failures
# progressively slow down to avoid hammering Kalshi or a shared outbound IP.
BACKOFF_SECONDS = (30, 60, 120, 300, 600, 900)
CATEGORY_CACHE_SECONDS = 24 * 60 * 60
_lock = threading.Lock()
_collect_lock = threading.Lock()
_started = False
_force_event = threading.Event()


def _retry_seconds(exc, failure_count):
    """Honor Retry-After when present; otherwise use bounded exponential backoff."""
    response = getattr(exc, "response", None)
    headers = getattr(response, "headers", {}) or {}
    value = headers.get("Retry-After")
    if value:
        try:
            return max(5, min(3600, int(value)))
        except (TypeError, ValueError):
            try:
                retry_at = parsedate_to_datetime(value)
                seconds = (retry_at - datetime.now(timezone.utc)).total_seconds()
                return max(5, min(3600, int(seconds)))
            except Exception:
                logger.warning("Could not parse Retry-After header; using exponential backoff.")
    index = max(0, min(int(failure_count) - 1, len(BACKOFF_SECONDS) - 1))
    # Small positive jitter avoids synchronized retries without extending waits much.
    return BACKOFF_SECONDS[index] + random.randint(0, 5)


def _categories_are_stale(saved_at):
    if not saved_at:
        return True
    try:
        saved = datetime.fromisoformat(saved_at.replace("Z", "+00:00"))
        return (datetime.now(timezone.utc) - saved).total_seconds() >= CATEGORY_CACHE_SECONDS
    except (TypeError, ValueError):
        return True


def _category_map_is_suspicious(mapping):
    """Detect legacy/incomplete caches such as the old Exotics-only map."""
    if not mapping or len(mapping) < 100:
        return True
    distinct = {str(value).strip().casefold() for value in mapping.values() if value}
    return len(distinct) < 3


def _series_for_market(market, categories):
    # Prefer explicit series metadata when present. Otherwise find the longest
    # known series ticker that prefixes the event/market ticker. This avoids
    # assuming that splitting at the first hyphen always identifies the series.
    explicit = market.get("series_ticker")
    if explicit and explicit in categories:
        return explicit
    candidates = [market.get("event_ticker"), market.get("ticker")]
    matches = []
    for value in candidates:
        if not value:
            continue
        for series in categories:
            if value == series or value.startswith(series + "-"):
                matches.append(series)
    return max(matches, key=len) if matches else None


def _apply_categories(markets, categories):
    matched = 0
    for market in markets:
        # If Kalshi supplies a category directly, preserve it. Otherwise join
        # using the series catalog and the longest valid ticker prefix.
        direct = market.get("category")
        if direct and str(direct).strip() and str(direct).strip().casefold() != "uncategorized":
            matched += 1
            continue
        series = _series_for_market(market, categories)
        category = categories.get(series) if series else None
        if category:
            market["category"] = category
            matched += 1
        else:
            market["category"] = "Uncategorized"
    logger.info("Category mapping matched %s/%s markets (%s series available)", matched, len(markets), len(categories))
    return markets


def _collect_once():
    """Make one market-list request; category refresh is isolated and cached."""
    if not _collect_lock.acquire(blocking=False):
        logger.info("Collector skipped: another collection is already running.")
        return 30

    client = None
    try:
        previous = get_collector_status() or {}
        failure_count = int(previous.get("failure_count") or 0)
        started = datetime.now(timezone.utc).isoformat()
        save_collector_status({
            "state": "collecting",
            "checked": started,
            "message": "Requesting one small market snapshot.",
            "failure_count": failure_count,
            "cooldown_until": 0,
        })

        client = KalshiClient()
        markets = client.get_open_markets(max_pages=1)

        categories_saved_at, cached_categories = get_series_categories_snapshot()
        category_note = ""
        # Force a refresh when the persisted map is obviously incomplete. This
        # invalidates the old Exotics-only cache rather than trusting it for 24h.
        if _categories_are_stale(categories_saved_at) or _category_map_is_suspicious(cached_categories):
            try:
                fresh_categories = client.get_series_categories()
                if _category_map_is_suspicious(fresh_categories):
                    raise ValueError(f"Series catalog appears incomplete: {len(fresh_categories)} series")
                save_series_categories(fresh_categories)
                cached_categories = fresh_categories
            except Exception as category_exc:
                # A category lookup must never discard a successfully fetched market page.
                category_note = f" Category refresh unavailable ({type(category_exc).__name__}); using cached labels."
                # Throttle a repeatedly failing category lookup too; keep the last known
                # mapping and wait until the next daily refresh window before retrying.
                save_series_categories(cached_categories)
                logger.warning("Series-category refresh failed; keeping market snapshot: %s", category_exc)

        markets = _apply_categories(markets, cached_categories)
        matched_categories = sum(1 for m in markets if m.get("category") and m.get("category") != "Uncategorized")
        category_total = len({m.get("category") for m in markets if m.get("category") and m.get("category") != "Uncategorized"})
        save_market_snapshot(markets)
        log_scan(len(markets), KALSHI_ENV)
        message = (f"Saved {len(markets)} open markets; category match {matched_categories}/{len(markets)} "
                   f"across {category_total} categories ({len(cached_categories)} series catalog entries)." + category_note)
        save_collector_status({
            "state": "ok",
            "checked": datetime.now(timezone.utc).isoformat(),
            "message": message,
            "failure_count": 0,
            "cooldown_until": 0,
        })
        logger.info(message)
        return COLLECT_INTERVAL

    except Exception as exc:
        previous = get_collector_status() or {}
        failure_count = min(int(previous.get("failure_count") or 0) + 1, len(BACKOFF_SECONDS))
        status_code = getattr(getattr(exc, "response", None), "status_code", None)
        is_429 = status_code == 429 or "HTTP 429" in str(exc) or "429 Client Error" in str(exc)
        delay = _retry_seconds(exc, failure_count)
        if is_429:
            state = "rate_limited"
            message = f"Kalshi rate limited this connection (HTTP 429). Retrying in about {delay} seconds; repeated failures back off up to 15 minutes."
        else:
            state = "error"
            message = f"Market collection failed ({type(exc).__name__}). Retrying in about {delay} seconds."
        save_collector_status({
            "state": state,
            "checked": datetime.now(timezone.utc).isoformat(),
            "message": message,
            "failure_count": failure_count,
            "cooldown_until": time.time() + delay,
        })
        logger.warning("%s Detail: %s", message, exc)
        return delay

    finally:
        if client is not None:
            client.close()
        _collect_lock.release()


def _worker():
    next_wait = 0
    while True:
        if next_wait > 0:
            _force_event.wait(next_wait)
            _force_event.clear()
        status = get_collector_status() or {}
        cooldown_until = float(status.get("cooldown_until") or 0)
        if time.time() < cooldown_until:
            next_wait = max(1, cooldown_until - time.time())
            continue
        next_wait = _collect_once()


def start_collector():
    global _started
    with _lock:
        if _started:
            return
        # Migrate old persisted one-hour cooldowns from the previous build into the
        # new policy. One controlled retry is queued 30 seconds after deployment.
        status = get_collector_status() or {}
        cooldown_until = float(status.get("cooldown_until") or 0)
        remaining = cooldown_until - time.time()
        if status.get("state") == "rate_limited" and remaining > 300:
            save_collector_status({
                **status,
                "message": "Updated retry policy: next controlled retry in about 30 seconds.",
                "failure_count": 0,
                "cooldown_until": time.time() + 30,
            })
            logger.info("Converted legacy long cooldown to the updated bounded retry policy.")
        thread = threading.Thread(target=_worker, name="kalshi-market-collector", daemon=True)
        thread.start()
        _started = True


def request_refresh():
    status = get_collector_status() or {}
    cooldown_until = float(status.get("cooldown_until") or 0)
    if cooldown_until > time.time():
        seconds = int(cooldown_until - time.time())
        return False, f"Refresh is paused for about {seconds} more seconds to respect the retry schedule."
    if status.get("state") == "collecting":
        return False, "A market refresh is already running."
    _force_event.set()
    return True, "A refresh has been queued."

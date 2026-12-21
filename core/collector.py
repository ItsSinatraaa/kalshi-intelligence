"""Single-flight collector: ordinary categories every 15m, Exotics/MVE hourly."""
import logging
import random
import threading
import time
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime

from .kalshi import KalshiClient
from .storage import (
    save_market_snapshot,
    get_market_snapshot,
    save_multivariate_market_snapshot,
    get_multivariate_market_snapshot,
    mark_multivariate_attempt,
    save_collector_status,
    get_collector_status,
    log_scan,
    get_series_categories_snapshot,
    save_series_categories,
)
from .config import KALSHI_ENV

logger = logging.getLogger(__name__)
COLLECT_INTERVAL = 900                 # ordinary market scan every 15 minutes
MVE_REFRESH_SECONDS = 60 * 60         # Exotics feed refreshed once per hour
CATEGORY_CACHE_SECONDS = 24 * 60 * 60 # series catalog refreshed daily
CATEGORY_RETRY_SECONDS = 6 * 60 * 60 # don't hammer /series if it is rate-limited
BACKOFF_SECONDS = (60, 180, 300, 600, 900, 1800)
_lock = threading.Lock()
_collect_lock = threading.Lock()
_started = False
_force_event = threading.Event()
_last_category_attempt = 0.0


def _retry_seconds(exc, failure_count):
    """Honor Retry-After; otherwise use conservative bounded backoff."""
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
    return BACKOFF_SECONDS[index] + random.randint(0, 10)


def _age_seconds(saved_at):
    if not saved_at:
        return None
    try:
        saved = datetime.fromisoformat(str(saved_at).replace("Z", "+00:00"))
        return max(0.0, (datetime.now(timezone.utc) - saved).total_seconds())
    except (TypeError, ValueError):
        return None


def _categories_are_stale(saved_at):
    age = _age_seconds(saved_at)
    return age is None or age >= CATEGORY_CACHE_SECONDS


def _category_map_is_suspicious(mapping):
    """Detect absent/legacy partial catalogs such as an Exotics-only mapping."""
    if not mapping or len(mapping) < 100:
        return True
    distinct = {str(value).strip().casefold() for value in mapping.values() if value}
    return len(distinct) < 3


def _series_for_market(market, categories):
    explicit = market.get("series_ticker")
    if explicit and explicit in categories:
        return explicit
    candidates = [market.get("event_ticker"), market.get("ticker")]
    # Series tickers can contain hyphens, so use the longest known prefix rather
    # than blindly splitting the event ticker at its first hyphen.
    for value in candidates:
        if not value:
            continue
        matches = [series for series in categories if value == series or value.startswith(series + "-")]
        if matches:
            return max(matches, key=len)
    return None


def _apply_categories(markets, categories):
    matched = 0
    for market in markets:
        direct = market.get("category")
        if direct and str(direct).strip() and str(direct).strip().casefold() != "uncategorized":
            market["category"] = str(direct).strip()
            matched += 1
            continue
        series = _series_for_market(market, categories)
        category = categories.get(series) if series else None
        if category:
            market["category"] = category
            matched += 1
        else:
            market["category"] = "Uncategorized"
    return markets, matched


def _merge_markets(regular, mve):
    merged = {}
    for market in regular:
        ticker = market.get("ticker")
        if ticker:
            merged[ticker] = market
    for market in mve:
        ticker = market.get("ticker")
        if ticker:
            merged[ticker] = market
    return list(merged.values())


def _collect_once():
    """Collect regular and Exotics feeds independently; one failure never hides the other."""
    global _last_category_attempt
    if not _collect_lock.acquire(blocking=False):
        logger.info("Collector skipped: another collection is already running.")
        return 30

    client = None
    try:
        previous = get_collector_status() or {}
        failure_count = int(previous.get("failure_count") or 0)
        started = datetime.now(timezone.utc).isoformat()
        save_collector_status({
            "state": "collecting", "checked": started,
            "message": "Collecting regular and Exotics feeds independently.",
            "failure_count": failure_count, "cooldown_until": 0,
        })
        client = KalshiClient()
        notes = []
        errors = []
        regular_markets = None
        fresh_mve = None

        # Each feed has its own exception boundary. A 429 on /markets must not
        # prevent an attempt to refresh /events/multivariate, or erase its cache.
        try:
            regular_markets = client.get_open_markets(max_pages=1)
            save_market_snapshot(regular_markets)
            logger.info("Regular feed saved: %s markets", len(regular_markets))
        except Exception as exc:
            errors.append(exc)
            notes.append(f"Regular feed unavailable ({type(exc).__name__}); retained its last snapshot.")
            logger.warning("Regular market feed failed: %s", exc)

        categories_saved_at, cached_categories = get_series_categories_snapshot()
        should_refresh_categories = (
            _categories_are_stale(categories_saved_at)
            or _category_map_is_suspicious(cached_categories)
        ) and (_last_category_attempt == 0.0 or time.monotonic() - _last_category_attempt >= CATEGORY_RETRY_SECONDS)
        if should_refresh_categories:
            _last_category_attempt = time.monotonic()
            try:
                fresh_categories = client.get_series_categories()
                if _category_map_is_suspicious(fresh_categories):
                    raise ValueError(f"Series catalog is incomplete: {len(fresh_categories)} series")
                save_series_categories(fresh_categories)
                cached_categories = fresh_categories
                logger.info("Series catalog refreshed: %s series / %s categories",
                            len(cached_categories), len(set(cached_categories.values())))
            except Exception as exc:
                notes.append(f"Series-category refresh unavailable ({type(exc).__name__}); retained previous categories.")
                logger.warning("Series-category refresh failed: %s", exc)
                if getattr(getattr(exc, "response", None), "status_code", None) == 429:
                    errors.append(exc)

        mve_saved_at, mve_attempted_at, cached_mve = get_multivariate_market_snapshot()
        mve_age = _age_seconds(mve_saved_at)
        attempt_age = _age_seconds(mve_attempted_at)
        mve_due = mve_age is None or mve_age >= MVE_REFRESH_SECONDS
        retry_blocked = attempt_age is not None and attempt_age < MVE_REFRESH_SECONDS and mve_age is None
        if mve_due and not retry_blocked:
            mark_multivariate_attempt()
            try:
                fresh_mve = client.get_open_multivariate_markets(max_pages=1)
                save_multivariate_market_snapshot(fresh_mve)
                cached_mve = fresh_mve
                mve_age = 0
                logger.info("Exotics feed saved: %s markets", len(cached_mve))
            except Exception as exc:
                errors.append(exc)
                notes.append(f"Exotics feed unavailable ({type(exc).__name__}); retained its last successful snapshot.")
                logger.warning("Exotics feed failed independently: %s", exc)

        # Rebuild the combined display snapshot from fresh data where available,
        # otherwise use the independently persisted previous feed snapshots.
        if regular_markets is None:
            _, regular_markets = get_market_snapshot()
        markets = _merge_markets(regular_markets or [], cached_mve or [])
        markets, category_matches = _apply_categories(markets, cached_categories)
        save_market_snapshot(markets)
        log_scan(len(markets), KALSHI_ENV)

        if errors:
            # Respect server Retry-After if present; otherwise bounded backoff.
            next_failure = min(failure_count + 1, len(BACKOFF_SECONDS))
            delay = max(_retry_seconds(exc, next_failure) for exc in errors)
            has_429 = any(getattr(getattr(exc, "response", None), "status_code", None) == 429
                          or "429" in str(exc) for exc in errors)
            state = "rate_limited" if has_429 else "partial"
            message = (f"Saved {len(markets)} combined markets; one or more feeds are unavailable. "
                       + " ".join(notes) + f" Next retry in about {delay} seconds.")
            save_collector_status({
                "state": state, "checked": datetime.now(timezone.utc).isoformat(),
                "message": message, "failure_count": next_failure,
                "cooldown_until": time.time() + delay,
            })
            logger.warning(message)
            return delay

        message = (f"Saved {len(markets)} open markets: {len(regular_markets or [])} regular + "
                   f"{len(cached_mve or [])} Exotics/MVE cached; {category_matches}/{len(markets)} category matches.")
        if notes:
            message += " " + " ".join(notes)
        save_collector_status({
            "state": "partial" if notes else "ok",
            "checked": datetime.now(timezone.utc).isoformat(),
            "message": message, "failure_count": 0, "cooldown_until": 0,
        })
        logger.info(message)
        return COLLECT_INTERVAL

    except Exception as exc:
        previous = get_collector_status() or {}
        failure_count = min(int(previous.get("failure_count") or 0) + 1, len(BACKOFF_SECONDS))
        delay = _retry_seconds(exc, failure_count)
        is_429 = getattr(getattr(exc, "response", None), "status_code", None) == 429 or "429" in str(exc)
        state = "rate_limited" if is_429 else "error"
        message = f"Market collection failed ({type(exc).__name__}); retrying in about {delay} seconds."
        save_collector_status({
            "state": state, "checked": datetime.now(timezone.utc).isoformat(),
            "message": message, "failure_count": failure_count,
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
        # Convert the old arbitrary one-hour pause into a single conservative
        # retry under the new explicit backoff policy; preserve Retry-After if shorter.
        status = get_collector_status() or {}
        cooldown_until = float(status.get("cooldown_until") or 0)
        remaining = cooldown_until - time.time()
        if status.get("state") == "rate_limited" and remaining > 1800:
            save_collector_status({
                **status,
                "message": "Updated collector policy: one controlled retry will occur after 60 seconds.",
                "failure_count": 0,
                "cooldown_until": time.time() + 60,
            })
            logger.info("Migrated legacy long cooldown to controlled retry policy.")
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

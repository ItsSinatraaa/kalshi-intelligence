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
MVE_REFRESH_SECONDS = 60 * 60         # Populated Exotics feed refreshed hourly
MVE_EMPTY_RETRY_SECONDS = 5 * 60      # Empty/failed Exotics feed retries independently
CATEGORY_CACHE_SECONDS = 24 * 60 * 60 # series catalog refreshed daily
CATEGORY_RETRY_SECONDS = 6 * 60 * 60 # don't hammer /series if it is rate-limited
BACKOFF_SECONDS = (30, 60, 120, 300, 600, 900)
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


def _mve_refresh_due(saved_at, attempted_at, markets):
    """Refresh populated Exotics hourly; retry empty/failed feeds after five minutes."""
    attempt_age = _age_seconds(attempted_at)
    if attempt_age is not None and attempt_age < MVE_EMPTY_RETRY_SECONDS:
        return False
    if not markets:
        return True
    saved_age = _age_seconds(saved_at)
    return saved_age is None or saved_age >= MVE_REFRESH_SECONDS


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
    """Collect regular and Exotics feeds independently so either can survive a 429."""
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
            "state": "collecting",
            "checked": started,
            "message": "Refreshing regular markets and checking the independent Exotics feed.",
            "failure_count": failure_count,
            "cooldown_until": 0,
        })
        client = KalshiClient()
        notes = []
        regular_error = None
        regular_markets = None

        # Feed 1: ordinary markets. A failure here must not skip Exotics.
        try:
            regular_markets = client.get_open_markets(max_pages=1)
        except Exception as exc:
            regular_error = exc
            notes.append(f"Regular market feed unavailable ({type(exc).__name__}); retained its last snapshot.")
            logger.warning("Regular market refresh failed; Exotics will still be checked: %s", exc)

        # Refresh category metadata only when the regular feed succeeded.
        categories_saved_at, cached_categories = get_series_categories_snapshot()
        if regular_markets is not None:
            should_refresh_categories = (
                _categories_are_stale(categories_saved_at)
                or _category_map_is_suspicious(cached_categories)
            ) and (
                _last_category_attempt == 0.0
                or time.monotonic() - _last_category_attempt >= CATEGORY_RETRY_SECONDS
            )
            if should_refresh_categories:
                _last_category_attempt = time.monotonic()
                try:
                    fresh_categories = client.get_series_categories()
                    if _category_map_is_suspicious(fresh_categories):
                        raise ValueError(
                            f"Series catalog is incomplete: {len(fresh_categories)} series, "
                            f"{len(set(fresh_categories.values()))} categories"
                        )
                    save_series_categories(fresh_categories)
                    cached_categories = fresh_categories
                    logger.info("Series catalog refreshed: %s series / %s categories",
                                len(cached_categories), len(set(cached_categories.values())))
                except Exception as category_exc:
                    notes.append(
                        f"Series-category refresh unavailable ({type(category_exc).__name__}); "
                        "kept the previous category map."
                    )
                    logger.warning("Series-category refresh failed; retaining prior cache: %s", category_exc)

        # Feed 2: Exotics/MVE. This block always runs, even when /markets is 429.
        mve_saved_at, mve_attempted_at, cached_mve = get_multivariate_market_snapshot()
        mve_age = _age_seconds(mve_saved_at)
        # Old empty snapshots may have been created by the previous status filter,
        # which incorrectly discarded tradable MVE markets reported as "active".
        mve_due = _mve_refresh_due(mve_saved_at, mve_attempted_at, cached_mve)
        if mve_due:
            mark_multivariate_attempt()
            try:
                fresh_mve = client.get_open_multivariate_markets(max_pages=1)
                save_multivariate_market_snapshot(fresh_mve)
                cached_mve = fresh_mve
                mve_saved_at = datetime.now(timezone.utc).isoformat()
                mve_age = 0
                logger.info("Exotics/MVE snapshot refreshed independently: %s open markets", len(cached_mve))
            except Exception as mve_exc:
                notes.append(
                    f"Exotics refresh unavailable ({type(mve_exc).__name__}); "
                    "retained the last successful Exotics snapshot."
                )
                logger.warning("Exotics/MVE refresh failed independently: %s", mve_exc)

        # Only update the regular snapshot timestamp when the regular feed itself
        # succeeded. The UI reads the MVE snapshot separately.
        if regular_markets is not None:
            markets, category_matches = _apply_categories(regular_markets, cached_categories)
            save_market_snapshot(markets)
            log_scan(len(markets), KALSHI_ENV)
            logger.info("Saved %s regular open markets; category matches %s/%s.",
                        len(markets), category_matches, len(markets))

        if regular_error is not None:
            previous_status = get_collector_status() or {}
            next_failure = min(int(previous_status.get("failure_count") or failure_count) + 1,
                               len(BACKOFF_SECONDS))
            status_code = getattr(getattr(regular_error, "response", None), "status_code", None)
            is_429 = status_code == 429 or "HTTP 429" in str(regular_error) or "429 Client Error" in str(regular_error)
            delay = _retry_seconds(regular_error, next_failure)
            message = (
                f"Regular Kalshi feed rate-limited (HTTP 429); retrying in about {delay} seconds."
                if is_429 else
                f"Regular market feed failed ({type(regular_error).__name__}); retrying in about {delay} seconds."
            )
            if cached_mve:
                message += f" Exotics feed independently has {len(cached_mve)} saved markets."
            if notes:
                message += " " + " ".join(notes)
            save_collector_status({
                "state": "rate_limited" if is_429 else "partial",
                "checked": datetime.now(timezone.utc).isoformat(),
                "message": message,
                "failure_count": next_failure,
                "cooldown_until": time.time() + delay,
            })
            logger.warning(message)
            return delay

        mve_age_minutes = int(mve_age / 60) if mve_age is not None else None
        message = (
            f"Regular feed saved {len(regular_markets)} markets; Exotics/MVE cache has "
            f"{len(cached_mve)} markets ({mve_age_minutes if mve_age_minutes is not None else 'not yet available'} minutes old)."
        )
        if notes:
            message += " " + " ".join(notes)
        save_collector_status({
            "state": "partial" if notes else "ok",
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
        state = "rate_limited" if is_429 else "error"
        message = (
            f"Kalshi rate limit active (HTTP 429). Retrying in about {delay} seconds."
            if is_429 else
            f"Market collection failed ({type(exc).__name__}). Retrying in about {delay} seconds."
        )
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

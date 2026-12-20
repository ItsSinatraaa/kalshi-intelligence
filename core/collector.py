"""Single-process background collector with persistent snapshots and 429 cooldown."""
import logging
import threading
import time
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from .kalshi import KalshiClient
from .storage import save_market_snapshot, save_collector_status, get_collector_status, log_scan
from .config import KALSHI_ENV

logger = logging.getLogger(__name__)
COLLECT_INTERVAL = 900          # one scheduled scan every 15 minutes
DEFAULT_429_COOLDOWN = 3600     # do not hammer either Kalshi host after a 429
_lock = threading.Lock()
_started = False
_force_event = threading.Event()


def _retry_seconds(exc):
    response = getattr(exc, "response", None)
    value = response.headers.get("Retry-After") if response is not None else None
    if not value:
        return DEFAULT_429_COOLDOWN
    try:
        return max(60, min(6 * 3600, int(value)))
    except ValueError:
        try:
            dt = parsedate_to_datetime(value)
            return max(60, min(6 * 3600, int((dt - datetime.now(timezone.utc)).total_seconds())))
        except Exception:
            return DEFAULT_429_COOLDOWN


def _collect_once():
    started = datetime.now(timezone.utc).isoformat()
    save_collector_status({"state": "collecting", "checked": started, "message": "Requesting one small market snapshot."})
    try:
        markets = KalshiClient().get_open_markets(max_pages=1)
        save_market_snapshot(markets)
        log_scan(len(markets), KALSHI_ENV)
        save_collector_status({"state": "ok", "checked": datetime.now(timezone.utc).isoformat(),
                               "message": f"Saved {len(markets)} open markets."})
        logger.info("Saved %s markets", len(markets))
        return COLLECT_INTERVAL
    except Exception as exc:
        is_429 = getattr(getattr(exc, "response", None), "status_code", None) == 429 or "429" in str(exc)
        delay = _retry_seconds(exc) if is_429 else min(900, 300)
        message = f"Rate limited. Collector paused for about {delay // 60} minutes." if is_429 else f"Collection failed: {type(exc).__name__}: {exc}"
        save_collector_status({"state": "rate_limited" if is_429 else "error",
                               "checked": datetime.now(timezone.utc).isoformat(), "message": message,
                               "cooldown_until": time.time() + delay})
        logger.warning(message)
        return delay


def _worker():
    next_wait = 0
    while True:
        if next_wait > 0:
            _force_event.wait(next_wait)
            _force_event.clear()
        status = get_collector_status() or {}
        cooldown_until = status.get("cooldown_until") or 0
        if time.time() < cooldown_until:
            next_wait = cooldown_until - time.time()
            continue
        next_wait = _collect_once()


def start_collector():
    global _started
    with _lock:
        if _started:
            return
        thread = threading.Thread(target=_worker, name="kalshi-market-collector", daemon=True)
        thread.start()
        _started = True


def request_refresh():
    status = get_collector_status() or {}
    if status.get("state") == "rate_limited" and (status.get("cooldown_until") or 0) > time.time():
        return False, "Refresh is blocked during the Kalshi rate-limit cooldown."
    _force_event.set()
    return True, "A refresh has been queued."

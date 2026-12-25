"""Read-only S&P 500 and Nasdaq-100 scanner using Alpaca market data."""
import logging
from io import StringIO
import os
import threading
import time
from datetime import datetime, timezone

import pandas as pd
import requests

from .storage import save_stock_snapshot, get_stock_snapshot

logger = logging.getLogger(__name__)
_lock = threading.Lock()
_started = False
_universe_cache = None
_universe_cached_at = 0.0
_universe_cache_lock = threading.Lock()
SCAN_INTERVAL_SECONDS = 60
UNIVERSE_REFRESH_SECONDS = 24 * 60 * 60
ALPACA_DATA_URL = "https://data.alpaca.markets/v2"


def _headers():
    key = os.getenv("ALPACA_API_KEY", "").strip()
    secret = os.getenv("ALPACA_API_SECRET", "").strip()
    if not key or not secret:
        raise RuntimeError("Add ALPACA_API_KEY and ALPACA_API_SECRET in Render to enable stock scanning.")
    return {"APCA-API-KEY-ID": key, "APCA-API-SECRET-KEY": secret}


def _symbols_from_wikipedia(url, preferred_column):
    response = requests.get(url, timeout=20, headers={"User-Agent": "KalshiIntelligence/1.0"})
    response.raise_for_status()
    tables = pd.read_html(StringIO(response.text))
    preferred = preferred_column.casefold()
    aliases = {"symbol", "ticker", "nasdaq symbol", "stock symbol"}
    candidates = []
    for table in tables:
        for column_index, column in enumerate(table.columns):
            header = " ".join(str(part) for part in column) if isinstance(column, tuple) else str(column)
            normalized = " ".join(header.casefold().replace("_", " ").split())
            # Positional access avoids ambiguous or duplicate Wikipedia labels.
            series = table.iloc[:, column_index]
            # Convert individual cells; Wikipedia tables can contain mixed scalar/object columns.
            cell_values = series.tolist() if hasattr(series, "tolist") else [series]
            raw_values = [
                str(value).strip().replace(".", "-")
                for value in cell_values if value is not None
            ]
            # A constituent ticker is a short, plain symbol. Score columns by
            # how many values match that shape; this survives Wikipedia header
            # changes and multi-row headers.
            symbols = [
                value for value in raw_values
                if value and value.casefold() not in {"nan", "none"}
                and value.replace("-", "").replace(".", "").isalnum()
                and len(value) <= 12
                and any(ch.isalpha() for ch in value)
            ]
            header_match = preferred in normalized or any(alias in normalized for alias in aliases)
            score = len(symbols) if header_match else len(symbols) - 1000
            if len(symbols) >= 90:
                candidates.append((score, symbols, header))
    if candidates:
        candidates.sort(key=lambda item: item[0], reverse=True)
        return candidates[0][1]
    raise RuntimeError(
        f"Could not identify constituent symbols from {url}; "
        f"table headers: {[list(map(str, t.columns)) for t in tables[:12]]}"
    )

def get_stock_universe():
    """Fetch and cache current index constituents for up to 24 hours."""
    global _universe_cache, _universe_cached_at
    now = time.monotonic()
    with _universe_cache_lock:
        if _universe_cache is not None and now - _universe_cached_at < UNIVERSE_REFRESH_SECONDS:
            return _universe_cache.copy()
        sp500_url = "https://en.wikipedia.org/wiki/List_of_S%26P_500_companies"
    nasdaq_url = "https://en.wikipedia.org/wiki/Nasdaq-100"
    sp500 = _symbols_from_wikipedia(sp500_url, "Symbol")
    nasdaq = _symbols_from_wikipedia(nasdaq_url, "Ticker")
    memberships = {}
    for symbol in sp500:
        memberships.setdefault(symbol, set()).add("S&P 500")
    for symbol in nasdaq:
        memberships.setdefault(symbol, set()).add("Nasdaq 100")
    _universe_cache = {symbol: sorted(groups) for symbol, groups in memberships.items()}
    _universe_cached_at = time.monotonic()
    return _universe_cache.copy()


def scan_once():
    """Fetch a batched read-only IEX snapshot and persist normalized rows."""
    headers = _headers()
    universe = get_stock_universe()
    symbols = list(universe)
    rows = []
    for offset in range(0, len(symbols), 200):
        batch = symbols[offset:offset + 200]
        response = requests.get(
            f"{ALPACA_DATA_URL}/stocks/snapshots",
            headers=headers,
            params={"symbols": ",".join(batch), "feed": "iex"},
            timeout=25,
        )
        response.raise_for_status()
        snapshots = response.json()
        for symbol, snap in snapshots.items():
            latest = snap.get("latestTrade") or {}
            daily = snap.get("dailyBar") or {}
            previous = snap.get("prevDailyBar") or {}
            price = latest.get("p") or daily.get("c")
            previous_close = previous.get("c")
            if price is None:
                continue
            change_pct = ((float(price) / float(previous_close)) - 1) * 100 if previous_close else None
            volume = int(daily.get("v") or 0)
            previous_volume = int(previous.get("v") or 0)
            volume_ratio = volume / previous_volume if previous_volume else None
            rows.append({
                "symbol": symbol,
                "indices": ", ".join(universe.get(symbol, [])),
                "price": float(price),
                "change_pct": change_pct,
                "volume": volume,
                "volume_ratio": volume_ratio,
                "high": daily.get("h"),
                "low": daily.get("l"),
                "timestamp": latest.get("t") or daily.get("t"),
                "scanned_at": datetime.now(timezone.utc).isoformat(),
                "feed": "IEX",
            })
    save_stock_snapshot(rows)
    return {"symbols": len(universe), "received": len(rows), "scanned_at": datetime.now(timezone.utc).isoformat()}


def _worker():
    while True:
        try:
            result = scan_once()
            logger.info("Stock scan complete: %s", result)
        except Exception as exc:
            logger.warning("Stock scan unavailable: %s", exc)
        time.sleep(SCAN_INTERVAL_SECONDS)


def start_stock_scanner():
    global _started
    with _lock:
        if _started:
            return
        thread = threading.Thread(target=_worker, name="stock-market-scanner", daemon=True)
        thread.start()
        _started = True

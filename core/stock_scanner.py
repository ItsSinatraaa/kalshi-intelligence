"""Read-only stock scanner using SPY/QQQ holdings as index proxies and Alpaca prices."""
import logging
from io import BytesIO
import os
import re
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

SPY_HOLDINGS_URL = (
    "https://www.ssga.com/library-content/products/fund-data/etfs/us/"
    "holdings-daily-us-en-spy.xlsx"
)
QQQ_HOLDINGS_URL = (
    "https://www.invesco.com/us/en/financial-products/etfs/"
    "invesco-qqq-trust-series-1.html"
)
TICKER_PATTERN = re.compile(r"^[A-Z][A-Z0-9.-]{0,9}$")
NON_EQUITY_TICKERS = {"USD", "CASH", "OTHER", "N/A", "NA", "--", "-"}


def _headers():
    key = os.getenv("ALPACA_API_KEY", "").strip()
    secret = os.getenv("ALPACA_API_SECRET", "").strip()
    if not key or not secret:
        raise RuntimeError("Add ALPACA_API_KEY and ALPACA_API_SECRET in Render to enable stock scanning.")
    return {"APCA-API-KEY-ID": key, "APCA-API-SECRET-KEY": secret}


def _normalize_ticker(value):
    if value is None or pd.isna(value):
        return None
    ticker = str(value).strip().upper()
    if ticker in NON_EQUITY_TICKERS or not TICKER_PATTERN.fullmatch(ticker):
        return None
    return ticker


def _download_spy_tickers():
    """Read the ticker column from State Street's official daily SPY XLSX."""
    response = requests.get(
        SPY_HOLDINGS_URL, timeout=30,
        headers={"User-Agent": "KalshiIntelligence/1.0", "Referer": "https://www.ssga.com/"},
    )
    response.raise_for_status()
    workbook = pd.read_excel(BytesIO(response.content), header=None, engine="openpyxl")
    header_row = None
    ticker_col = None
    for row_idx in range(min(len(workbook), 30)):
        for col_idx, value in enumerate(workbook.iloc[row_idx].tolist()):
            label = str(value).strip().casefold()
            if label in {"ticker", "symbol"}:
                header_row, ticker_col = row_idx, col_idx
                break
        if ticker_col is not None:
            break
    if ticker_col is None:
        raise RuntimeError("SPY holdings workbook did not contain a Ticker or Symbol column.")
    tickers = []
    for value in workbook.iloc[header_row + 1:, ticker_col].tolist():
        ticker = _normalize_ticker(value)
        if ticker:
            tickers.append(ticker)
    tickers = sorted(set(tickers))
    if len(tickers) < 450:
        raise RuntimeError(f"SPY holdings download returned only {len(tickers)} valid stock tickers.")
    return tickers


def _download_qqq_tickers():
    """Read QQQ common-stock tickers; try Invesco's CUSIP and ticker routes."""
    endpoints = [
        (
            "https://dng-api.invesco.com/cache/v1/accounts/en_US/"
            "shareclasses/46090E103/holdings/fund",
            {"idType": "cusip", "productType": "ETF"},
        ),
        (
            "https://dng-api.invesco.com/cache/v1/accounts/en_US/"
            "shareclasses/QQQ/holdings/fund",
            {"idType": "ticker", "productType": "ETF"},
        ),
    ]
    errors = []
    for url, params in endpoints:
        try:
            response = requests.get(
                url,
                params=params,
                timeout=30,
                headers={
                    "User-Agent": "Mozilla/5.0",
                    "Accept": "application/json, text/plain, */*",
                    "Referer": "https://www.invesco.com/",
                    "Origin": "https://www.invesco.com",
                },
            )
            response.raise_for_status()
            payload = response.json()
            holdings = payload.get("holdings") if isinstance(payload, dict) else None
            if not isinstance(holdings, list):
                raise RuntimeError("Unexpected JSON structure from Invesco.")
            tickers = []
            for holding in holdings:
                if not isinstance(holding, dict):
                    continue
                security_type = str(holding.get("securityTypeName") or "").strip().casefold()
                if security_type and security_type not in {"common stock", "common shares"}:
                    continue
                ticker = _normalize_ticker(holding.get("ticker"))
                if ticker:
                    tickers.append(ticker)
            tickers = sorted(set(tickers))
            if len(tickers) >= 90:
                return tickers
            raise RuntimeError(f"Invesco returned only {len(tickers)} common-stock tickers.")
        except Exception as exc:
            errors.append(f"{url}: {exc}")
            logger.warning("QQQ holdings source failed; trying fallback: %s", exc)
    raise RuntimeError("All Invesco QQQ holdings endpoints failed: " + " | ".join(errors))


def get_stock_universe(force_refresh=False):
    """Merge official SPY and QQQ holdings; cache validated lists for 24 hours."""
    global _universe_cache, _universe_cached_at
    with _universe_cache_lock:
        now = time.monotonic()
        if (
            not force_refresh
            and _universe_cache is not None
            and now - _universe_cached_at < UNIVERSE_REFRESH_SECONDS
        ):
            return {symbol: groups[:] for symbol, groups in _universe_cache.items()}

        # Publish a new cache only after both sources pass validation. A failed
        # refresh must not replace a previously good universe with partial data.
        spy = _download_spy_tickers()
        qqq = _download_qqq_tickers()
        memberships = {}
        for symbol in spy:
            memberships.setdefault(symbol, set()).add("SPY holdings (S&P 500 proxy)")
        for symbol in qqq:
            memberships.setdefault(symbol, set()).add("QQQ holdings (Nasdaq-100 proxy)")
        refreshed = {symbol: sorted(groups) for symbol, groups in memberships.items()}
        if len(refreshed) < 500:
            raise RuntimeError(f"Combined SPY/QQQ holdings returned only {len(refreshed)} unique tickers.")
        _universe_cache = refreshed
        _universe_cached_at = time.monotonic()
        return {symbol: groups[:] for symbol, groups in _universe_cache.items()}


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
    if not rows:
        raise RuntimeError("Alpaca returned no stock snapshots for the SPY/QQQ holdings universe.")
    save_stock_snapshot(rows)
    return {
        "symbols": len(universe),
        "received": len(rows),
        "spy_source": "State Street SPY daily holdings",
        "qqq_source": "Invesco QQQ holdings",
        "scanned_at": datetime.now(timezone.utc).isoformat(),
    }


def _worker():
    consecutive_failures = 0
    while True:
        try:
            result = scan_once()
            consecutive_failures = 0
            logger.info("Stock scan complete: %s", result)
            delay = SCAN_INTERVAL_SECONDS
        except Exception as exc:
            consecutive_failures += 1
            delay = min(60 * (2 ** min(consecutive_failures, 4)), 900)
            logger.warning("Stock scan unavailable (retry in %ss): %s", delay, exc)
        time.sleep(delay)


def start_stock_scanner():
    global _started
    with _lock:
        if _started:
            return
        thread = threading.Thread(target=_worker, name="stock-market-scanner", daemon=True)
        thread.start()
        _started = True

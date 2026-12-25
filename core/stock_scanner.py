"""Read-only stock scanner using SPY/QQQ holdings as index proxies and Alpaca prices."""
import logging
import csv
from io import BytesIO, StringIO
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
_spy_symbols_cache = None
_nasdaq_symbols_cache = None
_spy_next_refresh = 0.0
_nasdaq_next_refresh = 0.0
_universe_cache_lock = threading.Lock()
SCAN_INTERVAL_SECONDS = 60
SPY_REFRESH_SECONDS = 24 * 60 * 60
NASDAQ_REFRESH_SECONDS = 6 * 60 * 60
SOURCE_RETRY_SECONDS = 10 * 60
ALPACA_DATA_URL = "https://data.alpaca.markets/v2"

SPY_HOLDINGS_URL = (
    "https://www.ssga.com/library-content/products/fund-data/etfs/us/"
    "holdings-daily-us-en-spy.xlsx"
)
IQQ_HOLDINGS_URL = (
    "https://www.ishares.com/us/products/351653/"
    "ishares-nasdaq-100-etf/latest-holdings.csv"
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


def _download_iqq_tickers():
    """Read Nasdaq-100-tracking iShares IQQ common-stock holdings from BlackRock CSV."""
    response = requests.get(
        IQQ_HOLDINGS_URL,
        timeout=30,
        headers={
            "User-Agent": "Mozilla/5.0 (compatible; KalshiIntelligence/1.0)",
            "Accept": "text/csv,text/plain,*/*",
            "Referer": "https://www.ishares.com/",
        },
    )
    response.raise_for_status()
    parsed_rows = list(csv.reader(StringIO(response.text)))
    header_index = next(
        (
            i for i, row in enumerate(parsed_rows[:30])
            if any(cell.strip().casefold() == "ticker" for cell in row)
        ),
        None,
    )
    if header_index is None:
        raise RuntimeError("iShares IQQ holdings CSV did not contain a Ticker header.")

    headers = [cell.strip().casefold() for cell in parsed_rows[header_index]]
    ticker_index = headers.index("ticker")
    type_index = headers.index("type") if "type" in headers else None
    asset_index = headers.index("asset class") if "asset class" in headers else None
    tickers = []
    for row in parsed_rows[header_index + 1:]:
        if ticker_index >= len(row):
            continue
        if type_index is not None and type_index < len(row):
            security_type = row[type_index].strip().casefold()
            if security_type and security_type != "equity":
                continue
        if asset_index is not None and asset_index < len(row):
            asset_class = row[asset_index].strip().casefold()
            if asset_class and asset_class != "equity":
                continue
        ticker = _normalize_ticker(row[ticker_index])
        if ticker:
            tickers.append(ticker)

    tickers = sorted(set(tickers))
    if len(tickers) < 90:
        raise RuntimeError(f"iShares IQQ holdings CSV returned only {len(tickers)} equity tickers.")
    return tickers

def get_stock_universe(force_refresh=False):
    """Refresh SPY and Nasdaq sources independently; use whichever is available."""
    global _spy_symbols_cache, _nasdaq_symbols_cache
    global _spy_next_refresh, _nasdaq_next_refresh

    with _universe_cache_lock:
        now = time.monotonic()
        spy_error = None
        nasdaq_error = None

        if force_refresh or now >= _spy_next_refresh:
            try:
                _spy_symbols_cache = _download_spy_tickers()
                _spy_next_refresh = now + SPY_REFRESH_SECONDS
            except Exception as exc:
                spy_error = str(exc)
                _spy_next_refresh = now + SOURCE_RETRY_SECONDS
                logger.warning("SPY holdings source unavailable: %s", exc)

        if force_refresh or now >= _nasdaq_next_refresh:
            try:
                _nasdaq_symbols_cache = _download_iqq_tickers()
                _nasdaq_next_refresh = now + NASDAQ_REFRESH_SECONDS
            except Exception as exc:
                nasdaq_error = str(exc)
                _nasdaq_next_refresh = now + SOURCE_RETRY_SECONDS
                logger.warning("Nasdaq-100 source unavailable; continuing without it: %s", exc)

        memberships = {}
        for symbol in _spy_symbols_cache or []:
            memberships.setdefault(symbol, set()).add("SPY holdings (S&P 500 proxy)")
        for symbol in _nasdaq_symbols_cache or []:
            memberships.setdefault(symbol, set()).add("IQQ holdings (Nasdaq-100 proxy)")

        if not memberships:
            errors = "; ".join(
                item for item in [
                    f"SPY: {spy_error}" if spy_error else None,
                    f"Nasdaq 100: {nasdaq_error}" if nasdaq_error else None,
                ] if item
            )
            raise RuntimeError("No constituent source is currently available. " + errors)

        return {symbol: sorted(groups) for symbol, groups in memberships.items()}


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
    spy_count = sum("SPY holdings (S&P 500 proxy)" in groups for groups in universe.values())
    nasdaq_count = sum("IQQ holdings (Nasdaq-100 proxy)" in groups for groups in universe.values())
    return {
        "symbols": len(universe),
        "received": len(rows),
        "spy_symbols": spy_count,
        "nasdaq_symbols": nasdaq_count,
        "coverage": "SPY + Nasdaq 100" if spy_count and nasdaq_count else (
            "SPY only" if spy_count else "Nasdaq 100 only"
        ),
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

"""Forward-return tracking for AI stock BUY recommendations.

Returns are measured against the recommendation's saved entry price using
completed daily IEX bars after the signal's New York trading date. This is
research validation only; it never creates or submits orders.
"""
import logging
import os
from collections import defaultdict
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

import requests

from .storage import db

logger = logging.getLogger(__name__)
BAR_URL = "https://data.alpaca.markets/v2/stocks/{symbol}/bars"
HORIZONS = (5, 20, 60)
NY = ZoneInfo("America/New_York")


def _ensure_table(conn):
    conn.execute("""CREATE TABLE IF NOT EXISTS stock_forward_outcomes(
        id INTEGER PRIMARY KEY,
        signal_id INTEGER NOT NULL,
        horizon_sessions INTEGER NOT NULL,
        entry_date TEXT NOT NULL,
        entry_price REAL NOT NULL,
        status TEXT NOT NULL DEFAULT 'PENDING',
        outcome_date TEXT,
        outcome_price REAL,
        return_pct REAL,
        resolved_at TEXT,
        error TEXT,
        UNIQUE(signal_id,horizon_sessions))""")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_stock_forward_pending ON stock_forward_outcomes(status,entry_date)")


def _entry_date(value):
    parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(NY).date()


def sync_stock_forward_outcomes():
    """Queue 5/20/60-session observations for saved BUY recommendations."""
    inserted = 0
    with db() as conn:
        _ensure_table(conn)
        signals = conn.execute("""SELECT id,scanned_at,entry_price FROM equity_research_signals
            WHERE instrument_type='stock' AND action='BUY'
            AND entry_price IS NOT NULL AND entry_price > 0""").fetchall()
        for signal in signals:
            entry_date = _entry_date(signal["scanned_at"]).isoformat()
            for horizon in HORIZONS:
                cur = conn.execute("""INSERT OR IGNORE INTO stock_forward_outcomes(
                    signal_id,horizon_sessions,entry_date,entry_price,status)
                    VALUES(?,?,?,?,'PENDING')""",
                    (signal["id"], horizon, entry_date, float(signal["entry_price"])))
                inserted += cur.rowcount
    return inserted


def _fetch_daily_bars(symbol, start_date):
    key = os.getenv("ALPACA_API_KEY", "").strip()
    secret = os.getenv("ALPACA_API_SECRET", "").strip()
    if not key or not secret:
        raise RuntimeError("Alpaca credentials are required to resolve stock outcomes.")
    start = datetime.combine(start_date, time.min, tzinfo=timezone.utc).isoformat().replace("+00:00", "Z")
    response = requests.get(
        BAR_URL.format(symbol=symbol),
        headers={"APCA-API-KEY-ID": key, "APCA-API-SECRET-KEY": secret},
        params={"timeframe": "1Day", "start": start, "limit": 1000, "feed": "iex"},
        timeout=25,
    )
    response.raise_for_status()
    bars = response.json().get("bars") or []
    parsed = []
    for bar in bars:
        try:
            stamp = datetime.fromisoformat(str(bar["t"]).replace("Z", "+00:00"))
            local_date = stamp.astimezone(NY).date()
            close = float(bar["c"])
            if close > 0:
                parsed.append((local_date, close))
        except (KeyError, TypeError, ValueError):
            continue
    return sorted(parsed, key=lambda item: item[0])


def resolve_stock_forward_outcomes(max_symbols=50):
    """Resolve mature 5/20/60-session returns using completed daily bars."""
    sync_stock_forward_outcomes()
    with db() as conn:
        _ensure_table(conn)
        rows = [dict(row) for row in conn.execute("""SELECT o.id,o.signal_id,o.horizon_sessions,
            o.entry_date,o.entry_price,s.ticker
            FROM stock_forward_outcomes o
            JOIN equity_research_signals s ON s.id=o.signal_id
            WHERE o.status='PENDING'
            ORDER BY o.entry_date ASC LIMIT 300""").fetchall()]
    by_ticker = defaultdict(list)
    for row in rows:
        by_ticker[row["ticker"]].append(row)
    resolved = errors = checked = 0
    for ticker, ticker_rows in list(by_ticker.items())[:max(1, min(int(max_symbols), 100))]:
        earliest = min(date.fromisoformat(row["entry_date"]) for row in ticker_rows)
        try:
            bars = _fetch_daily_bars(ticker, earliest + timedelta(days=1))
            checked += 1
            for row in ticker_rows:
                entry_date = date.fromisoformat(row["entry_date"])
                forward = [(day, close) for day, close in bars if day > entry_date]
                horizon = int(row["horizon_sessions"])
                if len(forward) < horizon:
                    continue
                outcome_date, outcome_price = forward[horizon - 1]
                return_pct = (outcome_price / float(row["entry_price"]) - 1.0) * 100.0
                with db() as conn:
                    cur = conn.execute("""UPDATE stock_forward_outcomes
                        SET status='RESOLVED',outcome_date=?,outcome_price=?,return_pct=?,
                            resolved_at=?,error=NULL
                        WHERE id=? AND status='PENDING'""",
                        (outcome_date.isoformat(), outcome_price, return_pct,
                         datetime.now(timezone.utc).isoformat(), row["id"]))
                    resolved += cur.rowcount
        except Exception as exc:
            errors += 1
            logger.warning("Could not resolve stock outcome for %s: %s", ticker, exc)
            with db() as conn:
                conn.executemany("""UPDATE stock_forward_outcomes SET error=?
                    WHERE id=? AND status='PENDING'""",
                    [(str(exc)[:400], row["id"]) for row in ticker_rows])
    with db() as conn:
        _ensure_table(conn)
        pending = conn.execute(
            "SELECT COUNT(*) FROM stock_forward_outcomes WHERE status='PENDING'"
        ).fetchone()[0]
    return {"symbols_checked": checked, "resolved": resolved,
            "pending": int(pending or 0), "errors": errors}


def get_stock_forward_performance():
    with db() as conn:
        _ensure_table(conn)
        totals = conn.execute("""SELECT horizon_sessions,COUNT(*) AS total,
            SUM(CASE WHEN status='RESOLVED' THEN 1 ELSE 0 END) AS resolved,
            AVG(CASE WHEN status='RESOLVED' THEN return_pct END) AS mean_return_pct,
            SUM(CASE WHEN status='RESOLVED' AND return_pct > 0 THEN 1 ELSE 0 END) AS winners
            FROM stock_forward_outcomes GROUP BY horizon_sessions ORDER BY horizon_sessions""").fetchall()
        recent = [dict(row) for row in conn.execute("""SELECT s.scanned_at,s.ticker,s.action,
            s.confidence,o.horizon_sessions,o.entry_price,o.outcome_date,o.outcome_price,
            o.return_pct,o.status,o.error
            FROM stock_forward_outcomes o JOIN equity_research_signals s ON s.id=o.signal_id
            ORDER BY o.id DESC LIMIT 150""").fetchall()]
    return {"horizons": [dict(row) for row in totals], "recent": recent}

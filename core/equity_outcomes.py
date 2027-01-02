"""Outcome tracking for one-click Kalshi event-contract recommendations.

Forecasts are scored only against Kalshi's finalized binary settlement result.
This module is read-only and never submits orders.
"""
import json
from datetime import datetime, timezone

from .kalshi import KalshiClient
from .storage import db


def sync_equity_event_predictions():
    """Create one immutable forecast row for each eligible saved event signal."""
    inserted = 0
    with db() as conn:
        conn.execute("""CREATE TABLE IF NOT EXISTS equity_event_predictions(
            id INTEGER PRIMARY KEY, signal_id INTEGER NOT NULL UNIQUE,
            predicted_at TEXT NOT NULL, ticker TEXT NOT NULL,
            side TEXT NOT NULL, predicted_yes REAL NOT NULL,
            confidence TEXT, outcome TEXT, resolved_at TEXT, brier_score REAL)""")
        rows = conn.execute("""SELECT id,scanned_at,ticker,action,confidence,payload
            FROM equity_research_signals
            WHERE instrument_type='kalshi_event' AND action IN ('YES','NO')
            ORDER BY id ASC""").fetchall()
        for row in rows:
            try:
                payload = json.loads(row["payload"] or "{}")
                probability = float(payload.get("estimated_yes_probability"))
            except (TypeError, ValueError):
                continue
            if not 0 <= probability <= 1:
                continue
            cursor = conn.execute("""INSERT OR IGNORE INTO equity_event_predictions(
                signal_id,predicted_at,ticker,side,predicted_yes,confidence)
                VALUES(?,?,?,?,?,?)""", (
                row["id"], row["scanned_at"], row["ticker"], row["action"],
                probability, row["confidence"],
            ))
            inserted += cursor.rowcount
    return inserted


def resolve_equity_event_predictions(max_markets=100):
    """Resolve a bounded batch using only official Kalshi YES/NO settlements."""
    with db() as conn:
        conn.execute("""CREATE TABLE IF NOT EXISTS equity_event_predictions(
            id INTEGER PRIMARY KEY, signal_id INTEGER NOT NULL UNIQUE,
            predicted_at TEXT NOT NULL, ticker TEXT NOT NULL,
            side TEXT NOT NULL, predicted_yes REAL NOT NULL,
            confidence TEXT, outcome TEXT, resolved_at TEXT, brier_score REAL)""")
        pending = [dict(row) for row in conn.execute(
            "SELECT id,ticker,predicted_yes FROM equity_event_predictions "
            "WHERE outcome IS NULL ORDER BY id ASC LIMIT ?",
            (max(1, min(int(max_markets), 100)),)
        ).fetchall()]
    client = KalshiClient()
    checked = resolved = skipped = errors = 0
    try:
        for row in pending:
            try:
                market = client.get_market(row["ticker"])
                checked += 1
                status = str(market.get("status") or "").strip().lower()
                outcome = str(market.get("result") or "").strip().upper()
                if status not in {"settled", "finalized"} or outcome not in {"YES", "NO"}:
                    skipped += 1
                    continue
                actual = 1.0 if outcome == "YES" else 0.0
                score = (float(row["predicted_yes"]) - actual) ** 2
                with db() as conn:
                    cursor = conn.execute("""UPDATE equity_event_predictions
                        SET outcome=?,resolved_at=?,brier_score=?
                        WHERE id=? AND outcome IS NULL""", (
                        outcome, datetime.now(timezone.utc).isoformat(),
                        score, row["id"],
                    ))
                    resolved += cursor.rowcount
            except Exception:
                errors += 1
    finally:
        client.close()
    return {"checked": checked, "resolved": resolved,
            "not_settled_or_nonbinary": skipped, "errors": errors}


def get_equity_event_performance():
    """Return overall and confidence-bucket metrics for finalized event forecasts."""
    with db() as conn:
        conn.execute("""CREATE TABLE IF NOT EXISTS equity_event_predictions(
            id INTEGER PRIMARY KEY, signal_id INTEGER NOT NULL UNIQUE,
            predicted_at TEXT NOT NULL, ticker TEXT NOT NULL,
            side TEXT NOT NULL, predicted_yes REAL NOT NULL,
            confidence TEXT, outcome TEXT, resolved_at TEXT, brier_score REAL)""")
        totals = conn.execute("""SELECT COUNT(*) AS total,
            SUM(CASE WHEN outcome IN ('YES','NO') THEN 1 ELSE 0 END) AS resolved,
            AVG(brier_score) AS mean_brier
            FROM equity_event_predictions""").fetchone()
        rows = [dict(row) for row in conn.execute(
            "SELECT predicted_at,ticker,side,predicted_yes,confidence,outcome,resolved_at,brier_score "
            "FROM equity_event_predictions ORDER BY id DESC LIMIT 100"
        ).fetchall()]
        resolved_rows = [dict(row) for row in conn.execute(
            "SELECT predicted_yes,outcome FROM equity_event_predictions "
            "WHERE outcome IN ('YES','NO')"
        ).fetchall()]
        groups = [dict(row) for row in conn.execute("""SELECT confidence,
            COUNT(*) AS resolved_count,AVG(brier_score) AS mean_brier
            FROM equity_event_predictions WHERE outcome IN ('YES','NO')
            GROUP BY confidence ORDER BY confidence""").fetchall()]
    correct = sum(
        (row["predicted_yes"] >= 0.5 and row["outcome"] == "YES")
        or (row["predicted_yes"] < 0.5 and row["outcome"] == "NO")
        for row in resolved_rows
    )
    # Use integer percentage points so exact boundaries (20%, 40%, etc.)
    # consistently enter the bucket beginning at that boundary.
    bucket_members = [[] for _ in range(5)]
    for row in resolved_rows:
        probability_percent = round(float(row["predicted_yes"]) * 100)
        bucket_index = min(max(probability_percent // 20, 0), 4)
        bucket_members[bucket_index].append(row)
    buckets = []
    for index, members in enumerate(bucket_members):
        lower = index * 20
        upper = (index + 1) * 20
        if members:
            observed_yes = sum(row["outcome"] == "YES" for row in members) / len(members)
            buckets.append({
                "AI YES likelihood range": f"{lower}%–{upper}%",
                "Forecast count": len(members),
                "Average AI YES likelihood": sum(float(row["predicted_yes"]) for row in members) / len(members),
                "Actual YES rate": observed_yes,
            })
    return {
        "total": int(totals["total"] or 0),
        "resolved": int(totals["resolved"] or 0),
        "outstanding": int((totals["total"] or 0) - (totals["resolved"] or 0)),
        "mean_brier": totals["mean_brier"],
        "directional_accuracy": correct / len(resolved_rows) if resolved_rows else None,
        "confidence_groups": groups,
        "calibration_buckets": buckets,
        "forecasts": rows,
    }

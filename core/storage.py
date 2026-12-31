import os
import sqlite3
import json
from datetime import datetime, timezone
from .config import DATABASE_PATH


def db():
    folder = os.path.dirname(DATABASE_PATH)
    if folder:
        os.makedirs(folder, exist_ok=True)
    c = sqlite3.connect(DATABASE_PATH, timeout=20, check_same_thread=False)
    c.row_factory = sqlite3.Row
    return c


def _ensure_mve_snapshot_table(conn):
    conn.execute("""CREATE TABLE IF NOT EXISTS mve_market_snapshot(
        id INTEGER PRIMARY KEY CHECK(id=1), saved TEXT NOT NULL, attempted TEXT NOT NULL, payload TEXT NOT NULL)""")


def init():
    with db() as c:
        c.execute("""CREATE TABLE IF NOT EXISTS proposals(
        id INTEGER PRIMARY KEY, created TEXT, ticker TEXT, title TEXT, side TEXT,
        entry REAL, fair_yes REAL, qty INTEGER, gross REAL, fee REAL, net REAL,
        max_cost REAL, rationale TEXT, status TEXT DEFAULT 'PENDING', decision TEXT)""")
        c.execute("""CREATE TABLE IF NOT EXISTS scans(
        id INTEGER PRIMARY KEY, scanned TEXT, count INTEGER, environment TEXT)""")
        c.execute("""CREATE TABLE IF NOT EXISTS market_snapshot(
        id INTEGER PRIMARY KEY CHECK (id=1), saved TEXT NOT NULL, payload TEXT NOT NULL)""")
        c.execute("""CREATE TABLE IF NOT EXISTS mve_market_snapshot(
        id INTEGER PRIMARY KEY CHECK (id=1), saved TEXT NOT NULL, attempted TEXT NOT NULL, payload TEXT NOT NULL)""")
        c.execute("""CREATE TABLE IF NOT EXISTS collector_state(
            id INTEGER PRIMARY KEY CHECK(id=1), state TEXT, checked TEXT,
            message TEXT, cooldown_until REAL, failure_count INTEGER DEFAULT 0)""")
        columns = {row[1] for row in c.execute("PRAGMA table_info(collector_state)")}
        if "failure_count" not in columns:
            c.execute("ALTER TABLE collector_state ADD COLUMN failure_count INTEGER DEFAULT 0")
        c.execute("""CREATE TABLE IF NOT EXISTS series_categories(
            id INTEGER PRIMARY KEY CHECK(id=1), saved TEXT NOT NULL, payload TEXT NOT NULL)""")
        c.execute("""CREATE TABLE IF NOT EXISTS ai_research(
            id INTEGER PRIMARY KEY, researched TEXT NOT NULL, ticker TEXT NOT NULL,
            title TEXT, decision TEXT, fair_yes REAL, confidence TEXT,
            payload TEXT NOT NULL)""")
        c.execute("""CREATE TABLE IF NOT EXISTS predictions(
            id INTEGER PRIMARY KEY, research_id INTEGER NOT NULL UNIQUE,
            predicted_at TEXT NOT NULL, ticker TEXT NOT NULL, title TEXT,
            predicted_yes REAL NOT NULL, confidence TEXT,
            outcome TEXT, resolved_at TEXT, brier_score REAL)""")


def log_scan(count, env):
    with db() as c:
        c.execute("INSERT INTO scans(scanned,count,environment) VALUES(?,?,?)",
                  (datetime.now(timezone.utc).isoformat(), count, env))


def add_proposal(p):
    with db() as c:
        cur = c.execute("""INSERT INTO proposals(created,ticker,title,side,entry,fair_yes,qty,
        gross,fee,net,max_cost,rationale,status) VALUES(?,?,?,?,?,?,?,?,?,?,?,?, 'PENDING')""",
        (datetime.now(timezone.utc).isoformat(), p["ticker"], p["title"], p["side"], p["entry"],
         p["fair_yes"], p["qty"], p["gross"], p["fee"], p["net"], p["max_cost"], p["rationale"]))
        return cur.lastrowid


def decide(pid, status):
    if status not in {"APPROVED_FOR_PAPER", "REJECTED"}:
        raise ValueError("Invalid status")
    with db() as c:
        c.execute("UPDATE proposals SET status=?,decision=? WHERE id=? AND status='PENDING'",
                  (status, datetime.now(timezone.utc).isoformat(), pid))


def get_proposals():
    with db() as c:
        return [dict(x) for x in c.execute("SELECT * FROM proposals ORDER BY id DESC LIMIT 300")]


def get_scans():
    with db() as c:
        return [dict(x) for x in c.execute("SELECT * FROM scans ORDER BY id DESC LIMIT 30")]


def save_market_snapshot(markets):
    payload = json.dumps(markets, separators=(",", ":"))
    with db() as c:
        c.execute("""INSERT INTO market_snapshot(id,saved,payload) VALUES(1,?,?)
            ON CONFLICT(id) DO UPDATE SET saved=excluded.saved,payload=excluded.payload""",
            (datetime.now(timezone.utc).isoformat(), payload))


def get_market_snapshot():
    with db() as c:
        row = c.execute("SELECT saved,payload FROM market_snapshot WHERE id=1").fetchone()
    if not row:
        return None, []
    try:
        return row["saved"], json.loads(row["payload"])
    except (ValueError, TypeError):
        return None, []


def save_multivariate_market_snapshot(markets):
    """Save the slower-refreshing MVE/Exotics set independently of regular markets."""
    now = datetime.now(timezone.utc).isoformat()
    payload = json.dumps(markets, separators=(",", ":"))
    with db() as c:
        _ensure_mve_snapshot_table(c)
        c.execute("""INSERT INTO mve_market_snapshot(id,saved,attempted,payload) VALUES(1,?,?,?)
            ON CONFLICT(id) DO UPDATE SET saved=excluded.saved,attempted=excluded.attempted,payload=excluded.payload""",
            (now, now, payload))


def mark_multivariate_attempt():
    """Record an MVE attempt without making a failed fetch look like fresh data."""
    now = datetime.now(timezone.utc).isoformat()
    with db() as c:
        _ensure_mve_snapshot_table(c)
        c.execute("""INSERT INTO mve_market_snapshot(id,saved,attempted,payload) VALUES(1,'',?,'[]')
            ON CONFLICT(id) DO UPDATE SET attempted=excluded.attempted""", (now,))


def get_multivariate_market_snapshot():
    with db() as c:
        _ensure_mve_snapshot_table(c)
        row = c.execute("SELECT saved,attempted,payload FROM mve_market_snapshot WHERE id=1").fetchone()
    if not row:
        return None, None, []
    try:
        return row["saved"] or None, row["attempted"] or None, json.loads(row["payload"])
    except (ValueError, TypeError):
        return None, row["attempted"] or None, []


def save_collector_status(status):
    with db() as c:
        c.execute("""CREATE TABLE IF NOT EXISTS collector_state(
            id INTEGER PRIMARY KEY CHECK(id=1), state TEXT, checked TEXT,
            message TEXT, cooldown_until REAL, failure_count INTEGER DEFAULT 0)""")
        columns = {row[1] for row in c.execute("PRAGMA table_info(collector_state)")}
        if "failure_count" not in columns:
            c.execute("ALTER TABLE collector_state ADD COLUMN failure_count INTEGER DEFAULT 0")
        c.execute("""INSERT INTO collector_state(id,state,checked,message,cooldown_until,failure_count)
            VALUES(1,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET state=excluded.state,
            checked=excluded.checked,message=excluded.message,cooldown_until=excluded.cooldown_until,
            failure_count=excluded.failure_count""",
            (status.get("state", "idle"), status.get("checked"), status.get("message", ""),
             status.get("cooldown_until", 0), status.get("failure_count", 0)))


def get_collector_status():
    with db() as c:
        c.execute("""CREATE TABLE IF NOT EXISTS collector_state(
            id INTEGER PRIMARY KEY CHECK(id=1), state TEXT, checked TEXT,
            message TEXT, cooldown_until REAL, failure_count INTEGER DEFAULT 0)""")
        columns = {row[1] for row in c.execute("PRAGMA table_info(collector_state)")}
        if "failure_count" not in columns:
            c.execute("ALTER TABLE collector_state ADD COLUMN failure_count INTEGER DEFAULT 0")
        row = c.execute("SELECT * FROM collector_state WHERE id=1").fetchone()
    return dict(row) if row else None


def save_series_categories(mapping):
    payload = json.dumps(mapping or {}, separators=(",", ":"))
    with db() as c:
        c.execute("""CREATE TABLE IF NOT EXISTS series_categories(
            id INTEGER PRIMARY KEY CHECK(id=1), saved TEXT NOT NULL, payload TEXT NOT NULL)""")
        c.execute("""INSERT INTO series_categories(id,saved,payload) VALUES(1,?,?)
            ON CONFLICT(id) DO UPDATE SET saved=excluded.saved,payload=excluded.payload""",
            (datetime.now(timezone.utc).isoformat(), payload))


def get_series_categories_snapshot():
    with db() as c:
        c.execute("""CREATE TABLE IF NOT EXISTS series_categories(
            id INTEGER PRIMARY KEY CHECK(id=1), saved TEXT NOT NULL, payload TEXT NOT NULL)""")
        row = c.execute("SELECT saved,payload FROM series_categories WHERE id=1").fetchone()
    if not row:
        return None, {}
    try:
        return row["saved"], json.loads(row["payload"])
    except (ValueError, TypeError):
        return None, {}


def save_ai_research(record):
    assessment = record.get("assessment") or {}
    with db() as conn:
        cur = conn.execute("""INSERT INTO ai_research(
            researched,ticker,title,decision,fair_yes,confidence,payload)
            VALUES(?,?,?,?,?,?,?)""", (
            record.get("researched_at") or datetime.now(timezone.utc).isoformat(),
            record.get("ticker", ""), record.get("title", ""),
            assessment.get("decision", "PASS"), assessment.get("fair_yes"),
            assessment.get("confidence", "LOW"),
            json.dumps(record, separators=(",", ":"), ensure_ascii=False)))
        research_id = cur.lastrowid
        decision = str(assessment.get("decision") or "PASS").upper()
        probability = assessment.get("fair_yes")
        try:
            probability = float(probability)
        except (TypeError, ValueError):
            probability = None
        if decision == "REVIEW" and probability is not None and 0 <= probability <= 1:
            conn.execute("""INSERT OR IGNORE INTO predictions(
                research_id,predicted_at,ticker,title,predicted_yes,confidence)
                VALUES(?,?,?,?,?,?)""", (
                research_id, record.get("researched_at") or datetime.now(timezone.utc).isoformat(),
                str(record.get("ticker") or ""), record.get("title") or "",
                probability, str(assessment.get("confidence") or "LOW").upper(),
            ))
        return research_id


def get_ai_research(limit=30):
    with db() as conn:
        conn.execute("""CREATE TABLE IF NOT EXISTS ai_research(
            id INTEGER PRIMARY KEY, researched TEXT NOT NULL, ticker TEXT NOT NULL,
            title TEXT, decision TEXT, fair_yes REAL, confidence TEXT,
            payload TEXT NOT NULL)""")
        rows = conn.execute(
            "SELECT id,researched,ticker,title,decision,fair_yes,confidence,payload "
            "FROM ai_research ORDER BY id DESC LIMIT ?", (int(limit),)
        ).fetchall()
    result = []
    for row in rows:
        item = dict(row)
        try:
            item["details"] = json.loads(item.pop("payload"))
        except (ValueError, TypeError):
            item["details"] = {}
        result.append(item)
    return result



def get_prediction_performance(limit=200):
    """Return saved forecasts and aggregate Brier-score performance."""
    with db() as conn:
        conn.execute("""CREATE TABLE IF NOT EXISTS predictions(
            id INTEGER PRIMARY KEY, research_id INTEGER NOT NULL UNIQUE,
            predicted_at TEXT NOT NULL, ticker TEXT NOT NULL, title TEXT,
            predicted_yes REAL NOT NULL, confidence TEXT,
            outcome TEXT, resolved_at TEXT, brier_score REAL)""")
        rows = [dict(row) for row in conn.execute(
            "SELECT * FROM predictions ORDER BY id DESC LIMIT ?",
            (max(1, int(limit)),)
        ).fetchall()]
        totals = conn.execute("""SELECT COUNT(*) AS total,
            SUM(CASE WHEN outcome IS NOT NULL THEN 1 ELSE 0 END) AS resolved,
            AVG(brier_score) AS mean_brier FROM predictions""").fetchone()
        groups = [dict(row) for row in conn.execute("""SELECT confidence,
            COUNT(*) AS resolved_count, AVG(brier_score) AS mean_brier
            FROM predictions WHERE outcome IN ('YES','NO')
            GROUP BY confidence ORDER BY confidence""").fetchall()]
        outstanding = conn.execute(
            "SELECT COUNT(*) FROM predictions WHERE outcome IS NULL"
        ).fetchone()[0]
    resolved_rows = [row for row in rows if row.get("outcome") in {"YES", "NO"}]
    correct = sum(
        (row["predicted_yes"] >= 0.5 and row["outcome"] == "YES")
        or (row["predicted_yes"] < 0.5 and row["outcome"] == "NO")
        for row in resolved_rows
    )
    return {"forecasts": rows, "total": int(totals["total"] or 0),
            "resolved": int(totals["resolved"] or 0),
            "outstanding": int(outstanding or 0), "mean_brier": totals["mean_brier"],
            "directional_accuracy": correct / len(resolved_rows) if resolved_rows else None,
            "confidence_groups": groups}


def get_unresolved_predictions(limit=25):
    with db() as conn:
        conn.execute("""CREATE TABLE IF NOT EXISTS predictions(
            id INTEGER PRIMARY KEY, research_id INTEGER NOT NULL UNIQUE,
            predicted_at TEXT NOT NULL, ticker TEXT NOT NULL, title TEXT,
            predicted_yes REAL NOT NULL, confidence TEXT,
            outcome TEXT, resolved_at TEXT, brier_score REAL)""")
        return [dict(row) for row in conn.execute(
            "SELECT id,ticker FROM predictions WHERE outcome IS NULL ORDER BY id ASC LIMIT ?",
            (max(1, int(limit)),)
        ).fetchall()]


def resolve_prediction(prediction_id, outcome):
    """Record only an official binary settlement outcome."""
    outcome = str(outcome or "").strip().upper()
    if outcome not in {"YES", "NO"}:
        raise ValueError("Only YES or NO settlement outcomes can be scored")
    with db() as conn:
        row = conn.execute(
            "SELECT predicted_yes FROM predictions WHERE id=? AND outcome IS NULL",
            (int(prediction_id),)
        ).fetchone()
        if not row:
            return False
        actual = 1.0 if outcome == "YES" else 0.0
        score = (float(row["predicted_yes"]) - actual) ** 2
        conn.execute("""UPDATE predictions SET outcome=?,resolved_at=?,brier_score=?
            WHERE id=? AND outcome IS NULL""",
            (outcome, datetime.now(timezone.utc).isoformat(), score, int(prediction_id)))
        return True


def has_proposal_for_ticker(ticker):
    """Avoid flooding the approval queue with repeat proposals for one market."""
    with db() as conn:
        row = conn.execute(
            "SELECT 1 FROM proposals WHERE ticker=? AND status IN ('PENDING','APPROVED_FOR_PAPER') LIMIT 1",
            (str(ticker),)
        ).fetchone()
    return row is not None


def _automatic_research_daily_limit(limit):
    """Return the bounded automatic-research allowance; default preserves 3 of 4 manual slots."""
    try:
        configured = int(os.getenv("MAX_AUTO_RESEARCH_PER_DAY", "1"))
    except (TypeError, ValueError):
        configured = 1
    return min(max(0, configured), max(0, int(limit) - 1))


def reserve_daily_research_slot(limit=4, source="manual", ticker="", title=""):
    """Atomically reserve one UTC-day attempt, prioritizing manual research over automation."""
    day = datetime.now(timezone.utc).date().isoformat()
    limit = max(1, int(limit))
    source = "automatic" if str(source).lower() == "automatic" else "manual"
    automatic_limit = _automatic_research_daily_limit(limit)
    with db() as conn:
        conn.execute("""CREATE TABLE IF NOT EXISTS daily_research_usage(
            day TEXT PRIMARY KEY, attempts INTEGER NOT NULL DEFAULT 0,
            manual_attempts INTEGER NOT NULL DEFAULT 0,
            automatic_attempts INTEGER NOT NULL DEFAULT 0)""")
        columns = {row[1] for row in conn.execute("PRAGMA table_info(daily_research_usage)")}
        if "manual_attempts" not in columns:
            conn.execute("ALTER TABLE daily_research_usage ADD COLUMN manual_attempts INTEGER NOT NULL DEFAULT 0")
        if "automatic_attempts" not in columns:
            conn.execute("ALTER TABLE daily_research_usage ADD COLUMN automatic_attempts INTEGER NOT NULL DEFAULT 0")
        conn.execute("""CREATE TABLE IF NOT EXISTS research_attempts(
            id INTEGER PRIMARY KEY, day TEXT NOT NULL, attempted_at TEXT NOT NULL,
            source TEXT NOT NULL, ticker TEXT, title TEXT, status TEXT NOT NULL DEFAULT 'STARTED',
            finished_at TEXT, error TEXT)""")
        attempt_columns = {row[1] for row in conn.execute("PRAGMA table_info(research_attempts)")}
        if "finished_at" not in attempt_columns:
            conn.execute("ALTER TABLE research_attempts ADD COLUMN finished_at TEXT")
        if "error" not in attempt_columns:
            conn.execute("ALTER TABLE research_attempts ADD COLUMN error TEXT")
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT attempts,manual_attempts,automatic_attempts FROM daily_research_usage WHERE day=?",
            (day,),
        ).fetchone()
        attempts = int(row["attempts"]) if row else 0
        manual = int(row["manual_attempts"]) if row else 0
        automatic = int(row["automatic_attempts"]) if row else 0

        reason = None
        if attempts >= limit:
            reason = "daily_limit"
        elif source == "automatic" and (
            manual > 0 or automatic >= automatic_limit or attempts >= automatic_limit
        ):
            # Automation may use only the first available slot(s). Once a user/manual
            # scan starts, all unused capacity belongs to manual research.
            reason = "automatic_daily_limit"

        if reason:
            return {
                "allowed": False, "reason": reason, "attempts": attempts,
                "manual": manual, "automatic": automatic, "remaining": max(0, limit-attempts),
                "limit": limit, "automatic_limit": automatic_limit, "day": day,
            }

        mi, ai = (1, 0) if source == "manual" else (0, 1)
        conn.execute("""INSERT INTO daily_research_usage(day,attempts,manual_attempts,automatic_attempts)
            VALUES(?,?,?,?) ON CONFLICT(day) DO UPDATE SET attempts=attempts+1,
            manual_attempts=manual_attempts+excluded.manual_attempts,
            automatic_attempts=automatic_attempts+excluded.automatic_attempts""",
            (day, 1, mi, ai))
        attempt_cursor = conn.execute("""INSERT INTO research_attempts(day,attempted_at,source,ticker,title,status)
            VALUES(?,?,?,?,?,'STARTED')""",
            (day, datetime.now(timezone.utc).isoformat(), source, str(ticker or ""), str(title or "")))
        return {
            "allowed": True, "attempts": attempts+1, "manual": manual+mi,
            "automatic": automatic+ai, "remaining": max(0, limit-attempts-1),
            "limit": limit, "automatic_limit": automatic_limit, "day": day,
            "attempt_id": attempt_cursor.lastrowid,
        }

def mark_daily_research_attempt(attempt_id, status, error=None):
    """Mark a reserved research attempt as completed or failed."""
    status = str(status or "").strip().upper()
    if status not in {"COMPLETED", "FAILED"}:
        raise ValueError("Research attempt status must be COMPLETED or FAILED")
    with db() as conn:
        conn.execute("""CREATE TABLE IF NOT EXISTS research_attempts(
            id INTEGER PRIMARY KEY, day TEXT NOT NULL, attempted_at TEXT NOT NULL,
            source TEXT NOT NULL, ticker TEXT, title TEXT, status TEXT NOT NULL DEFAULT 'STARTED',
            finished_at TEXT, error TEXT)""")
        columns = {row[1] for row in conn.execute("PRAGMA table_info(research_attempts)")}
        if "finished_at" not in columns:
            conn.execute("ALTER TABLE research_attempts ADD COLUMN finished_at TEXT")
        if "error" not in columns:
            conn.execute("ALTER TABLE research_attempts ADD COLUMN error TEXT")
        conn.execute("""UPDATE research_attempts SET status=?,finished_at=?,error=?
            WHERE id=? AND status='STARTED'""",
            (status, datetime.now(timezone.utc).isoformat(),
             str(error)[:400] if error else None, int(attempt_id)))


def get_daily_research_usage(limit=4):
    """Return today's UTC quota, manual/automatic counts, and protected automatic allowance."""
    day = datetime.now(timezone.utc).date().isoformat()
    limit = max(1, int(limit))
    automatic_limit = _automatic_research_daily_limit(limit)
    with db() as conn:
        conn.execute("""CREATE TABLE IF NOT EXISTS daily_research_usage(
            day TEXT PRIMARY KEY, attempts INTEGER NOT NULL DEFAULT 0,
            manual_attempts INTEGER NOT NULL DEFAULT 0, automatic_attempts INTEGER NOT NULL DEFAULT 0)""")
        columns = {row[1] for row in conn.execute("PRAGMA table_info(daily_research_usage)")}
        if "manual_attempts" not in columns:
            conn.execute("ALTER TABLE daily_research_usage ADD COLUMN manual_attempts INTEGER NOT NULL DEFAULT 0")
        if "automatic_attempts" not in columns:
            conn.execute("ALTER TABLE daily_research_usage ADD COLUMN automatic_attempts INTEGER NOT NULL DEFAULT 0")
        conn.execute("""CREATE TABLE IF NOT EXISTS research_attempts(
            id INTEGER PRIMARY KEY, day TEXT NOT NULL, attempted_at TEXT NOT NULL,
            source TEXT NOT NULL, ticker TEXT, title TEXT, status TEXT NOT NULL DEFAULT 'STARTED',
            finished_at TEXT, error TEXT)""")
        attempt_columns = {row[1] for row in conn.execute("PRAGMA table_info(research_attempts)")}
        if "finished_at" not in attempt_columns:
            conn.execute("ALTER TABLE research_attempts ADD COLUMN finished_at TEXT")
        if "error" not in attempt_columns:
            conn.execute("ALTER TABLE research_attempts ADD COLUMN error TEXT")
        row = conn.execute("SELECT * FROM daily_research_usage WHERE day=?", (day,)).fetchone()
        attempts = int(row["attempts"]) if row else 0
        manual = int(row["manual_attempts"]) if row else 0
        automatic = int(row["automatic_attempts"]) if row else 0
        recent = conn.execute("""SELECT attempted_at,source,ticker,title,status,finished_at,error
            FROM research_attempts WHERE day=? ORDER BY id DESC LIMIT 20""", (day,)).fetchall()
    remaining = max(0, limit-attempts)
    automatic_remaining = 0 if manual > 0 else max(0, min(automatic_limit-automatic, automatic_limit-attempts))
    return {
        "day": day, "attempts": attempts, "manual": manual, "automatic": automatic,
        "limit": limit, "remaining": remaining, "manual_remaining": remaining,
        "automatic_limit": automatic_limit, "automatic_remaining": automatic_remaining,
        "recent": [dict(x) for x in recent],
    }

def save_stock_snapshot(rows):
    """Replace the latest read-only stock snapshot."""
    with db() as conn:
        conn.execute("""CREATE TABLE IF NOT EXISTS stock_snapshots(
            symbol TEXT PRIMARY KEY, indices TEXT NOT NULL, price REAL NOT NULL,
            change_pct REAL, volume INTEGER, volume_ratio REAL, high REAL, low REAL,
            timestamp TEXT, scanned_at TEXT NOT NULL, feed TEXT NOT NULL)""")
        conn.execute("DELETE FROM stock_snapshots")
        conn.executemany("""INSERT INTO stock_snapshots(
            symbol,indices,price,change_pct,volume,volume_ratio,high,low,timestamp,scanned_at,feed)
            VALUES(?,?,?,?,?,?,?,?,?,?,?)""", [
            (r.get("symbol"), r.get("indices",""), r.get("price"), r.get("change_pct"),
             r.get("volume"), r.get("volume_ratio"), r.get("high"), r.get("low"),
             r.get("timestamp"), r.get("scanned_at"), r.get("feed","IEX"))
            for r in rows if r.get("symbol") and r.get("price") is not None
        ])


def get_stock_snapshot():
    """Return the most recent normalized stock snapshot."""
    with db() as conn:
        try:
            rows = conn.execute("SELECT * FROM stock_snapshots ORDER BY symbol").fetchall()
        except sqlite3.OperationalError:
            return []
    return [dict(row) for row in rows]

def record_ai_usage(record):
    """Persist provider-reported token usage and estimated model cost."""
    with db() as conn:
        conn.execute("""CREATE TABLE IF NOT EXISTS ai_usage(
            id INTEGER PRIMARY KEY, recorded TEXT NOT NULL, model TEXT NOT NULL,
            input_tokens INTEGER, cached_input_tokens INTEGER DEFAULT 0,
            output_tokens INTEGER, total_tokens INTEGER, estimated_cost_usd REAL,
            request_id TEXT, pricing_source TEXT)""")
        cur = conn.execute("""INSERT INTO ai_usage(
            recorded,model,input_tokens,cached_input_tokens,output_tokens,total_tokens,
            estimated_cost_usd,request_id,pricing_source)
            VALUES(?,?,?,?,?,?,?,?,?)""", (
            record.get("recorded") or datetime.now(timezone.utc).isoformat(),
            str(record.get("model") or "unknown"),
            record.get("input_tokens"), record.get("cached_input_tokens", 0),
            record.get("output_tokens"), record.get("total_tokens"),
            record.get("estimated_cost_usd"), record.get("request_id"),
            record.get("pricing_source")))
        return cur.lastrowid


def get_ai_usage_summary():
    """Return UTC daily/monthly totals and recent individual model requests."""
    now = datetime.now(timezone.utc)
    day = now.date().isoformat()
    month = now.strftime("%Y-%m")
    with db() as conn:
        conn.execute("""CREATE TABLE IF NOT EXISTS ai_usage(
            id INTEGER PRIMARY KEY, recorded TEXT NOT NULL, model TEXT NOT NULL,
            input_tokens INTEGER, cached_input_tokens INTEGER DEFAULT 0,
            output_tokens INTEGER, total_tokens INTEGER, estimated_cost_usd REAL,
            request_id TEXT, pricing_source TEXT)""")
        rows = conn.execute("""SELECT
            COUNT(*) AS requests,
            COALESCE(SUM(input_tokens),0) AS input_tokens,
            COALESCE(SUM(cached_input_tokens),0) AS cached_input_tokens,
            COALESCE(SUM(output_tokens),0) AS output_tokens,
            COALESCE(SUM(total_tokens),0) AS total_tokens,
            SUM(estimated_cost_usd) AS estimated_cost_usd,
            SUM(CASE WHEN estimated_cost_usd IS NULL THEN 1 ELSE 0 END) AS unpriced
            FROM ai_usage WHERE substr(recorded,1,10)=?""", (day,)).fetchone()
        month_row = conn.execute("""SELECT
            COUNT(*) AS requests,
            COALESCE(SUM(input_tokens),0) AS input_tokens,
            COALESCE(SUM(cached_input_tokens),0) AS cached_input_tokens,
            COALESCE(SUM(output_tokens),0) AS output_tokens,
            COALESCE(SUM(total_tokens),0) AS total_tokens,
            SUM(estimated_cost_usd) AS estimated_cost_usd,
            SUM(CASE WHEN estimated_cost_usd IS NULL THEN 1 ELSE 0 END) AS unpriced
            FROM ai_usage WHERE substr(recorded,1,7)=?""", (month,)).fetchone()
        recent = conn.execute("""SELECT recorded,model,input_tokens,cached_input_tokens,
            output_tokens,total_tokens,estimated_cost_usd,pricing_source
            FROM ai_usage ORDER BY id DESC LIMIT 30""").fetchall()
    return {"day": dict(rows), "month": dict(month_row),
            "recent": [dict(row) for row in recent], "utc_day": day, "utc_month": month}


def save_equity_research_scan(record):
    """Persist the complete one-click equity scan and its individual recommendations."""
    scanned_at = record.get("scanned_at") or datetime.now(timezone.utc).isoformat()
    assessment = record.get("assessment") or {}
    with db() as conn:
        conn.execute("""CREATE TABLE IF NOT EXISTS equity_research_scans(
            id INTEGER PRIMARY KEY, scanned_at TEXT NOT NULL, model TEXT,
            stocks_screened INTEGER NOT NULL DEFAULT 0, payload TEXT NOT NULL)""")
        conn.execute("""CREATE TABLE IF NOT EXISTS equity_research_signals(
            id INTEGER PRIMARY KEY, scan_id INTEGER NOT NULL, scanned_at TEXT NOT NULL,
            instrument_type TEXT NOT NULL, ticker TEXT NOT NULL, action TEXT NOT NULL,
            confidence TEXT, entry_price REAL, horizon TEXT, thesis TEXT,
            source_urls TEXT, payload TEXT NOT NULL,
            FOREIGN KEY(scan_id) REFERENCES equity_research_scans(id))""")
        scan_cursor = conn.execute(
            "INSERT INTO equity_research_scans(scanned_at,model,stocks_screened,payload) VALUES(?,?,?,?)",
            (scanned_at, record.get("model"), int(record.get("stocks_screened") or 0),
             json.dumps(record, separators=(",", ":"), ensure_ascii=False)))
        scan_id = scan_cursor.lastrowid
        stock_prices = {
            str(row.get("ticker") or "").upper(): row.get("price")
            for row in record.get("stock_candidates") or []
        }
        signals = []
        for key, instrument_type, action_key, price_key in (
            ("best_stock_buys", "stock", "action", "ticker"),
            ("kalshi_perps", "kalshi_perp", "direction", "ticker"),
            ("kalshi_event_contracts", "kalshi_event", "side", "ticker"),
        ):
            for item in assessment.get(key) or []:
                if not isinstance(item, dict):
                    continue
                ticker = str(item.get(price_key) or "").upper()
                entry_price = stock_prices.get(ticker) if instrument_type == "stock" else (
                    item.get("market_ask") if instrument_type == "kalshi_perp" else item.get("displayed_side_ask")
                )
                signals.append((
                    scan_id, scanned_at, instrument_type, ticker,
                    str(item.get(action_key) or "NO_TRADE").upper(),
                    str(item.get("confidence") or "LOW").upper(),
                    entry_price, str(item.get("time_horizon") or ""),
                    str(item.get("thesis") or ""),
                    json.dumps(item.get("source_urls") or []),
                    json.dumps(item, separators=(",", ":"), ensure_ascii=False),
                ))
        conn.executemany("""INSERT INTO equity_research_signals(
            scan_id,scanned_at,instrument_type,ticker,action,confidence,entry_price,
            horizon,thesis,source_urls,payload) VALUES(?,?,?,?,?,?,?,?,?,?,?)""", signals)
        return {"scan_id": scan_id, "signals_saved": len(signals)}


def get_equity_research_performance(limit=100):
    """Return saved equity scans and recommendation counts for audit/performance tracking."""
    with db() as conn:
        conn.execute("""CREATE TABLE IF NOT EXISTS equity_research_scans(
            id INTEGER PRIMARY KEY, scanned_at TEXT NOT NULL, model TEXT,
            stocks_screened INTEGER NOT NULL DEFAULT 0, payload TEXT NOT NULL)""")
        conn.execute("""CREATE TABLE IF NOT EXISTS equity_research_signals(
            id INTEGER PRIMARY KEY, scan_id INTEGER NOT NULL, scanned_at TEXT NOT NULL,
            instrument_type TEXT NOT NULL, ticker TEXT NOT NULL, action TEXT NOT NULL,
            confidence TEXT, entry_price REAL, horizon TEXT, thesis TEXT,
            source_urls TEXT, payload TEXT NOT NULL)""")
        scans = [dict(row) for row in conn.execute(
            "SELECT id,scanned_at,model,stocks_screened FROM equity_research_scans ORDER BY id DESC LIMIT ?",
            (max(1, int(limit)),)).fetchall()]
        signals = [dict(row) for row in conn.execute(
            "SELECT id,scan_id,scanned_at,instrument_type,ticker,action,confidence,entry_price,horizon,thesis FROM equity_research_signals ORDER BY id DESC LIMIT ?",
            (max(1, int(limit))*20,)).fetchall()]
        totals = conn.execute("""SELECT COUNT(*) AS total,
            SUM(CASE WHEN instrument_type='stock' THEN 1 ELSE 0 END) AS stocks,
            SUM(CASE WHEN instrument_type='kalshi_perp' THEN 1 ELSE 0 END) AS perps,
            SUM(CASE WHEN instrument_type='kalshi_event' THEN 1 ELSE 0 END) AS events
            FROM equity_research_signals""").fetchone()
    return {"scans": scans, "signals": signals, "total_signals": int(totals["total"] or 0),
            "stocks": int(totals["stocks"] or 0), "perps": int(totals["perps"] or 0),
            "events": int(totals["events"] or 0)}


def save_stream_status(feed, status):
    """Persist connection health without storing credentials or raw headers."""
    payload = json.dumps(status or {}, separators=(",", ":"), ensure_ascii=False)
    with db() as conn:
        conn.execute("""CREATE TABLE IF NOT EXISTS market_stream_status(
            feed TEXT PRIMARY KEY, updated_at TEXT NOT NULL, payload TEXT NOT NULL)""")
        conn.execute("""INSERT INTO market_stream_status(feed,updated_at,payload)
            VALUES(?,?,?) ON CONFLICT(feed) DO UPDATE SET
            updated_at=excluded.updated_at,payload=excluded.payload""",
            (str(feed), datetime.now(timezone.utc).isoformat(), payload))


def get_stream_status():
    with db() as conn:
        conn.execute("""CREATE TABLE IF NOT EXISTS market_stream_status(
            feed TEXT PRIMARY KEY, updated_at TEXT NOT NULL, payload TEXT NOT NULL)""")
        rows = conn.execute("SELECT feed,payload FROM market_stream_status ORDER BY feed").fetchall()
    result = {}
    for row in rows:
        try:
            result[row["feed"]] = json.loads(row["payload"])
        except (ValueError, TypeError):
            result[row["feed"]] = {"state": "error", "message": "Invalid saved stream status."}
    return result


def save_stream_message(feed, symbol, message_type, payload):
    """Upsert the latest read-only stream event per feed/symbol/message type."""
    encoded = json.dumps(payload or {}, separators=(",", ":"), ensure_ascii=False)
    with db() as conn:
        conn.execute("""CREATE TABLE IF NOT EXISTS market_stream_latest(
            feed TEXT NOT NULL, symbol TEXT NOT NULL, message_type TEXT NOT NULL,
            event_at TEXT, received_at TEXT NOT NULL, payload TEXT NOT NULL,
            PRIMARY KEY(feed,symbol,message_type))""")
        conn.execute("""INSERT INTO market_stream_latest(
            feed,symbol,message_type,event_at,received_at,payload)
            VALUES(?,?,?,?,?,?) ON CONFLICT(feed,symbol,message_type) DO UPDATE SET
            event_at=excluded.event_at,received_at=excluded.received_at,payload=excluded.payload""",
            (str(feed), str(symbol), str(message_type), payload.get("t"),
             datetime.now(timezone.utc).isoformat(), encoded))


def get_latest_stream_messages(feed, limit=100):
    with db() as conn:
        conn.execute("""CREATE TABLE IF NOT EXISTS market_stream_latest(
            feed TEXT NOT NULL, symbol TEXT NOT NULL, message_type TEXT NOT NULL,
            event_at TEXT, received_at TEXT NOT NULL, payload TEXT NOT NULL,
            PRIMARY KEY(feed,symbol,message_type))""")
        rows = conn.execute("""SELECT symbol,message_type,event_at,received_at,payload
            FROM market_stream_latest WHERE feed=? ORDER BY received_at DESC LIMIT ?""",
            (str(feed), max(1, int(limit)))).fetchall()
    result = []
    for row in rows:
        item = dict(row)
        try:
            item["data"] = json.loads(item.pop("payload"))
        except (ValueError, TypeError):
            item["data"] = {}
        result.append(item)
    return result

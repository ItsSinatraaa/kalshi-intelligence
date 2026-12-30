"""Read-only Alpaca streaming workers for stocks and Kalshi event contracts.

Streams update a small SQLite latest-value cache. REST scanners remain the
fallback and continue to own the broader market snapshots.
"""
import json
import logging
import os
import threading
import time
from datetime import datetime, timezone

import requests
import websocket

from .stock_scanner import get_stock_universe
from .storage import save_stream_message, save_stream_status, get_stock_snapshot, get_stock_snapshot

logger = logging.getLogger(__name__)
_lock = threading.Lock()
_started = False
RETRY_MIN_SECONDS = 5
RETRY_MAX_SECONDS = 300
EVENT_CONTRACTS_URL = "https://data.alpaca.markets/v1/event_contracts/contracts"


def _credentials():
    key = os.getenv("ALPACA_API_KEY", "").strip()
    secret = os.getenv("ALPACA_API_SECRET", "").strip()
    if not key or not secret:
        raise RuntimeError("Alpaca streaming requires ALPACA_API_KEY and ALPACA_API_SECRET.")
    return key, secret


def _status(feed, state, message="", **extra):
    save_stream_status(feed, {
        "state": state,
        "message": str(message)[:500],
        "checked_at": datetime.now(timezone.utc).isoformat(),
        **extra,
    })


def _event_contract_symbols(headers, limit=1000):
    """Return a bounded active Kalshi event-contract universe from Alpaca."""
    symbols = []
    page_token = None
    while len(symbols) < limit:
        params = {"exchanges": "kalshi", "status": "active", "limit": min(1000, limit-len(symbols))}
        if page_token:
            params["page_token"] = page_token
        response = requests.get(EVENT_CONTRACTS_URL, headers=headers, params=params, timeout=25)
        response.raise_for_status()
        payload = response.json()
        for contract in payload.get("contracts", []):
            symbol = contract.get("symbol")
            if symbol:
                symbols.append(symbol)
        page_token = payload.get("next_page_token")
        if not page_token:
            break
    return symbols[:limit]


def _decode_messages(raw):
    payload = json.loads(raw)
    return payload if isinstance(payload, list) else [payload]


def _run_stream(feed, url, channels, symbols_provider):
    """Reconnect indefinitely with bounded exponential backoff."""
    delay = RETRY_MIN_SECONDS
    while True:
        try:
            key, secret = _credentials()
            symbols = symbols_provider(key, secret)
            if not symbols:
                raise RuntimeError("No symbols available for subscription.")
            headers = [f"APCA-API-KEY-ID: {key}", f"APCA-API-SECRET-KEY: {secret}"]
            state = {"authenticated": False, "subscribed": False}

            def on_open(ws):
                # Credentials are supplied in the WebSocket handshake headers.
                _status(feed, "connecting", "Socket open; awaiting provider authentication.")

            def on_message(ws, raw):
                nonlocal delay
                try:
                    for item in _decode_messages(raw):
                        kind = item.get("T")
                        if kind == "success" and "authenticated" in str(item.get("msg", "")).lower():
                            state["authenticated"] = True
                            ws.send(json.dumps({"action": "subscribe", **channels(symbols)}))
                            _status(feed, "connected", f"Authenticated; subscribing to {len(symbols)} symbols.",
                                    symbols=len(symbols))
                        elif kind == "subscription":
                            state["subscribed"] = True
                            delay = RETRY_MIN_SECONDS
                            _status(feed, "connected", f"Subscribed to {len(symbols)} symbols.",
                                    symbols=len(symbols))
                        elif kind == "error":
                            _status(feed, "error", item.get("msg", "Provider stream error."),
                                    code=item.get("code"))
                        elif kind in {"b", "q", "t"}:
                            symbol = item.get("S")
                            if symbol:
                                save_stream_message(feed, symbol, kind, item)
                                _status(feed, "connected", f"Receiving {kind} updates.",
                                        symbols=len(symbols), last_message_at=item.get("t"))
                except Exception:
                    logger.exception("%s stream message handler failed", feed)

            def on_error(ws, error):
                logger.warning("%s websocket error: %s", feed, error)
                _status(feed, "error", error)

            def on_close(ws, code, reason):
                _status(feed, "disconnected", f"Socket closed ({code}): {reason or 'no reason supplied'}")

            app = websocket.WebSocketApp(
                url, header=headers, on_open=on_open, on_message=on_message,
                on_error=on_error, on_close=on_close,
            )
            app.run_forever(ping_interval=20, ping_timeout=10)
            raise RuntimeError("WebSocket connection ended.")
        except Exception as exc:
            _status(feed, "reconnecting", exc)
            logger.warning("%s stream reconnecting in %ss: %s", feed, delay, exc)
            time.sleep(delay)
            delay = min(RETRY_MAX_SECONDS, delay * 2)


def _stock_symbols(key, secret):
    # Basic Alpaca equity subscriptions are limited; stream the most active 30
    # saved constituents while the REST scanner continues covering the full universe.
    try:
        limit = max(1, min(30, int(os.getenv("ALPACA_STOCK_STREAM_SYMBOL_LIMIT", "30"))))
    except (TypeError, ValueError):
        limit = 30
    rows = get_stock_snapshot()
    ranked = sorted(rows, key=lambda row: float(row.get("volume") or 0), reverse=True)
    symbols = [str(row.get("symbol") or "").strip() for row in ranked if row.get("symbol")]
    if not symbols:
        symbols = sorted(get_stock_universe().keys())
    return symbols[:limit]


def _event_symbols(key, secret):
    try:
        limit = max(1, min(500, int(os.getenv("ALPACA_EVENT_STREAM_SYMBOL_LIMIT", "100"))))
    except (TypeError, ValueError):
        limit = 100
    return _event_contract_symbols({
        "APCA-API-KEY-ID": key,
        "APCA-API-SECRET-KEY": secret,
    }, limit=limit)


def _start_worker(name, target, args):
    thread = threading.Thread(target=target, args=args, name=name, daemon=True)
    thread.start()


def start_market_streams():
    """Start both read-only streams once per web-service process."""
    global _started
    with _lock:
        if _started:
            return
        _started = True
    try:
        _credentials()
    except Exception as exc:
        _status("alpaca_stocks", "disabled", exc)
        _status("kalshi_event_contracts", "disabled", exc)
        logger.info("Market streams disabled: %s", exc)
        return

    _start_worker(
        "alpaca-stock-stream", _run_stream,
        ("alpaca_stocks", "wss://stream.data.alpaca.markets/v2/iex",
         lambda symbols: {"bars": symbols}, _stock_symbols),
    )
    _start_worker(
        "alpaca-kalshi-event-stream", _run_stream,
        ("kalshi_event_contracts", "wss://stream.data.alpaca.markets/v1/event_contracts/kalshi",
         lambda symbols: {"trades": symbols, "quotes": symbols}, _event_symbols),
    )

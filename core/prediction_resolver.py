"""Resolve saved AI forecasts using Kalshi's public, read-only market endpoint."""
import logging

from .kalshi import KalshiClient
from .storage import get_unresolved_predictions, resolve_prediction

logger = logging.getLogger(__name__)


def resolve_pending_predictions(max_markets=25):
    """Check a bounded batch; score only finalized YES/NO markets."""
    pending = get_unresolved_predictions(limit=max(1, min(int(max_markets), 100)))
    client = KalshiClient()
    checked = resolved = skipped = errors = 0
    try:
        for prediction in pending:
            try:
                market = client.get_market(prediction["ticker"])
                checked += 1
                status = str(market.get("status") or "").strip().lower()
                result = str(market.get("result") or "").strip().upper()
                if status in {"settled", "finalized"} and result in {"YES", "NO"}:
                    if resolve_prediction(prediction["id"], result):
                        resolved += 1
                else:
                    skipped += 1
            except Exception as exc:
                errors += 1
                logger.warning("Could not check settlement for %s: %s",
                               prediction.get("ticker"), exc)
    finally:
        client.close()
    return {"checked": checked, "resolved": resolved,
            "not_settled_or_nonbinary": skipped, "errors": errors}

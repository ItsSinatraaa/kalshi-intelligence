# Kalshi Market Intelligence

A Streamlit market-research dashboard with a conservative public-data collector and a paper-trade approval queue.

## Safety and scope
- **No live orders:** this project contains no live order-placement or account-trading methods.
- **Approval is paper-only:** approving a proposal does not send an order to Kalshi.
- **No forecasting:** the user supplies an independent YES probability and supporting evidence.
- **$250 simulation guardrails:** $5 maximum estimated loss per proposal, $15 absolute position-cost ceiling, and $50 maximum approved paper exposure. For a purchased binary contract, the full purchase cost plus fees can be lost, so the $5 loss cap is the tighter rule.
- Fee calculations are generic estimates. Verify current Kalshi fees, rules, order-book depth, and prices independently.

## Market-data behavior
- Each normal scan requests one page of up to 100 open markets from Kalshi's public `GET /markets` endpoint.
- Series-category data is stored separately and refreshed about once every 24 hours. A category-refresh failure does not discard a successfully retrieved market page.
- Collection runs in one background thread in the Render web service. Streamlit reruns read SQLite snapshots and do not call Kalshi.
- After HTTP 429 or connection failures, the collector uses bounded exponential backoff: approximately 30 seconds, 1 minute, 2 minutes, 5 minutes, then up to 15 minutes. A valid `Retry-After` header takes precedence, capped at one hour.
- Manual refresh cannot bypass an active retry window, and a second collection is not started while one is already running.
- The dashboard clearly indicates when it is showing an older snapshot.

## Deploy on Render
The included `render.yaml` configures a Docker web service and a 1 GB persistent disk mounted at `/app/data`. The database path is `/app/data/kalshi_intelligence.db`. The service is configured for production public market data (`KALSHI_ENV=prod`). Keep the persistent disk attached when deploying updates; deleting or replacing it can remove saved proposals and snapshots.

Set `DISCORD_WEBHOOK_URL` in Render's environment settings if Discord notifications are wanted. Never commit webhook URLs or other secrets to GitHub. Public market-data endpoints do not require an API key.

## Local run
```bash
python -m venv .venv
# Windows: .venv\\Scripts\\activate
# macOS/Linux: source .venv/bin/activate
pip install -r requirements.txt
streamlit run app.py
```

The local database defaults to `data/kalshi_intelligence.db`. Override `DATABASE_PATH` if needed.

# Kalshi Market Intelligence

A Streamlit market-research dashboard with a conservative public-data collector and a paper-trade approval queue.

## Safety and scope
- **No live orders:** this project contains no live order-placement or account-trading methods.
- **Approval is paper-only:** approving a proposal does not send an order to Kalshi.
- **AI research is advisory:** a deterministic screen ranks markets, then an optional evidence search and AI model produce a probability assessment for manual review. AI output is not a verified forecast.
- **No automatic execution:** AI research never places orders; every proposal requires your review and paper-only approval.
- **Funding plan:** $25 per month in intended trading contributions ($300 per year), separate from operating costs. This is a planning target only; the app does not transfer funds or automatically update a live Kalshi balance.
- **$50 starter simulation guardrails:** $1 maximum estimated loss per proposal, $3 maximum position cost, and $10 maximum total open paper exposure. The $50 paper starting balance is separate from the monthly contribution plan. For a purchased binary contract, the full purchase cost plus fees can be lost.
- Standard taker-fee estimates use Kalshi’s published 7% × contracts × price × (1 − price) formula, rounded up to the cent. Market-specific multipliers, fee-free series, maker fees, and actual fills can differ; verify the applicable series fee schedule and order preview.

## Market-data behavior
- Each normal scan requests one page of up to 100 open markets from Kalshi's public `GET /markets` endpoint.
- Series-category data is stored separately and refreshed about once every 24 hours. A category-refresh failure does not discard a successfully retrieved market page.
- Collection runs in one background thread in the Render web service. Streamlit reruns read SQLite snapshots and do not call Kalshi.
- After HTTP 429 or connection failures, the collector uses bounded exponential backoff: approximately 30 seconds, 1 minute, 2 minutes, 5 minutes, then up to 15 minutes. A valid `Retry-After` header takes precedence, capped at one hour.
- Manual refresh cannot bypass an active retry window, and a second collection is not started while one is already running.
- The dashboard clearly indicates when it is showing an older snapshot.

## Read-only stock scanner

The dashboard builds a large-cap stock universe from two independent public sources: State Street's daily SPY holdings workbook (an S&P 500 proxy) and BlackRock's iShares Nasdaq 100 ETF (IQQ) daily holdings CSV (a Nasdaq-100 proxy). These are ETF holdings, not guaranteed exact index constituents. Each source refreshes independently and is cached in memory: SPY for up to 24 hours, iShares IQQ for up to 6 hours. If one source is unreachable, the scanner continues using the last cached list or the other successful source; failed sources are retried after a 10-minute cooldown. Add `ALPACA_API_KEY` and `ALPACA_API_SECRET` as Render environment variables to enable prices. Alpaca supplies read-only stock snapshots approximately every 60 seconds. The scanner uses Alpaca's IEX feed; this is a single-exchange feed, not consolidated all-exchange SIP coverage. It uses batched REST snapshots, stores the latest successful snapshot in persistent SQLite, and does not submit stock orders.
## Live market streams

The web service can run two optional read-only Alpaca WebSocket workers when `ALPACA_API_KEY` and `ALPACA_API_SECRET` are configured:
- IEX stock minute bars for up to 30 of the most active saved SPY/Nasdaq-100 proxy constituents (the REST scanner continues covering the full universe).
- Kalshi event-contract trades and top-of-book quotes through Alpaca's event-contract stream. The worker requests active contract reference data and subscribes to a bounded set (100 symbols by default, configurable up to 500). Stock streaming defaults to 30 symbols to stay within the standard Alpaca equity WebSocket subscription allowance; the REST scanner still covers the full constituent list.

Latest stream events and connection health are persisted to SQLite. Reconnects use bounded exponential backoff. Existing REST collectors and snapshots remain the fallback; a stream outage does not disable market research. The streams are read-only and contain no order-submission code. Actual event-contract availability depends on the Alpaca account's market-data entitlements and symbol limits. The worker runs in the Render web-service process and therefore restarts with that service.

## Event probability calibration

For settled binary event-contract forecasts, the audit dashboard groups AI YES probabilities into 20-percentage-point bands and compares the average forecast probability with the observed YES settlement rate. This is a historical calibration diagnostic, not a guarantee about an individual contract. Small sample counts should be treated cautiously. Directional accuracy is calculated across all resolved saved event forecasts; the recent forecast table remains limited to the latest 100 rows.

## Stock recommendation validation

Saved BUY recommendations are queued for 5-, 20-, and 60-trading-session forward-return observations. The resolver uses Alpaca IEX daily bars and the entry quote captured when the research scan was saved. It measures market-price movement only; it is not a fill simulation and excludes commissions, spread, slippage, dividends, and taxes. Observations are displayed in the Equity Research History & Audit section and can be refreshed manually. The resolver is read-only and does not place orders.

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


## Hybrid AI research setup
The dashboard screens the saved market snapshot using minimum 24-hour volume and maximum YES spread. Manual evidence research remains available. Set `AUTO_RESEARCH_ENABLED=true` to start a background paper-only research worker that checks for new high-scoring candidates every two hours, skips tickers researched in the prior 12 hours, saves assessments, and may create a proposal in the approval queue. Automatic research is capped at one attempt per UTC day by default, and it can use that slot only before manual research begins; this protects the remaining daily capacity for manual research. Manual and automatic attempts still share the overall daily limit of four by default, and failed attempts count toward the cap. Override the total with `MAX_RESEARCH_PER_DAY` and the automatic cap with `MAX_AUTO_RESEARCH_PER_DAY` in Render. Automatic proposals require a REVIEW result with MEDIUM or HIGH confidence, positive estimated net EV of at least $0.25, and the starter $1 loss / $3 position-cost limits. Duplicate pending or paper-approved proposals for a ticker are suppressed. Discord alerts are sent when configured. The worker requires fresh market snapshots and never submits live orders. This limits request frequency, not a guaranteed dollar spend, because provider pricing and response sizes vary.

Configure these environment variables in Render to enable research:
- `TAVILY_API_KEY`: Tavily search API key for source discovery.
- `AI_API_KEY`: API key for an OpenAI-compatible chat-completions endpoint.
- `AI_MODEL`: model identifier supported by that endpoint.
- `AI_BASE_URL`: optional API base URL; defaults to `https://api.openai.com/v1`.
- Usage tracking stores provider-reported input/output tokens and per-request estimates in the persistent SQLite database. The dashboard shows UTC daily and monthly totals plus recent requests.
- For `gpt-4.1-mini`, estimates use standard rates of $0.40 per 1M uncached input tokens, $0.10 per 1M cached input tokens, and $1.60 per 1M output tokens. These rates can change; estimates are not a billing statement.
- For other models, set `AI_INPUT_PRICE_PER_MILLION` and `AI_OUTPUT_PRICE_PER_MILLION` in Render; optionally set `AI_CACHED_INPUT_PRICE_PER_MILLION`. Unconfigured models are recorded as unpriced rather than assigned an incorrect rate.

Set `AUTO_RESEARCH_ENABLED=true` only when API credentials and credits are ready; it defaults to off. The scheduled worker is deliberately capped to limit API spend. Research is not calibrated or validated against resolved markets. Treat all probabilities and EV estimates as unverified and review source links and resolution rules manually. No live order-placement functionality is included.


## Opportunity evaluation and validation
- Automated candidate selection compares YES and NO displayed asks against the AI fair-YES estimate and calculates estimated net expected value after the standard taker fee.
- Positive opportunities are ranked by estimated net expected value relative to estimated capital at risk, with a confidence adjustment. This is a screening heuristic, not a calibrated probability model.
- The ranking helper has unit tests for fee rounding, fee multipliers, confidence gating, and no-trade cases. Run them with `python -m unittest discover -s tests`.
- Historical backtesting is not yet available: the current database does not contain a complete time series of historical order books or independently verified outcome labels. Do not interpret paper proposals as evidence of a profitable strategy.
- The worker remains disabled unless `AUTO_RESEARCH_ENABLED=true`. All proposals remain paper-only; there is no live order endpoint or automatic execution path.

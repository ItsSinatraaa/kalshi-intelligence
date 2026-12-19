# Kalshi Market Intelligence — cloud starter

Research dashboard for Kalshi public markets, manual probability-based EV calculations, proposal approvals, SQLite history, and optional Discord alerts.

## Boundaries
This package does not place live orders. "Approve for PAPER tracking" is only a journal decision. It does not independently predict outcomes. The user supplies a probability estimate and supporting evidence. Fee calculations are generic estimates and must be checked against the current market-specific fee schedule.

## Local Windows setup
Use Python 3.12 for the cloud image and broad dependency compatibility. Your Python 3.15 install can remain.
```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
pip install -r requirements.txt
streamlit run app.py
```
If Python 3.12 is not installed, install it from https://www.python.org/downloads/.

## Render cloud deployment
1. Create a private GitHub repository and upload the contents of this folder.
2. Connect GitHub to Render.
3. Choose New > Blueprint and select the repository. Render reads `render.yaml`.
4. The blueprint provisions a Docker web service and persistent disk for the SQLite journal.
5. Add `DISCORD_WEBHOOK_URL` in Render Environment settings. Never commit the webhook URL.
6. Deploy and open the provided Render URL.

The selected Render service and disk may incur charges. Confirm current pricing. An always-on service is preferable for notifications; free services may sleep.

## Discord
Create an incoming webhook in a private Discord channel and add its URL as Render environment variable `DISCORD_WEBHOOK_URL`. Treat it as a password.

## Kalshi environment
Default is `KALSHI_ENV=demo`. Public market-data calls do not require an API key. This project intentionally has no authenticated order-submission implementation and does not need your private key.

## References
- https://docs.kalshi.com/welcome
- https://docs.kalshi.com/getting_started/making_your_first_request
- https://docs.kalshi.com/api-reference/market/get-markets
- https://docs.kalshi.com/api-reference/market/get-market-orderbook

## Before live trading is ever added
A separate implementation and test phase is required for Kalshi RSA-PSS authentication, demo order submission/cancellation, fresh order-book checks, expiring approvals, duplicate prevention, rate-limit handling, audit logs, hard loss/exposure limits, and an independent live-trading kill switch.


## API rate-limit protection

The dashboard caches market snapshots for five minutes, fetches at most two
200-market pages per refresh, spaces page requests, and retries HTTP 429 and
temporary 5xx responses with backoff. If Kalshi continues returning 429, wait
several minutes rather than repeatedly refreshing. Application logs include
rate-limit and request-failure diagnostics.


## Category coverage update

The scanner now fetches up to 10 pages (2,000 open markets) and joins each market to Kalshi's public `/series` catalog to obtain its authoritative series category. The category summary shows the distribution within the fetched snapshot. This is a bounded scan, not a guarantee that every open market on Kalshi has been loaded; pagination can be increased later if needed, subject to API rate limits.

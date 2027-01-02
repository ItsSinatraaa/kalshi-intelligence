import streamlit as st
import pandas as pd
from decimal import Decimal
from datetime import datetime, timezone
from core.config import KALSHI_ENV, BASE_URL
from core.analytics import market_row, evaluate
from core.storage import (init, log_scan, add_proposal, decide, get_proposals,
                          get_scans, get_market_snapshot, get_collector_status,
                          get_multivariate_market_snapshot, get_stream_status)
from core.collector import start_collector, request_refresh
from core.automation import start_automation
from core.discord_alerts import notify
from core.ai_research import screen_candidate, research_candidate
from core.storage import (save_ai_research, get_ai_research, get_ai_usage_summary,
                          get_prediction_performance, get_daily_research_usage,
                          get_equity_research_performance)
from core.prediction_resolver import resolve_pending_predictions
from core.kalshi import KalshiClient
from core.stock_scanner import start_stock_scanner
from core.market_streams import start_market_streams
from core.storage import get_stock_snapshot
from core.equity_research import run_equity_research_scan, parse_portfolio_positions
from core.equity_outcomes import (sync_equity_event_predictions,
    resolve_equity_event_predictions, get_equity_event_performance)
from core.stock_forward_outcomes import (sync_stock_forward_outcomes,
    resolve_stock_forward_outcomes, get_stock_forward_performance)

STARTING_BANKROLL = 50.00
MONTHLY_TRADING_CONTRIBUTION = 25.00
MAX_TRADE_LOSS = 1.00        # conservative 2% of the initial $50 paper bankroll
MAX_POSITION_COST = 3.00    # per-proposal hard cap including estimated fees
MAX_TOTAL_EXPOSURE = 10.00  # 20% of the initial $50 paper bankroll

st.set_page_config(page_title="Kalshi Intelligence", page_icon="📈", layout="wide")
init()
start_collector()
start_automation()
start_stock_scanner()
start_market_streams()
st.title("Kalshi Market Intelligence")
st.caption("Market research and paper-trade approval dashboard · No live orders are submitted")

# Stream status is informational; the existing REST collectors remain the fallback.
stream_status = get_stream_status()
status_cols = st.columns(2)
for col, feed, label in [
    (status_cols[0], "alpaca_stocks", "Stock stream (IEX)"),
    (status_cols[1], "kalshi_event_contracts", "Kalshi event-contract stream"),
]:
    state = stream_status.get(feed, {}).get("state", "starting")
    message = stream_status.get(feed, {}).get("message", "Waiting for stream worker.")
    with col:
        if state == "connected":
            st.success(f"{label}: connected")
        elif state in {"disabled", "error", "reconnecting"}:
            st.warning(f"{label}: {state} · {message}")
        else:
            st.info(f"{label}: {state} · {message}")


with st.sidebar:
    st.subheader("Connection")
    st.write(f"Environment: **{KALSHI_ENV.upper()}**")
    st.caption(BASE_URL)
    min_volume = st.number_input("Minimum 24h volume", min_value=0.0, value=0.0, step=10.0)
    max_spread = st.slider("Maximum YES spread (¢)", 1, 50, 20)
    if st.button("Request market refresh", type="primary", use_container_width=True):
        ok, message = request_refresh()
        (st.success if ok else st.warning)(message)
        st.rerun()
    st.caption("The collector normally checks every 15 minutes. After a 429 or connection failure it uses bounded backoff (about 30 seconds, 1 minute, 2 minutes, then longer waits up to 15 minutes). A server Retry-After value is honored when supplied.")

saved_at, raw = get_market_snapshot()
# Exotics/multivariate markets are stored in their own slower-refreshing snapshot.
# Merge them into the same dashboard dataset so the category selector and scanner
# expose Exotics alongside the regular categories.
exotics_saved_at, exotics_attempted_at, exotics_raw = get_multivariate_market_snapshot()
raw = list(raw or [])
for market in (exotics_raw or []):
    item = dict(market)
    item["category"] = "Exotics"
    raw.append(item)
# De-duplicate by ticker while preserving the regular feed's copy if duplicated.
merged = {}
for market in raw:
    ticker = market.get("ticker")
    if ticker:
        merged.setdefault(ticker, market)
raw = list(merged.values())
collector = get_collector_status() or {"state": "starting", "message": "Collector is starting."}
if raw:
    try:
        saved_dt = datetime.fromisoformat(saved_at.replace("Z", "+00:00"))
        age_minutes = max(0, int((datetime.now(timezone.utc) - saved_dt).total_seconds() / 60))
    except Exception:
        age_minutes = None
    if collector.get("state") == "ok":
        st.success(f"Saved market snapshot available · {len(raw)} markets · {age_minutes if age_minutes is not None else 'unknown'} minutes old")
    elif collector.get("state") == "rate_limited":
        st.warning(f"Kalshi rate limit active. Showing the last saved snapshot ({age_minutes if age_minutes is not None else 'unknown'} minutes old). Verify all prices independently.")
    elif collector.get("state") == "error":
        st.warning(f"Collector issue: {collector.get('message', 'Unknown error')} Showing last saved snapshot ({age_minutes if age_minutes is not None else 'unknown'} minutes old).")
    else:
        st.info(f"Market snapshot loaded · {age_minutes if age_minutes is not None else 'unknown'} minutes old.")
else:
    st.warning(collector.get("message", "Waiting for the first market snapshot."))
    st.info("The collector makes one small market-list request per scan. Series categories are cached separately and refreshed at most once per day, so a category lookup failure cannot discard a successful market snapshot.")
    raw = []

# Report the separate Exotics feed explicitly. Its markets are merged above when
# present, and an empty cache remains visible as a feed-health issue, not a UI mystery.
try:
    exotics_age_minutes = None
    if exotics_saved_at:
        exotics_dt = datetime.fromisoformat(exotics_saved_at.replace("Z", "+00:00"))
        exotics_age_minutes = max(0, int((datetime.now(timezone.utc) - exotics_dt).total_seconds() / 60))
except Exception:
    exotics_age_minutes = None
st.subheader("Exotics / multivariate feed")
ex1, ex2 = st.columns(2)
ex1.metric("Open Exotics markets", f"{len(exotics_raw or []):,}")
ex2.metric("Last successful Exotics snapshot", f"{exotics_age_minutes} min ago" if exotics_age_minutes is not None else "Not yet available")
if exotics_raw:
    st.success(f"Exotics feed contains {len(exotics_raw):,} saved markets.")
else:
    st.warning(f"No tradable Exotics markets are currently saved. Last attempt: {exotics_attempted_at or 'No recorded attempt'}. The collector retries an empty or failed Exotics feed separately.")

df = pd.DataFrame([market_row(m) for m in raw])
if df.empty:
    st.warning("No open markets were present in the saved snapshot. The stock research section can still run.")
    df = pd.DataFrame(columns=[
        "ticker", "title", "category", "yes_bid", "yes_ask", "no_bid", "no_ask",
        "spread_cents", "volume_24h", "open_interest", "close_time", "rules",
    ])
view = df[(df.volume_24h >= min_volume) & (df.spread_cents.isna() | (df.spread_cents <= max_spread))]
# Build the selector from the complete snapshot, not the volume/spread-filtered view.
# Otherwise a category whose markets currently fail those filters disappears from the menu.
available_categories = sorted(df["category"].dropna().astype(str).unique().tolist())
category_options = ["All categories"] + sorted(set(available_categories + ["Exotics"]))
default_category = "Exotics" if exotics_raw else "All categories"
selected_category = st.sidebar.selectbox("Category view", category_options, index=category_options.index(default_category))
if selected_category != "All categories":
    view = view[view.category == selected_category]
proposals = get_proposals()
pending = sum(p["status"] == "PENDING" for p in proposals)
approved_exposure = sum(float(p.get("max_cost") or 0) for p in proposals if p["status"] == "APPROVED_FOR_PAPER")
reserved_exposure = sum(float(p.get("max_cost") or 0) for p in proposals if p["status"] in {"PENDING", "APPROVED_FOR_PAPER"})

m1, m2, m3, m4 = st.columns(4)
m1.metric("Open markets in snapshot", f"{len(df):,}")
m2.metric("Filtered markets", f"{len(view):,}")
m3.metric("Categories", f"{df.category.nunique():,}")
m4.metric("Pending approvals", pending)

st.subheader("Trading contribution and paper-account guardrails")
g1, g2, g3, g4 = st.columns(4)
g1.metric("Planned monthly contribution", f"${MONTHLY_TRADING_CONTRIBUTION:.2f}")
g2.metric("Starting paper balance", f"${STARTING_BANKROLL:.2f}")
g3.metric("Max loss per proposal", f"${MAX_TRADE_LOSS:.2f}")
g4.metric("Max total open exposure", f"${MAX_TOTAL_EXPOSURE:.2f}")
st.metric("Current pending + approved paper exposure", f"${reserved_exposure:.2f}")
st.caption("The $25 monthly contribution is a funding target only; this dashboard does not transfer money or automatically add deposits to a Kalshi account or paper balance. The $50 starting balance is a separate simulation setting. For a purchased binary contract, the full purchase cost plus fees can be lost. Paper approvals do not place live orders.")

st.subheader("All-category market scanner")
st.caption("This snapshot contains up to 1,000 open markets per collection cycle, not necessarily the entire Kalshi catalog. Category labels are joined from a separately cached series catalog (refreshed about once per day). Snapshot prices are not a live order book.")
category_counts = view["category"].value_counts().rename_axis("Category").reset_index(name="Markets")
if selected_category == "All categories" and "Exotics" not in set(category_counts.get("Category", [])):
    category_counts = pd.concat([category_counts, pd.DataFrame([{"Category": "Exotics", "Markets": 0}])], ignore_index=True)
st.dataframe(category_counts, use_container_width=True, hide_index=True)
st.dataframe(view[["ticker", "title", "category", "yes_bid", "yes_ask", "no_bid", "no_ask", "spread_cents", "volume_24h", "open_interest", "close_time"]],
             use_container_width=True, hide_index=True,
             column_config={"yes_bid": st.column_config.NumberColumn(format="$%.3f"),
                            "yes_ask": st.column_config.NumberColumn(format="$%.3f"),
                            "no_bid": st.column_config.NumberColumn(format="$%.3f"),
                            "no_ask": st.column_config.NumberColumn(format="$%.3f"),
                            "spread_cents": st.column_config.NumberColumn(format="%.1f¢")})

st.divider()
st.subheader("Stock universe scanner · SPY + iShares Nasdaq 100")
st.caption("Universe combines State Street SPY daily holdings (an S&P 500 proxy) with BlackRock iShares IQQ holdings (a Nasdaq-100 proxy). Each source refreshes independently, so an IQQ holdings outage does not block SPY scanning. Prices come from Alpaca IEX snapshots about every 60 seconds; IEX is one exchange, not consolidated SIP coverage. Read-only; no stock orders are placed.")
stock_rows = get_stock_snapshot()
if stock_rows:
    stocks_df = pd.DataFrame(stock_rows)
    scanned_values = stocks_df["scanned_at"].dropna()
    latest_stock_scan = scanned_values.max() if not scanned_values.empty else "unknown"
    index_membership = stocks_df["indices"].fillna("")
    spy_count = int(index_membership.str.contains("SPY holdings", regex=False).sum())
    nasdaq_count = int(index_membership.str.contains("IQQ holdings (Nasdaq-100 proxy)", regex=False).sum())
    s1, s2, s3, s4 = st.columns(4)
    s1.metric("Stocks scanned", f"{len(stocks_df):,}")
    s2.metric("SPY proxy stocks", f"{spy_count:,}")
    s3.metric("Nasdaq-100 proxy stocks", f"{nasdaq_count:,}")
    s4.metric("Advancers / decliners", f"{int((stocks_df['change_pct'] > 0).sum()):,} / {int((stocks_df['change_pct'] < 0).sum()):,}")
    if nasdaq_count == 0:
        st.warning("iShares Nasdaq-100 holdings are currently unavailable. The scanner is operating with SPY holdings only.")
    st.caption(f"Last successful stock scan: {latest_stock_scan} · Feed: IEX")
    movers = stocks_df.dropna(subset=["change_pct"]).sort_values("change_pct", ascending=False)
    gainers, losers = st.columns(2)
    with gainers:
        st.markdown("**Top gainers**")
        st.dataframe(movers.head(10)[["symbol","indices","price","change_pct","volume","volume_ratio"]],
                     use_container_width=True, hide_index=True,
                     column_config={"price": st.column_config.NumberColumn(format="$%.2f"),
                                    "change_pct": st.column_config.NumberColumn(format="%.2f%%"),
                                    "volume_ratio": st.column_config.NumberColumn(format="%.2fx")})
    with losers:
        st.markdown("**Top decliners**")
        st.dataframe(movers.tail(10).sort_values("change_pct")[["symbol","indices","price","change_pct","volume","volume_ratio"]],
                     use_container_width=True, hide_index=True,
                     column_config={"price": st.column_config.NumberColumn(format="$%.2f"),
                                    "change_pct": st.column_config.NumberColumn(format="%.2f%%"),
                                    "volume_ratio": st.column_config.NumberColumn(format="%.2fx")})
    st.markdown("**Highest relative volume**")
    volume_df = stocks_df.dropna(subset=["volume_ratio"]).sort_values("volume_ratio", ascending=False).head(20)
    st.dataframe(volume_df[["symbol","indices","price","change_pct","volume","volume_ratio"]],
                 use_container_width=True, hide_index=True,
                 column_config={"price": st.column_config.NumberColumn(format="$%.2f"),
                                "change_pct": st.column_config.NumberColumn(format="%.2f%%"),
                                "volume_ratio": st.column_config.NumberColumn(format="%.2fx")})
    with st.expander("Full stock universe snapshot"):
        st.dataframe(stocks_df[["symbol","indices","price","change_pct","volume","volume_ratio","high","low","timestamp","feed"]],
                     use_container_width=True, hide_index=True)
else:
    st.info("No successful stock snapshot yet. Check the latest “Stock scan unavailable” entry in Render application logs. The scanner can operate with SPY holdings while iShares Nasdaq-100 holdings are unavailable.")

st.divider()
st.subheader("One-click Equity Research · Stocks, ETFs and Kalshi")
st.caption(
    "Scans the existing SPY/Nasdaq-100 stock universe, active Kalshi equity/index perpetual futures, "
    "and equity-related event contracts in the saved Kalshi market snapshot. The research shortlist is "
    "bounded to control API usage; it is not a scan of every U.S.-listed security."
)
with st.expander("Portfolio context (optional)", expanded=True):
    portfolio_text = st.text_area(
        "Positions you currently hold",
        key="equity_portfolio_positions",
        height=110,
        placeholder="AAPL, 2, 195.00\nNVDA, 1, 140.00",
        help="Enter one holding per line as TICKER, SHARES, AVERAGE_COST. Leave blank if you do not want to provide holdings.",
    )
    st.caption(
        "Holdings are entered manually for this scan. Blank input means your positions are unknown, "
        "not that your portfolio is empty. The scan does not infer your available cash or affordability."
    )
portfolio_positions, portfolio_errors = parse_portfolio_positions(portfolio_text)
if portfolio_errors:
    for portfolio_error in portfolio_errors:
        st.warning(portfolio_error)
elif portfolio_positions:
    st.caption(f"{len(portfolio_positions)} holding(s) supplied for portfolio-overlap checks.")
if st.button(
    "Run Full Market Scan",
    type="primary",
    disabled=(not stock_rows or bool(portfolio_errors)),
    key="run_full_equity_scan",
):
    with st.spinner("Screening stocks and Kalshi markets, retrieving evidence, and running one combined AI assessment..."):
        try:
            equity_scan = run_equity_research_scan(
                stock_rows,
                raw,
                portfolio_positions=portfolio_positions,
            )
            st.session_state["latest_equity_scan"] = equity_scan
            st.success(
                f"Research complete · {len(equity_scan['stock_candidates'])} stock candidates · "
                f"{len(equity_scan['perps_markets'])} equity/index Perps markets · "
                f"{len(equity_scan['event_contracts'])} equity-related event contracts."
            )
        except Exception as exc:
            st.error(f"Full market scan could not complete: {exc}")
latest_equity_scan = st.session_state.get("latest_equity_scan")
if latest_equity_scan:
    equity_assessment = latest_equity_scan.get("assessment", {})
    st.caption(
        f"Last scan: {latest_equity_scan.get('scanned_at', 'unknown')} · "
        f"Underlying stock snapshot rows: {latest_equity_scan.get('stocks_screened', 0):,} · "
        f"AI research attempts: {latest_equity_scan.get('quota', {}).get('attempts', 'unknown')}/"
        f"{latest_equity_scan.get('quota', {}).get('limit', 'unknown')} for the UTC day."
    )
    if latest_equity_scan.get("perps_warning"):
        st.warning(latest_equity_scan["perps_warning"])
    if equity_assessment.get("market_overview"):
        st.markdown("**Market overview**")
        st.write(equity_assessment["market_overview"])

    st.markdown("**Best stock / ETF candidates**")
    stock_recommendations = equity_assessment.get("best_stock_buys") or []
    if stock_recommendations:
        stock_result_df = pd.DataFrame(stock_recommendations)
        stock_columns = [
            column for column in (
                "ticker", "action", "confidence", "time_horizon", "thesis",
                "portfolio_fit", "catalysts", "risks",
            ) if column in stock_result_df.columns
        ]
        st.dataframe(stock_result_df[stock_columns], use_container_width=True, hide_index=True)
    else:
        st.info("The AI did not return any validated stock candidates. This can be the correct result when evidence is insufficient.")

    st.markdown("**Kalshi equity / index perpetual futures**")
    perps_recommendations = equity_assessment.get("kalshi_perps") or []
    if perps_recommendations:
        perps_result_df = pd.DataFrame(perps_recommendations)
        perps_columns = [
            column for column in ("ticker", "underlying_ticker", "direction", "confidence", "thesis", "risks")
            if column in perps_result_df.columns
        ]
        st.dataframe(perps_result_df[perps_columns], use_container_width=True, hide_index=True)
    else:
        st.info("No validated equity/index Perps direction was returned, or the Perps market-data endpoint was unavailable.")

    st.markdown("**Kalshi stock-market event contracts**")
    event_recommendations = equity_assessment.get("kalshi_event_contracts") or []
    if event_recommendations:
        event_result_df = pd.DataFrame(event_recommendations)
        event_columns = [
            column for column in (
                "ticker", "side", "confidence", "estimated_yes_probability",
                "displayed_side_ask", "estimated_fee_per_contract",
                "estimated_net_edge_cents", "thesis", "risks",
            ) if column in event_result_df.columns
        ]
        st.dataframe(event_result_df[event_columns], use_container_width=True, hide_index=True)
        st.caption(
            "Event-contract edge is calculated from the displayed ask and the project's generic fee estimate. "
            "A non-positive fee-adjusted edge is automatically changed to NO_TRADE. Quotes are snapshots, not executable guarantees."
        )
    else:
        st.info("No validated stock/index event-contract opportunities were returned.")

    portfolio_assessment = equity_assessment.get("portfolio_assessment") or {}
    st.markdown("**Portfolio fit and concentration checks**")
    for label, key in (
        ("Positions recognized", "known_positions"),
        ("Concentration risks", "concentration_risks"),
        ("Overlapping exposures", "overlapping_exposures"),
        ("Missing information", "missing_information"),
    ):
        values = portfolio_assessment.get(key) or []
        if values:
            st.markdown(f"**{label}**")
            for value in values:
                st.write(f"• {value}")
    for label, key in (("Reasons to stay out", "no_trade_reasons"), ("Data limitations", "data_limitations")):
        values = equity_assessment.get(key) or []
        if values:
            st.markdown(f"**{label}**")
            for value in values:
                st.write(f"• {value}")

    st.markdown("**Research evidence**")
    for source in latest_equity_scan.get("evidence") or []:
        source_title = source.get("title") or source.get("url")
        source_url = source.get("url")
        if source_title and source_url:
            st.markdown(f"- [{source_title}]({source_url})")
    st.caption(
        "One full scan uses one attempt from the existing shared daily AI research quota and one combined AI model call. "
        "It is research only: no stock orders or Kalshi orders are submitted. Stock rankings start from one-day "
        "price/volume activity and are not a substitute for a full fundamental data feed."
    )
else:
    if not stock_rows:
        st.info("The full research scan becomes available after the stock scanner saves its first successful Alpaca snapshot.")

st.divider()
st.subheader("Equity Research History & Audit")
equity_history = get_equity_research_performance(limit=100)
h1, h2, h3, h4 = st.columns(4)
h1.metric("Saved scans", f'{len(equity_history["scans"]):,}')
h2.metric("Saved stock signals", f'{equity_history["stocks"]:,}')
h3.metric("Saved Kalshi Perps signals", f'{equity_history["perps"]:,}')
h4.metric("Saved event-contract signals", f'{equity_history["events"]:,}')
st.caption(
    "Every completed one-click scan is now saved with its timestamp, recommendation, confidence, "
    "entry quote where available, thesis, and source links. This is the audit baseline; outcome "
    "scores will only be displayed once reliable follow-up price/settlement observations are recorded."
)
if equity_history["signals"]:
    st.markdown("**Recent recorded recommendations**")
    st.dataframe(pd.DataFrame(equity_history["signals"]), use_container_width=True, hide_index=True)
if equity_history["scans"]:
    st.markdown("**Recent scan runs**")
    st.dataframe(pd.DataFrame(equity_history["scans"]), use_container_width=True, hide_index=True)
else:
    st.info("No completed one-click equity scans have been recorded yet. The next completed scan will appear here.")

st.markdown("**Kalshi event-contract outcome tracking**")
st.caption("Eligible YES/NO recommendations are compared with Kalshi's official finalized settlement result. NO_TRADE signals and non-binary/void outcomes are not scored.")
if st.button("Refresh equity event settlements"):
    with st.spinner("Checking official Kalshi settlement results..."):
        try:
            added = sync_equity_event_predictions()
            update = resolve_equity_event_predictions(max_markets=100)
            st.success(
                f"New forecasts queued: {added} · checked: {update['checked']} · "
                f"newly resolved: {update['resolved']} · pending/non-binary: "
                f"{update['not_settled_or_nonbinary']} · errors: {update['errors']}."
            )
        except Exception as exc:
            st.error(f"Event outcome refresh failed: {exc}")
event_performance = get_equity_event_performance()
e1, e2, e3, e4 = st.columns(4)
e1.metric("Event forecasts", f"{event_performance['total']:,}")
e2.metric("Settled", f"{event_performance['resolved']:,}")
e3.metric("Awaiting settlement", f"{event_performance['outstanding']:,}")
e4.metric("Mean Brier score", f"{event_performance['mean_brier']:.3f}" if event_performance["mean_brier"] is not None else "Not available")
event_accuracy = event_performance["directional_accuracy"]
st.metric("Event directional accuracy (50% threshold)",
          f"{event_accuracy:.1%}" if event_accuracy is not None else "Not available")
if event_performance.get("calibration_buckets"):
    st.markdown("**How well AI likelihood percentages match actual YES outcomes**")
    st.caption("Each row groups settled forecasts by the probability the AI assigned to YES. If forecasts labeled around 60% YES are well calibrated, roughly 60% of those contracts should eventually settle YES. Small samples can vary substantially.")
    calibration_df = pd.DataFrame(event_performance["calibration_buckets"])
    calibration_df["Average AI YES likelihood"] = calibration_df["Average AI YES likelihood"].map(lambda value: f"{value:.1%}")
    calibration_df["Actual YES rate"] = calibration_df["Actual YES rate"].map(lambda value: f"{value:.1%}")
    st.dataframe(calibration_df, use_container_width=True, hide_index=True)
if event_performance["forecasts"]:
    event_forecast_df = pd.DataFrame(event_performance["forecasts"])
    st.dataframe(event_forecast_df, use_container_width=True, hide_index=True)

st.markdown("**Stock recommendation forward-return tracking**")
st.caption("BUY recommendations are measured against the saved entry quote at the 5th, 20th and 60th completed trading-session close after the signal date. Returns are observational, not simulated fills; fees and slippage are not included.")
if st.button("Refresh stock forward returns"):
    with st.spinner("Checking Alpaca daily bars for mature stock recommendations..."):
        try:
            queued = sync_stock_forward_outcomes()
            update = resolve_stock_forward_outcomes(max_symbols=50)
            st.success(
                f"New horizon records queued: {queued} · symbols checked: "
                f"{update['symbols_checked']} · outcomes resolved: {update['resolved']} · "
                f"errors: {update['errors']}."
            )
        except Exception as exc:
            st.error(f"Stock outcome refresh failed: {exc}")
stock_performance = get_stock_forward_performance()
if stock_performance["horizons"]:
    st.dataframe(pd.DataFrame(stock_performance["horizons"]), use_container_width=True, hide_index=True)
if stock_performance["recent"]:
    st.markdown("**Recent stock outcome observations**")
    st.dataframe(pd.DataFrame(stock_performance["recent"]), use_container_width=True, hide_index=True)

st.divider()
st.subheader("Hybrid AI research")
st.caption("The deterministic screen ranks markets first. When AUTO_RESEARCH_ENABLED=true, a background worker may research up to one candidate per UTC day and can create paper-only proposals for your approval. Automatic research cannot consume the manual research allowance. No live orders are placed.")
research_limit = int(__import__("os").getenv("MAX_RESEARCH_PER_DAY", "4"))
research_usage = get_daily_research_usage(research_limit)
q1, q2, q3, q4 = st.columns(4)
q1.metric("Daily research attempts", f'{research_usage["attempts"]}/{research_usage["limit"]}')
q2.metric("Manual attempts", research_usage["manual"])
q3.metric("Automatic attempts", research_usage["automatic"])
q4.metric("Attempts remaining", research_usage["remaining"])
st.caption(
    f'Research quota resets at 00:00 UTC ({research_usage["day"]}). The daily limit remains '
    f'{research_usage["limit"]} total attempts. Automatic research is capped at '
    f'{research_usage["automatic_limit"]} attempt(s)/day and only uses capacity before manual '
    'research starts, preserving the rest for your scans. Manual research takes priority.'
)
if research_usage["recent"]:
    st.markdown("**Today's research attempts**")
    attempt_df = pd.DataFrame(research_usage["recent"])
    attempt_df["source"] = attempt_df["source"].str.title()
    st.dataframe(attempt_df, use_container_width=True, hide_index=True)
screened = []
for market in raw:
    candidate = screen_candidate(market, min_volume=min_volume, max_spread_cents=max_spread)
    if candidate:
        screened.append(candidate)
screened.sort(key=lambda item: item["screen_score"], reverse=True)
st.write(f"{len(screened):,} markets passed the initial liquidity and spread screen.")
if screened:
    shortlist = screened[:25]
    chosen_research = st.selectbox(
        "Research a shortlisted market",
        shortlist,
        format_func=lambda x: f'{x["ticker"]} · {x["title"][:100]}',
        help="No probability is shown until AI research has assessed the selected contract.",
        key="ai_research_market",
    )
    st.caption("Markets are ordered by screening priority. A YES likelihood percentage is only shown after the AI has researched that specific contract.")
    event_details = None
    event_ticker = chosen_research.get("event_ticker")
    if event_ticker:
        try:
            event_client = KalshiClient()
            try:
                event_details = event_client.get_event(event_ticker)
            finally:
                event_client.close()
        except Exception as exc:
            st.caption(f"Event details unavailable for {event_ticker}: {type(exc).__name__}")
    event_name = (event_details or {}).get("title") or chosen_research.get("event_title")
    event_subtitle = (event_details or {}).get("sub_title") or (event_details or {}).get("subtitle")
    if event_name or event_subtitle:
        st.info("Market context: " + " · ".join(str(x) for x in [chosen_research.get("category"), event_name, event_subtitle, chosen_research.get("title")] if x))
    else:
        st.info("Market context: " + " · ".join(str(x) for x in [chosen_research.get("category"), chosen_research.get("title")] if x) + (f" · Event ticker: {event_ticker}" if event_ticker else ""))
    if st.button("Run AI research on this market", type="primary"):
        with st.spinner("Searching evidence and evaluating the market..."):
            try:
                research_market = dict(chosen_research)
                if event_name:
                    research_market["event_title"] = event_name
                if event_subtitle:
                    research_market["event_subtitle"] = event_subtitle
                research = research_candidate(research_market, source="manual")
                save_ai_research(research)
                st.session_state["latest_ai_research"] = research
            except Exception as exc:
                st.error(f"AI research could not complete: {exc}")
    latest_research = st.session_state.get("latest_ai_research")
    if latest_research:
        assessment = latest_research.get("assessment", {})
        fair_yes = assessment.get("fair_yes")
        decision = assessment.get("decision", "PASS")
        confidence = assessment.get("confidence", "LOW")
        market_yes = latest_research.get("screen", {}).get("midpoint")
        st.markdown(f"**AI assessment: {decision} · {confidence} confidence**")
        if fair_yes is not None:
            ai_yes = float(fair_yes)
            ai_no = 1.0 - ai_yes
            st.metric("AI likelihood of YES", f"{ai_yes:.0%}", f"{ai_no:.0%} likelihood of NO")
            if market_yes is not None:
                difference_pp = (ai_yes - float(market_yes)) * 100
                st.caption(f"Market midpoint: {float(market_yes):.0%} YES · AI estimate is {difference_pp:+.1f} percentage points versus the market.")
            st.write(assessment.get("summary", "No short explanation returned."))
        else:
            st.info("No usable AI probability. The system passed on this market because the evidence or resolution details were insufficient.")
        with st.expander("Why the AI reached this assessment", expanded=False):
            for heading, key in [("Supporting facts", "supporting_facts"), ("Counterarguments", "counterarguments"), ("Uncertainties", "uncertainties"), ("Resolution risks", "resolution_risks")]:
                values = assessment.get(key) or []
                if values:
                    st.markdown(f"**{heading}**")
                    for value in values:
                        st.write(f"• {value}")
        with st.expander("Research sources", expanded=False):
            for source in latest_research.get("evidence", []):
                st.markdown(f'- [{source.get("title") or source.get("url")}]({source.get("url")})')
else:
    st.info("No markets currently meet the screening thresholds. Adjust minimum volume or maximum spread in the sidebar if appropriate.")
history = get_ai_research(10)
if history:
    st.markdown("**Recent AI research runs**")
    st.dataframe(pd.DataFrame([{k: row.get(k) for k in ("researched", "ticker", "decision", "fair_yes", "confidence")} for row in history]), use_container_width=True, hide_index=True)

st.divider()
st.subheader("Prediction Performance")
st.caption("Only AI research runs marked REVIEW with a valid YES probability are recorded. Scores are calculated only after Kalshi reports a finalized YES or NO result. Closed, void, and unresolved markets are excluded.")
if st.button("Refresh settled outcomes"):
    with st.spinner("Checking saved forecasts against Kalshi settlement results..."):
        try:
            settlement_update = resolve_pending_predictions(max_markets=100)
            st.success(
                f"Checked {settlement_update['checked']} markets · "
                f"newly resolved {settlement_update['resolved']} · "
                f"not yet binary-settled {settlement_update['not_settled_or_nonbinary']} · "
                f"errors {settlement_update['errors']}."
            )
        except Exception as exc:
            st.error(f"Settlement refresh failed: {exc}")
performance = get_prediction_performance()
p1, p2, p3, p4 = st.columns(4)
p1.metric("Recorded forecasts", f"{performance['total']:,}")
p2.metric("Officially resolved", f"{performance['resolved']:,}")
p3.metric("Awaiting settlement", f"{performance['outstanding']:,}")
p4.metric("Mean Brier score", f"{performance['mean_brier']:.3f}" if performance["mean_brier"] is not None else "Not available")
accuracy = performance.get("directional_accuracy")
st.metric("Directional accuracy (50% threshold)",
          f"{accuracy:.1%}" if accuracy is not None else "Not available")
st.caption("Brier score measures probability error; lower is better (0 is perfect). Directional accuracy classifies forecasts at 50%. Early results may be statistically weak until more markets settle.")
if performance["confidence_groups"]:
    st.markdown("**Resolved performance by AI confidence**")
    st.dataframe(pd.DataFrame(performance["confidence_groups"]), use_container_width=True, hide_index=True)
forecast_rows = performance["forecasts"]
if forecast_rows:
    forecast_df = pd.DataFrame(forecast_rows)
    forecast_df["predicted_yes"] = forecast_df["predicted_yes"].map(lambda value: f"{value:.1%}")
    forecast_df["brier_score"] = forecast_df["brier_score"].map(
        lambda value: None if pd.isna(value) else round(float(value), 4)
    )
    st.dataframe(forecast_df[["predicted_at", "ticker", "title", "predicted_yes",
                              "confidence", "outcome", "resolved_at", "brier_score"]],
                 use_container_width=True, hide_index=True)
else:
    st.info("No eligible AI forecasts have been recorded yet. New REVIEW assessments will appear here automatically.")

st.markdown("**OpenAI API usage and estimated cost**")
usage = get_ai_usage_summary()
day_usage = usage["day"]
month_usage = usage["month"]

def _money(value):
    return "Not available" if value is None else f"${float(value):.6f}"

u1, u2, u3, u4 = st.columns(4)
u1.metric("Today · estimated cost", _money(day_usage.get("estimated_cost_usd")))
u2.metric("Today · requests", f'{day_usage.get("requests", 0):,}')
u3.metric("This month · estimated cost", _money(month_usage.get("estimated_cost_usd")))
u4.metric("This month · requests", f'{month_usage.get("requests", 0):,}')
st.caption(
    f'Usage totals use UTC dates ({usage["utc_day"]} · {usage["utc_month"]}). '
    "Token counts come from the model API response. Cost is estimated from standard token rates; "
    "it is not a live balance or a billing statement."
)
if day_usage.get("unpriced") or month_usage.get("unpriced"):
    st.warning(
        f'{day_usage.get("unpriced", 0)} request(s) today and '
        f'{month_usage.get("unpriced", 0)} this month have no matching price configured. '
        "Set AI_INPUT_PRICE_PER_MILLION and AI_OUTPUT_PRICE_PER_MILLION in Render for other models."
    )
recent_usage = usage.get("recent") or []
if recent_usage:
    usage_df = pd.DataFrame(recent_usage)
    usage_df["estimated_cost_usd"] = usage_df["estimated_cost_usd"].map(
        lambda value: None if pd.isna(value) else round(float(value), 6)
    )
    st.dataframe(usage_df, use_container_width=True, hide_index=True)
else:
    st.info("No token-usage records yet. They will appear after the next successful AI model response.")

st.divider()
st.subheader("Build a trade proposal")
st.warning("Manual proposals require your own probability estimate and evidence. AI-generated proposals are research estimates, not verified forecasts. EV is an estimate, not a promise of profit.")
if not view.empty:
    options = view.to_dict("records")
    chosen = st.selectbox("Market", options, format_func=lambda x: f'{x["ticker"]} — {x["title"][:90]}')
    side = st.radio("Side", ["YES", "NO"], horizontal=True)
    ask = chosen["yes_ask"] if side == "YES" else chosen["no_ask"]
    fair = st.number_input("Your estimated probability of YES (%)", 0.0, 100.0, 55.0, 1.0) / 100
    qty = st.number_input("Contracts requested", min_value=1, max_value=10000, value=5, step=1)
    rationale = st.text_area("Evidence and rationale")
    if ask is None or not 0 < ask < 1:
        st.info("No valid displayed ask for this side in the saved snapshot.")
    else:
        requested = evaluate(side, Decimal(str(ask)), Decimal(str(fair)), int(qty))
        unit = evaluate(side, Decimal(str(ask)), Decimal(str(fair)), 1)
        max_qty_by_risk = int(Decimal(str(MAX_TRADE_LOSS)) / unit["max_cost"]) if unit["max_cost"] > 0 else 0
        max_qty_by_position = int(Decimal(str(MAX_POSITION_COST)) / unit["max_cost"]) if unit["max_cost"] > 0 else 0
        permitted_qty = max(0, min(max_qty_by_risk, max_qty_by_position))
        st.write(f"Maximum quantity under the $1 loss cap: **{permitted_qty} contract(s)** at this displayed ask.")
        if permitted_qty:
            permitted = evaluate(side, Decimal(str(ask)), Decimal(str(fair)), permitted_qty)
            a, b, c, d = st.columns(4)
            a.metric("Displayed ask", f"${ask:.3f}")
            b.metric("Net EV at requested size", f"${float(requested['net_ev']):+.2f}")
            c.metric("Estimated fee", f"${float(requested['fee']):.2f}")
            d.metric("Max cost at permitted size", f"${float(permitted['max_cost']):.2f}")
            st.caption("Fee is a generic estimate. Actual Kalshi fees depend on current fee schedules and market rules. Spread, liquidity, and execution price can change realized results.")
            if int(qty) > permitted_qty:
                st.warning(f"Requested size exceeds the $1 maximum-loss rule. Reduce to {permitted_qty} contract(s) or fewer.")
            if st.button("Save proposal for approval", type="primary", disabled=(int(qty) > permitted_qty or not rationale.strip())):
                if reserved_exposure + float(requested["max_cost"]) > MAX_TOTAL_EXPOSURE:
                    st.error(f"This would exceed the $10 total paper-exposure limit. Current pending/approved exposure: ${reserved_exposure:.2f}.")
                else:
                    pid = add_proposal({"ticker": chosen["ticker"], "title": chosen["title"], "side": side,
                        "entry": ask, "fair_yes": fair, "qty": int(qty), "gross": float(requested["gross_ev"]),
                        "fee": float(requested["fee"]), "net": float(requested["net_ev"]),
                        "max_cost": float(requested["max_cost"]), "rationale": rationale.strip()})
                    try:
                        notify(f"Kalshi proposal #{pid} needs review\n{chosen['ticker']} · {side} @ ${ask:.3f}\n{qty} contracts · estimated net EV ${float(requested['net_ev']):+.2f}\nNo order was placed.")
                    except Exception as exc:
                        st.warning(f"Saved, but Discord notification failed: {exc}")
                    st.success(f"Proposal #{pid} saved. No order was placed.")
        else:
            st.warning("Even one contract exceeds the $1 maximum-loss limit at this displayed ask and estimated fee. This proposal is blocked by the account guardrail.")

st.divider()
st.subheader("Approval queue")
for p in proposals:
    with st.expander(f'#{p["id"]} · {p["ticker"]} · {p["side"]} · {p["status"]}'):
        st.write(p["title"])
        st.write(f'Entry ${p["entry"]:.3f} · {p["qty"]} contracts · estimated max cost ${p["max_cost"]:.2f} · estimated net EV ${p["net"]:+.2f}')
        st.write(p["rationale"])
        if p["status"] == "PENDING":
            left, right = st.columns(2)
            if left.button("Approve for PAPER tracking", key=f'a{p["id"]}'):
                if approved_exposure + float(p["max_cost"]) > MAX_TOTAL_EXPOSURE:
                    st.error("Approving this would exceed the $10 paper exposure limit.")
                else:
                    decide(p["id"], "APPROVED_FOR_PAPER")
                    st.rerun()
            if right.button("Reject", key=f'r{p["id"]}'):
                decide(p["id"], "REJECTED")
                st.rerun()
        elif p["status"] == "APPROVED_FOR_PAPER":
            st.success("Approved for paper tracking only. No live order was placed.")

st.divider()
st.subheader("Recent scan history")
scans = get_scans()
if scans:
    st.dataframe(pd.DataFrame(scans), use_container_width=True, hide_index=True)
with st.expander("Security and limitations"):
    st.markdown("- No live order placement code is included.\n- Approval means paper-tracking approval only.\n- Public market data needs no API key.\n- Discord webhook secrets belong only in Render environment settings.\n- Market snapshots may be delayed or incomplete.\n- AI research is evidence-assisted and can be wrong; probability estimates are unverified until calibrated against resolved outcomes.\n- AI research requires TAVILY_API_KEY, AI_API_KEY, and AI_MODEL in the hosting environment.\n- This build does not guarantee positive returns.")

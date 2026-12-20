import streamlit as st, pandas as pd
from decimal import Decimal
from core.config import KALSHI_ENV, BASE_URL
from core.kalshi import KalshiClient
from core.analytics import market_row, evaluate
from core.storage import init, log_scan, add_proposal, decide, get_proposals, get_scans, save_market_snapshot, get_market_snapshot
from core.discord_alerts import notify

st.set_page_config(page_title="Kalshi Intelligence",page_icon="📈",layout="wide")
init()
st.title("Kalshi Market Intelligence")
st.caption("Cloud research dashboard · Approval workflow · No live orders are submitted")
with st.sidebar:
    st.subheader("Connection")
    st.write(f"Environment: **{KALSHI_ENV.upper()}**")
    st.caption(BASE_URL)
    min_volume=st.number_input("Minimum 24h volume",0.0, value=0.0, step=10.0)
    max_spread=st.slider("Maximum YES spread (¢)",1,50,20)
    refresh=st.button("Refresh open markets",type="primary",use_container_width=True)

# Cache snapshots for five minutes so reruns and browser refreshes do not
# repeatedly hit Kalshi's public API.
@st.cache_data(ttl=300, show_spinner=False)
def fetch():
    return KalshiClient().get_open_markets(max_pages=5)

if refresh:
    st.info("Market snapshots are cached for five minutes to protect the Kalshi API.")
try:
    with st.spinner("Loading open Kalshi markets..."):
        raw=fetch()
    save_market_snapshot(raw)
    st.success("Market data connected · live snapshot retrieved")
except Exception as e:
    import logging
    logging.getLogger(__name__).exception("Market-data load failed")
    saved_at, cached_raw = get_market_snapshot()
    if cached_raw:
        raw=cached_raw
        st.warning(f"Kalshi is temporarily unavailable ({type(e).__name__}). Showing the last saved market snapshot from {saved_at}. Prices may be stale; verify them before making any decision.")
    else:
        st.error(f"Kalshi request failed: {e}")
        if "429" in str(e):
            st.warning("Both available Kalshi production hosts are rate-limiting this server. No market snapshot has been saved yet. Wait before retrying.")
        else:
            st.info("Public market data requires no API key. Check Render Application Logs for details.")
        st.stop()

df=pd.DataFrame([market_row(m) for m in raw])
if df.empty: st.warning("No open markets returned."); st.stop()
log_scan(len(df),KALSHI_ENV)
view=df[(df.volume_24h>=min_volume)&(df.spread_cents.isna()|(df.spread_cents<=max_spread))]
pending=sum(x["status"]=="PENDING" for x in get_proposals())
a,b,c,d=st.columns(4)
a.metric("Open markets",f"{len(df):,}"); b.metric("Filtered",f"{len(view):,}")
c.metric("Categories",f"{df.category.nunique():,}"); d.metric("Pending approvals",pending)
st.subheader("All-category market scanner")
st.caption("Categories are joined from Kalshi's series catalog. This snapshot scans up to 500 open markets; the full catalog may contain more. Verify current order-book prices before any decision.")
category_counts = view["category"].value_counts().rename_axis("Category").reset_index(name="Markets")
st.subheader("Markets by category")
st.dataframe(category_counts, use_container_width=True, hide_index=True)
st.dataframe(view[["ticker","title","category","yes_bid","yes_ask","no_bid","no_ask",
                   "spread_cents","volume_24h","open_interest","close_time"]],
             use_container_width=True,hide_index=True,
             column_config={"yes_bid":st.column_config.NumberColumn(format="$%.3f"),
             "yes_ask":st.column_config.NumberColumn(format="$%.3f"),
             "no_bid":st.column_config.NumberColumn(format="$%.3f"),
             "no_ask":st.column_config.NumberColumn(format="$%.3f"),
             "spread_cents":st.column_config.NumberColumn(format="%.1f¢")})
st.divider()
st.subheader("Build a trade proposal")
st.warning("You provide the independent YES probability and supporting evidence. The application does not currently predict event outcomes.")
if not view.empty:
    options=view.to_dict("records")
    chosen=st.selectbox("Market",options,format_func=lambda x:f'{x["ticker"]} — {x["title"][:90]}')
    side=st.radio("Side",["YES","NO"],horizontal=True)
    ask=chosen["yes_ask"] if side=="YES" else chosen["no_ask"]
    fair=st.number_input("Your estimated probability of YES (%)",0.0,100.0,55.0,1.0)/100
    qty=st.number_input("Contracts",1,10000,5,1)
    rationale=st.text_area("Evidence and rationale")
    if ask is None or not 0<ask<1: st.info("No valid displayed ask for this side.")
    else:
        r=evaluate(side,Decimal(str(ask)),Decimal(str(fair)),int(qty))
        x,y,z,w=st.columns(4)
        x.metric("Displayed ask",f"${ask:.3f}"); y.metric("Gross EV",f"${float(r['gross_ev']):+.2f}")
        z.metric("Fee estimate",f"${float(r['fee']):.2f}"); w.metric("Net EV",f"${float(r['net_ev']):+.2f}")
        st.write(f"Estimated maximum cost: **${float(r['max_cost']):.2f}**")
        st.caption("Generic fee estimate only; actual fees depend on current market and order rules.")
        if st.button("Save proposal for approval",type="primary"):
            if not rationale.strip(): st.error("Add your evidence before saving.")
            else:
                pid=add_proposal({"ticker":chosen["ticker"],"title":chosen["title"],"side":side,
                    "entry":ask,"fair_yes":fair,"qty":int(qty),"gross":float(r["gross_ev"]),
                    "fee":float(r["fee"]),"net":float(r["net_ev"]),"max_cost":float(r["max_cost"]),
                    "rationale":rationale.strip()})
                try: notify(f"Kalshi proposal #{pid} needs review\\n{chosen['ticker']} · {side} @ ${ask:.3f}\\n{qty} contracts · estimated net EV ${float(r['net_ev']):+.2f}\\nNo order was placed.")
                except Exception as e: st.warning(f"Saved, but Discord notification failed: {e}")
                st.success(f"Proposal #{pid} saved. No order was placed.")

st.divider()
st.subheader("Approval queue")
for p in get_proposals():
    with st.expander(f'#{p["id"]} · {p["ticker"]} · {p["side"]} · {p["status"]}'):
        st.write(p["title"]); st.write(f'Entry ${p["entry"]:.3f} · {p["qty"]} contracts · estimated net EV ${p["net"]:+.2f}')
        st.write(p["rationale"])
        if p["status"]=="PENDING":
            left,right=st.columns(2)
            if left.button("Approve for PAPER tracking",key=f'a{p["id"]}'):
                decide(p["id"],"APPROVED_FOR_PAPER"); st.rerun()
            if right.button("Reject",key=f'r{p["id"]}'):
                decide(p["id"],"REJECTED"); st.rerun()
        elif p["status"]=="APPROVED_FOR_PAPER": st.success("Paper tracking only. No live order was placed.")
st.divider()
st.subheader("Recent scan history")
sc=get_scans()
if sc: st.dataframe(pd.DataFrame(sc),use_container_width=True,hide_index=True)
with st.expander("Security and limitations"):
    st.markdown("- No live order placement code is included.\\n- Approval means paper-tracking approval only.\\n- Public market data needs no API key.\\n- Put Discord webhook secrets only in Render environment settings.\\n- This build does not make independent probability forecasts.")

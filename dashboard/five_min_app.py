"""
Streamlit dashboard for the Penny Sniping strategy.
Run: streamlit run dashboard/five_min_app.py --server.port 8502
"""

import sys
import os
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import streamlit as st
import pandas as pd
from datetime import datetime
from config import settings
from storage.database import get_session, init_db
from storage.five_min_models import Alert, FiveMinTrade

init_db(settings.DB_PATH)

st.set_page_config(page_title="Penny Sniper", layout="wide")
st.title("PENNY SNIPER")

tab1, tab2, tab3, tab4 = st.tabs([
    "Settings", "Live Signals", "Shadow Stats", "Real Trading",
])


# ---- TAB 1: SETTINGS ----
with tab1:
    st.header("Strategy Settings")

    col1, col2, col3 = st.columns(3)
    col1.metric("MAX_BUY_PRICE", f"{settings.MAX_BUY_PRICE}")
    col1.metric("MIN_NET_PROFIT", f"{settings.MIN_NET_PROFIT_PERCENT}%")
    col1.metric("POSITION_SIZE", f"${settings.FIXED_POSITION_SIZE_USD}")

    col2.metric("SECONDS_BEFORE_EXPIRY", f"{settings.SECONDS_BEFORE_EXPIRY}s")
    col2.metric("MIN_CANDLE_BODY", f"${settings.MIN_CANDLE_BODY_USD:.0f}")
    col2.metric("MAX_SLIPPAGE", f"{settings.MAX_SLIPPAGE_PERCENT}%")

    col3.metric("REENTER", "ON" if settings.REENTER_ENABLED else "OFF")
    col3.metric("REENTER_DROP", f"{settings.REENTER_PRICE_DROP_PERCENT}%")
    col3.metric("Real trading", "ON" if settings.FIVE_MIN_REAL_TRADING else "OFF")

    st.divider()
    st.subheader("Fee Examples")
    fee_data = []
    for p in [0.90, 0.93, 0.95, 0.96, 0.97]:
        fee_pct = 0.25 * p * (1 - p) * 100
        gross = (1 - p) * settings.FIXED_POSITION_SIZE_USD
        fee_usd = gross * (fee_pct / 100)
        net = gross - fee_usd
        net_pct = (net / settings.FIXED_POSITION_SIZE_USD) * 100
        fee_data.append({
            "Buy Price": f"{p:.2f}",
            "Fee %": f"{fee_pct:.4f}%",
            "Gross $": f"${gross:.2f}",
            "Fee $": f"${fee_usd:.4f}",
            "Net $": f"${net:.2f}",
            "Net %": f"{net_pct:.2f}%",
        })
    st.dataframe(pd.DataFrame(fee_data), use_container_width=True, hide_index=True)


# ---- TAB 2: LIVE SIGNALS ----
with tab2:
    st.header("Live Signals (last 100)")

    session = get_session(settings.DB_PATH)
    alerts = (
        session.query(Alert)
        .order_by(Alert.timestamp.desc())
        .limit(100)
        .all()
    )
    session.close()

    if alerts:
        rows = []
        for a in alerts:
            rows.append({
                "Time": a.timestamp.strftime("%H:%M:%S") if a.timestamp else "",
                "Asset": a.asset,
                "Side": a.direction or "",
                "Threshold": f"${a.threshold:,.0f}" if a.threshold else "",
                "Binance": f"${a.binance_price:,.2f}" if a.binance_price else "",
                "Dist%": f"{a.distance_pct:.3f}%" if a.distance_pct else "",
                "Buy@": f"{a.buy_price:.4f}" if a.buy_price else "",
                "Net$": f"${a.net_profit_usd:.2f}" if a.net_profit_usd else "",
                "Net%": f"{a.net_profit_pct:.2f}%" if a.net_profit_pct else "",
                "TTX": f"{a.time_to_expiry_sec}s" if a.time_to_expiry_sec else "",
                "OK": "YES" if a.is_profitable else "no",
                "Shadow": f"{a.shadow_pnl_pct:+.2f}%" if a.shadow_resolved else "-",
            })

        df = pd.DataFrame(rows)
        st.dataframe(df, use_container_width=True, hide_index=True)

        # Summary
        total = len(alerts)
        profitable = sum(1 for a in alerts if a.is_profitable)
        resolved = [a for a in alerts if a.shadow_resolved]
        wins = sum(1 for a in resolved if (a.shadow_pnl_pct or 0) > 0)

        col1, col2, col3 = st.columns(3)
        col1.metric("Signals", total)
        col2.metric("Profitable", profitable)
        col3.metric("Shadow wins", f"{wins}/{len(resolved)}" if resolved else "0/0")
    else:
        st.info("No signals yet. Start the bot.")


# ---- TAB 3: SHADOW STATS ----
with tab3:
    st.header("Shadow Trading Statistics")

    days = st.selectbox("Period", [1, 3, 7, 14, 30], index=2)

    from strategy.shadow_tracker import ShadowTracker
    shadow = ShadowTracker()
    stats = shadow.get_shadow_stats(days=days)

    if stats["total_signals"] > 0:
        col1, col2, col3, col4 = st.columns(4)
        col1.metric("Total signals", stats["total_signals"])
        col2.metric("Win rate", f"{stats['win_rate_pct']:.1f}%")
        col3.metric("Avg P&L", f"{stats['avg_pnl_pct']:.2f}%")
        col4.metric("Total P&L", f"${stats['total_pnl_if_entered_all']:.2f}")

        col5, col6 = st.columns(2)
        col5.metric("Best signal", f"{stats['best_signal_pnl']:.2f}%")
        col6.metric("Worst signal", f"{stats['worst_signal_pnl']:.2f}%")

        if stats["timeline"]:
            st.subheader("Cumulative P&L")
            timeline_df = pd.DataFrame(stats["timeline"])
            st.line_chart(timeline_df.set_index("date")["cumulative_pnl"])

        if stats["by_asset"]:
            st.subheader("By Asset")
            asset_rows = []
            for asset, data in stats["by_asset"].items():
                wr = data["wins"] / data["count"] * 100 if data["count"] else 0
                asset_rows.append({
                    "Asset": asset,
                    "Signals": data["count"],
                    "Wins": data["wins"],
                    "Win Rate": f"{wr:.1f}%",
                    "Total P&L%": f"{data['total_pnl']:.1f}%",
                })
            st.dataframe(pd.DataFrame(asset_rows), use_container_width=True,
                         hide_index=True)

        if stats["by_hour"]:
            st.subheader("Best Hours (UTC)")
            hour_data = {h: d["total_pnl"] for h, d in stats["by_hour"].items()}
            hour_df = pd.DataFrame([
                {"Hour": h, "P&L%": hour_data.get(h, 0)}
                for h in range(24)
            ])
            st.bar_chart(hour_df.set_index("Hour"))
    else:
        st.info("No resolved shadow trades yet.")


# ---- TAB 4: REAL TRADING ----
with tab4:
    st.header("Real Trading")

    session = get_session(settings.DB_PATH)

    open_trades = (
        session.query(FiveMinTrade)
        .filter(FiveMinTrade.status == "open")
        .all()
    )
    st.subheader(f"Open Positions: {len(open_trades)}")
    if open_trades:
        for t in open_trades:
            st.text(
                f"{t.asset} {t.poly_side} "
                f"qty={t.poly_quantity:.2f} @ {t.poly_avg_price:.4f}"
            )

    closed = (
        session.query(FiveMinTrade)
        .filter(FiveMinTrade.status == "closed")
        .order_by(FiveMinTrade.closed_at.desc())
        .limit(50)
        .all()
    )

    if closed:
        st.subheader("Recent Trades")
        today = datetime.utcnow().date()
        today_trades = [t for t in closed if t.closed_at and t.closed_at.date() == today]
        today_pnl = sum(t.total_pnl or 0 for t in today_trades)

        col1, col2 = st.columns(2)
        col1.metric("Today trades", len(today_trades))
        col2.metric("Today P&L", f"${today_pnl:.2f}")

        rows = []
        for t in closed:
            rows.append({
                "Time": t.closed_at.strftime("%m-%d %H:%M") if t.closed_at else "",
                "Asset": t.asset,
                "Side": t.poly_side or "",
                "Qty": f"{t.poly_quantity:.2f}" if t.poly_quantity else "",
                "Buy@": f"{t.poly_avg_price:.4f}" if t.poly_avg_price else "",
                "PnL": f"${t.total_pnl:.2f}" if t.total_pnl is not None else "",
                "PnL%": f"{t.total_pnl_pct:.2f}%" if t.total_pnl_pct is not None else "",
            })
        st.dataframe(pd.DataFrame(rows), use_container_width=True, hide_index=True)
    else:
        st.info("No closed trades yet.")

    session.close()


# Auto-refresh every 10 seconds
st.markdown(
    '<meta http-equiv="refresh" content="10">',
    unsafe_allow_html=True,
)

"""
Shadow tracker — logs ALL signals and computes hypothetical P&L.

Works independently of real trading. This is the "virtual trader"
that always enters every signal to measure strategy effectiveness.
"""

from datetime import datetime, timedelta, timezone
from loguru import logger
from sqlalchemy import func
from config import settings
from storage.database import get_session
from storage.five_min_models import Alert


class ShadowTracker:
    """Logs signals and resolves shadow trades at expiry."""

    def __init__(self, db_path: str = None):
        self.db_path = db_path or settings.DB_PATH

    def log_signal(self, signal: dict) -> int | None:
        """Save a signal as an Alert row. Returns alert ID."""
        session = get_session(self.db_path)
        try:
            alert = Alert(
                market_id=signal.get("market_id", ""),
                asset=signal.get("asset", ""),
                question=signal.get("question", ""),
                direction=signal.get("direction", ""),
                market_direction=signal.get("market_direction", "above"),
                threshold=signal.get("threshold"),
                binance_price=signal.get("binance_price"),
                distance_pct=signal.get("distance_pct"),
                time_to_expiry_sec=signal.get("time_to_expiry_sec"),
                # Penny sniping fields
                buy_price=signal.get("buy_price"),
                shares=signal.get("shares"),
                position_usd=signal.get("position_usd"),
                fee_pct=signal.get("fee_pct"),
                fee_amount_usd=signal.get("fee_amount_usd"),
                gross_profit_usd=signal.get("gross_profit_usd"),
                net_profit_usd=signal.get("net_profit_usd"),
                net_profit_pct=signal.get("net_profit_pct"),
                is_profitable=signal.get("is_profitable"),
                # Legacy compat
                poly_price=signal.get("buy_price"),
                shadow_entry_price=signal.get("binance_price"),
                shadow_resolved=False,
            )
            session.add(alert)
            session.commit()
            alert_id = alert.id
            return alert_id
        except Exception as e:
            logger.error(f"Shadow log_signal error: {e}")
            session.rollback()
            return None
        finally:
            session.close()

    def resolve_alert(
        self, alert_id: int, exit_price: float, commissions: dict = None
    ):
        """Resolve a shadow alert after expiry.

        For penny sniping: we bought winning token at buy_price.
        If we were right, payout = $1.00. If wrong, payout = $0.00.
        P&L = payout - buy_price - fee.
        """
        session = get_session(self.db_path)
        try:
            alert = session.query(Alert).get(alert_id)
            if not alert or alert.shadow_resolved:
                return

            # Determine if our bet was correct
            direction = alert.direction or ""
            threshold = alert.threshold

            if threshold is not None:
                market_dir = alert.market_direction or "above"
                if market_dir == "above":
                    # Standard market: YES wins if P > T
                    if "yes" in direction:
                        poly_payout = 1.0 if exit_price > threshold else 0.0
                    else:
                        poly_payout = 1.0 if exit_price <= threshold else 0.0
                else:
                    # BELOW market: YES wins if P < T
                    if "yes" in direction:
                        poly_payout = 1.0 if exit_price < threshold else 0.0
                    else:
                        poly_payout = 1.0 if exit_price >= threshold else 0.0
            else:
                poly_payout = 0.0

            # Calculate shadow P&L (penny sniping: no hedge)
            buy_price = alert.buy_price or alert.poly_price or 0
            position_usd = alert.position_usd or settings.FIXED_POSITION_SIZE_USD

            if buy_price > 0:
                gross_result = (poly_payout - buy_price) * position_usd / buy_price
                fee_usd = alert.fee_amount_usd or 0
                net_result = gross_result - fee_usd
                shadow_pnl_pct = (net_result / position_usd) * 100
            else:
                shadow_pnl_pct = 0

            alert.shadow_exit_price = exit_price
            alert.shadow_poly_payout = poly_payout
            alert.shadow_pnl_pct = round(shadow_pnl_pct, 2)
            alert.shadow_resolved = True
            session.commit()

        except Exception as e:
            logger.error(f"Shadow resolve error: {e}")
            session.rollback()
        finally:
            session.close()

    def get_unresolved_alerts(self) -> list[Alert]:
        """Get alerts that haven't been resolved yet."""
        session = get_session(self.db_path)
        try:
            alerts = (
                session.query(Alert)
                .filter(Alert.shadow_resolved == False)
                .all()
            )
            # Detach from session
            for a in alerts:
                session.expunge(a)
            return alerts
        finally:
            session.close()

    def get_shadow_stats(self, days: int = 7) -> dict:
        """Get shadow trading statistics for the dashboard."""
        session = get_session(self.db_path)
        try:
            cutoff = datetime.utcnow() - timedelta(days=days)

            resolved = (
                session.query(Alert)
                .filter(
                    Alert.shadow_resolved == True,
                    Alert.timestamp >= cutoff,
                )
                .all()
            )

            if not resolved:
                return {
                    "total_signals": 0,
                    "profitable_signals": 0,
                    "win_rate_pct": 0,
                    "avg_pnl_pct": 0,
                    "total_pnl_if_entered_all": 0,
                    "best_signal_pnl": 0,
                    "worst_signal_pnl": 0,
                    "by_asset": {},
                    "by_hour": {},
                    "timeline": [],
                }

            total = len(resolved)
            profitable = sum(1 for a in resolved if (a.shadow_pnl_pct or 0) > 0)
            pnls = [a.shadow_pnl_pct or 0 for a in resolved]

            # Per $100 entry
            position_size = settings.FIVE_MIN_DEFAULT_POSITION_USD
            total_pnl_usd = sum(p / 100 * position_size for p in pnls)

            # By asset
            by_asset = {}
            for a in resolved:
                asset = a.asset or "UNKNOWN"
                if asset not in by_asset:
                    by_asset[asset] = {"count": 0, "wins": 0, "total_pnl": 0}
                by_asset[asset]["count"] += 1
                if (a.shadow_pnl_pct or 0) > 0:
                    by_asset[asset]["wins"] += 1
                by_asset[asset]["total_pnl"] += a.shadow_pnl_pct or 0

            # By hour
            by_hour = {}
            for a in resolved:
                h = a.timestamp.hour if a.timestamp else 0
                if h not in by_hour:
                    by_hour[h] = {"count": 0, "wins": 0, "total_pnl": 0}
                by_hour[h]["count"] += 1
                if (a.shadow_pnl_pct or 0) > 0:
                    by_hour[h]["wins"] += 1
                by_hour[h]["total_pnl"] += a.shadow_pnl_pct or 0

            # Timeline (cumulative by date)
            daily = {}
            for a in sorted(resolved, key=lambda x: x.timestamp):
                d = a.timestamp.strftime("%Y-%m-%d")
                daily[d] = daily.get(d, 0) + (a.shadow_pnl_pct or 0)

            cumulative = 0
            timeline = []
            for date, pnl in daily.items():
                cumulative += pnl
                timeline.append({"date": date, "daily_pnl": round(pnl, 2),
                                 "cumulative_pnl": round(cumulative, 2)})

            return {
                "total_signals": total,
                "profitable_signals": profitable,
                "win_rate_pct": round(profitable / total * 100, 1) if total else 0,
                "avg_pnl_pct": round(sum(pnls) / total, 2) if total else 0,
                "total_pnl_if_entered_all": round(total_pnl_usd, 2),
                "best_signal_pnl": round(max(pnls), 2),
                "worst_signal_pnl": round(min(pnls), 2),
                "by_asset": by_asset,
                "by_hour": by_hour,
                "timeline": timeline,
            }
        finally:
            session.close()

    def get_comparison_stats(self) -> dict:
        """Compare shadow vs real trading stats."""
        from storage.five_min_models import FiveMinTrade

        session = get_session(self.db_path)
        try:
            # Shadow stats (all resolved alerts)
            shadow_alerts = (
                session.query(Alert)
                .filter(Alert.shadow_resolved == True)
                .all()
            )
            shadow_total = len(shadow_alerts)
            shadow_wins = sum(1 for a in shadow_alerts if (a.shadow_pnl_pct or 0) > 0)
            shadow_pnl = sum(a.shadow_pnl_pct or 0 for a in shadow_alerts)

            # Real stats
            real_trades = (
                session.query(FiveMinTrade)
                .filter(FiveMinTrade.status == "closed")
                .all()
            )
            real_total = len(real_trades)
            real_wins = sum(1 for t in real_trades if (t.total_pnl_pct or 0) > 0)
            real_pnl = sum(t.total_pnl_pct or 0 for t in real_trades)

            position_size = settings.FIVE_MIN_DEFAULT_POSITION_USD

            return {
                "shadow_total_pnl": round(shadow_pnl / 100 * position_size, 2) if shadow_total else 0,
                "real_total_pnl": round(real_pnl / 100 * position_size, 2) if real_total else 0,
                "shadow_win_rate": round(shadow_wins / shadow_total * 100, 1) if shadow_total else 0,
                "real_win_rate": round(real_wins / real_total * 100, 1) if real_total else 0,
                "execution_efficiency": round(real_pnl / shadow_pnl * 100, 1) if shadow_pnl else 0,
                "missed_signals": shadow_total - real_total,
                "executed_signals": real_total,
            }
        finally:
            session.close()

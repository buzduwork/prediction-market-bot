"""
Tables for the 5-minute arbitrage strategy.
Added to the existing DB without touching old tables.
"""

from sqlalchemy import (
    Column, Integer, Float, String, DateTime, Boolean, Text, ForeignKey,
)
from datetime import datetime
from storage.database import Base


class FiveMinMarket(Base):
    """5-minute binary market on Polymarket."""
    __tablename__ = "five_min_markets"

    id = Column(Integer, primary_key=True)
    market_id = Column(String(100), unique=True, index=True)
    question = Column(Text)
    asset = Column(String(10))          # BTC, ETH, SOL, XRP, DOGE
    direction = Column(String(10))      # "above" | "below"
    threshold = Column(Float)           # price threshold
    end_time = Column(DateTime, index=True)
    yes_price = Column(Float)
    no_price = Column(Float)
    volume = Column(Float)
    created_at = Column(DateTime, default=datetime.utcnow)


class Alert(Base):
    """Signal entry — logged ALWAYS regardless of trading."""
    __tablename__ = "alerts"

    id = Column(Integer, primary_key=True)
    timestamp = Column(DateTime, default=datetime.utcnow, index=True)
    market_id = Column(String(100))
    asset = Column(String(10))
    question = Column(Text)
    direction = Column(String(50))       # buy_yes | buy_no
    market_direction = Column(String(50)) # above | below
    threshold = Column(Float)
    binance_price = Column(Float)        # Binance price at signal time
    distance_pct = Column(Float)         # distance from threshold %
    time_to_expiry_sec = Column(Integer)
    # Penny sniping fields
    buy_price = Column(Float)            # winning token price on Polymarket
    shares = Column(Float)               # number of shares (position / price)
    position_usd = Column(Float)         # FIXED_POSITION_SIZE_USD
    fee_pct = Column(Float)              # Polymarket fee %
    fee_amount_usd = Column(Float)       # fee in USD
    gross_profit_usd = Column(Float)     # (1 - price) * position
    net_profit_usd = Column(Float)       # gross - fee
    net_profit_pct = Column(Float)       # net / position * 100
    slippage_pct = Column(Float)         # actual slippage (filled later)
    is_profitable = Column(Boolean)
    # Legacy fields (keep for backward compat)
    poly_price = Column(Float)
    fair_value = Column(Float)
    gross_spread_pct = Column(Float)
    commission_poly_pct = Column(Float)
    commission_binance_pct = Column(Float)
    net_spread_pct = Column(Float)
    # Shadow result (filled after expiry)
    shadow_entry_price = Column(Float)
    shadow_exit_price = Column(Float)    # Binance price at expiry
    shadow_poly_payout = Column(Float)   # 0 or 1
    shadow_pnl_pct = Column(Float)
    shadow_resolved = Column(Boolean, default=False)


class FiveMinTrade(Base):
    """Executed trade."""
    __tablename__ = "five_min_trades"

    id = Column(Integer, primary_key=True)
    alert_id = Column(Integer, ForeignKey("alerts.id"))
    timestamp = Column(DateTime, default=datetime.utcnow)
    asset = Column(String(10))
    market_id = Column(String(100))
    # Polymarket leg
    poly_side = Column(String(5))        # YES | NO
    poly_quantity = Column(Float)
    poly_avg_price = Column(Float)
    poly_commission = Column(Float)
    poly_fill_time_ms = Column(Integer)
    # Binance leg
    binance_side = Column(String(5))     # LONG | SHORT
    binance_quantity = Column(Float)
    binance_entry_price = Column(Float)
    binance_commission = Column(Float)
    binance_leverage = Column(Integer)
    # Re-entries
    entry_number = Column(Integer, default=1)
    parent_trade_id = Column(Integer, nullable=True)
    # Close
    binance_exit_price = Column(Float, nullable=True)
    binance_pnl = Column(Float, nullable=True)
    poly_payout = Column(Float, nullable=True)
    total_pnl = Column(Float, nullable=True)
    total_pnl_pct = Column(Float, nullable=True)
    status = Column(String(20), default="open")   # open|closed|failed
    condition_id = Column(String(100), nullable=True)
    closed_at = Column(DateTime, nullable=True)
    error_msg = Column(Text, nullable=True)


class Commission(Base):
    """Commission snapshot (updated every 10 sec)."""
    __tablename__ = "commissions"

    id = Column(Integer, primary_key=True)
    timestamp = Column(DateTime, default=datetime.utcnow)
    poly_taker_pct = Column(Float)
    binance_taker_pct = Column(Float)
    binance_funding_rate = Column(Float)
    total_round_trip_pct = Column(Float)

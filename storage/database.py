from sqlalchemy import (
    create_engine, Column, Integer, Float, String, DateTime, Boolean, Text,
)
from sqlalchemy.orm import declarative_base, sessionmaker
from datetime import datetime

Base = declarative_base()


class MarketPrice(Base):
    """Tick data from prediction market."""
    __tablename__ = "market_prices"

    id = Column(Integer, primary_key=True)
    timestamp = Column(DateTime, default=datetime.utcnow, index=True)
    source = Column(String(20))           # polymarket | kalshi
    market_id = Column(String(100), index=True)
    market_slug = Column(String(200))
    question = Column(Text)
    yes_price = Column(Float)             # 0.0 – 1.0
    no_price = Column(Float)
    volume = Column(Float)
    category = Column(String(50))         # crypto | commodities | macro


class HedgePrice(Base):
    """Tick data from traditional exchange."""
    __tablename__ = "hedge_prices"

    id = Column(Integer, primary_key=True)
    timestamp = Column(DateTime, default=datetime.utcnow, index=True)
    source = Column(String(20))           # deribit | ibkr | okx
    instrument = Column(String(100), index=True)
    implied_prob = Column(Float)          # 0.0 – 1.0
    delta = Column(Float)
    strike = Column(Float)
    expiry = Column(String(50))
    underlying = Column(String(20))       # BTC | ETH | CL | GC
    raw_price = Column(Float)


class Opportunity(Base):
    """Detected arbitrage opportunity."""
    __tablename__ = "opportunities"

    id = Column(Integer, primary_key=True)
    timestamp = Column(DateTime, default=datetime.utcnow, index=True)
    pair_type = Column(String(10))        # A | B | C
    poly_market_id = Column(String(100))
    poly_question = Column(Text)
    poly_yes_price = Column(Float)
    hedge_source = Column(String(20))
    hedge_instrument = Column(String(100))
    hedge_implied_prob = Column(Float)
    gross_spread_pct = Column(Float)
    net_spread_pct = Column(Float)
    direction = Column(String(10))        # buy_yes | buy_no
    recommended_size_usd = Column(Float)
    status = Column(String(20), default="detected")


class Trade(Base):
    """Executed trade."""
    __tablename__ = "trades"

    id = Column(Integer, primary_key=True)
    timestamp = Column(DateTime, default=datetime.utcnow)
    opportunity_id = Column(Integer)
    poly_order_id = Column(String(100))
    hedge_order_id = Column(String(100))
    poly_side = Column(String(10))        # YES | NO
    poly_size = Column(Float)
    poly_price = Column(Float)
    hedge_side = Column(String(10))
    hedge_size = Column(Float)
    hedge_price = Column(Float)
    status = Column(String(20))           # open | closed | partial
    pnl_usd = Column(Float, default=0)
    closed_at = Column(DateTime)
    notes = Column(Text)


def init_db(db_path: str = "arbbot.db"):
    engine = create_engine(f"sqlite:///{db_path}")
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    return engine, Session


def get_session(db_path: str = "arbbot.db"):
    _, Session = init_db(db_path)
    return Session()

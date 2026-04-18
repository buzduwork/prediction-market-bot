"""Application settings loaded from .env via pydantic-settings."""
from pydantic_settings import BaseSettings
from pydantic import field_validator
from typing import Optional


class Settings(BaseSettings):
    # --- Telegram ---
    TELEGRAM_TOKEN: str = ""
    TELEGRAM_CHAT_ID: str = ""
    TELEGRAM_OWNER_ID: str = ""  # User ID allowed to trigger privileged commands (withdraw, etc.)

    # --- Polymarket ---
    POLYMARKET_KEY: str = ""                       # EOA private key (Polygon)
    POLYMARKET_FUNDER: Optional[str] = None        # Proxy wallet address, if different from signer
    POLYMARKET_API_KEY: str = ""
    POLYMARKET_API_SECRET: str = ""
    POLYMARKET_API_PASSPHRASE: str = ""
    POLYMARKET_SIGNATURE_TYPE: int = 0             # 0=EOA, 1=Proxy, 2=Common
    POLYMARKET_WITHDRAW_ADDRESS: str = ""          # Destination address for /withdraw command

    @field_validator("POLYMARKET_FUNDER", mode="before")
    @classmethod
    def _clean_funder(cls, v):
        """Docker/env can inject '', '""', or whitespace. Normalize to None."""
        if v is None:
            return None
        if isinstance(v, str):
            v = v.strip(' "\'')
            if not v or not v.startswith("0x"):
                return None
        return v

    # --- Binance Futures (price feed) ---
    BINANCE_API_KEY: str = ""
    BINANCE_API_SECRET: str = ""

    # --- 5-min strategy runtime ---
    FIVE_MIN_ENABLED: bool = True
    FIVE_MIN_REAL_TRADING: bool = False
    FIVE_MIN_SCAN_INTERVAL: int = 5
    FIVE_MIN_COMMISSION_UPDATE: int = 10
    FIVE_MIN_EXPIRY_WINDOW: int = 300
    FIVE_MIN_DEFAULT_MIN_PROFIT: float = 1.0
    FIVE_MIN_DEFAULT_POSITION_USD: float = 100.0
    FIVE_MIN_DEFAULT_MAX_POSITION_USD: float = 500.0
    FIVE_MIN_IGNORE_THRESHOLD_PCT: float = 0.5

    # --- Penny Sniping parameters ---
    MAX_BUY_PRICE: float = 0.97
    MIN_BUY_PRICE: float = 0.88
    MAX_SLIPPAGE_PERCENT: float = 0.2
    FIXED_POSITION_SIZE_USD: float = 100.0
    POSITION_SIZE_PCT: float = 10.0
    MIN_NET_PROFIT_PERCENT: float = 1.0
    SECONDS_BEFORE_EXPIRY: int = 45
    MAX_TOTAL_POSITION_USD: float = 500.0
    MAX_CONSECUTIVE_LOSSES: int = 1
    MIN_CANDLE_BODY_USD: float = 50.0             # Minimum candle body |current - interval_open| to enter
    PRICE_STABILITY_SEC: float = 3.0              # Winning token must stay >= MIN_BUY_PRICE this long
    MOMENTUM_LOOKBACK_TICKS: int = 10             # Ticks to check BTC distance trend
    TRADE_BLOCK_HOURS_UTC: str = "0,3,12,17"      # UTC hours to block trading (toxic hours)

    # --- Oracle validation (Chainlink consensus with Binance) ---
    USE_CHAINLINK_VALIDATION: bool = True
    CHAINLINK_BTC_USD_FEED: str = "0xc907E11a052826cf9c8916323631f4a4AdAbC0E0"  # Polygon mainnet
    ORACLE_MAX_DISCREPANCY_USD: float = 10.0      # Reject trade if feeds differ by more than this

    # --- Operating mode ---
    DRY_RUN: bool = False
    LOG_LEVEL: str = "INFO"
    DB_PATH: str = "arbbot.db"

    model_config = {"env_file": ".env", "extra": "ignore"}


settings = Settings()

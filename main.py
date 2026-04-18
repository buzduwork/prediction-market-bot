"""
Entry point — Penny Sniper controlled via Telegram.

Startup:
1. Initialize logging and database
2. Connect Binance Futures (REST fallback)
3. Start Telegram controller (waits for /start command)
4. Bot starts/stops via Telegram buttons

The bot does NOT auto-start. User must send /start in Telegram.
"""

import asyncio
import sys
import os

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from loguru import logger
from config import settings
from storage.database import init_db


def setup_logging():
    os.makedirs("logs", exist_ok=True)
    logger.remove()
    logger.add(sys.stderr, level=settings.LOG_LEVEL)
    logger.add(
        "logs/arbbot_{time:YYYY-MM-DD}.log",
        rotation="1 day",
        retention="30 days",
        level=settings.LOG_LEVEL,
    )


async def main():
    setup_logging()
    logger.info("=" * 50)
    logger.info("  Penny Sniper — Telegram Control")
    logger.info("=" * 50)

    # Check keys
    if not settings.TELEGRAM_TOKEN:
        logger.error("TELEGRAM_TOKEN not set in .env — cannot start")
        return
    if not settings.TELEGRAM_CHAT_ID:
        logger.error("TELEGRAM_CHAT_ID not set in .env — cannot start")
        return

    logger.info(f"Telegram: configured")
    logger.info(f"Binance: {'configured' if settings.BINANCE_API_KEY else 'REST fallback'}")

    # Initialize database
    init_db(settings.DB_PATH)
    from storage.database import Base
    from storage.five_min_models import FiveMinMarket, Alert, FiveMinTrade, Commission
    from sqlalchemy import create_engine
    engine = create_engine(f"sqlite:///{settings.DB_PATH}")
    Base.metadata.create_all(engine)
    engine.dispose()
    logger.info("Database initialized")

    # Binance connector
    from connectors.binance_futures import BinanceFuturesConnector
    binance = BinanceFuturesConnector()
    binance_connected = await binance.connect()
    if not binance_connected:
        logger.warning("Binance: API keys not connected (prices via REST fallback)")

    # Telegram controller
    from notifications.telegram_bot import TelegramController
    controller = TelegramController(binance=binance)

    if not controller.app:
        logger.error("Telegram app failed to initialize")
        return

    logger.info("")
    logger.info("Waiting for /start command in Telegram...")
    logger.info("")

    try:
        await controller.start()
        # Keep running until interrupted
        while True:
            await asyncio.sleep(1)
    except (KeyboardInterrupt, asyncio.CancelledError):
        logger.info("Shutting down...")
    finally:
        await controller.stop()
        await binance.close()
        logger.info("Penny Sniper stopped. Goodbye!")


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        print("\nStopped.")

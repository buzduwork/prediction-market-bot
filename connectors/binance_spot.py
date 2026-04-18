"""
Binance Spot connector via ccxt async.
Used strictly for accurate market resolution and threshold determination.
Polymarket settles 5-min markets based on Binance Spot BTC/USDT.
"""

import asyncio
import ccxt.async_support as ccxt
from loguru import logger
from config import settings


class BinanceSpotConnector:
    SYMBOL_MAP = {
        "BTC": "BTC/USDT",
        "ETH": "ETH/USDT",
        "SOL": "SOL/USDT",
        "XRP": "XRP/USDT",
        "DOGE": "DOGE/USDT",
    }

    def __init__(self):
        self.exchange = ccxt.binance({
            "apiKey": settings.BINANCE_API_KEY,
            "secret": settings.BINANCE_API_SECRET,
        })

    async def _retry(self, coro_func, *args, retries: int = 3, **kwargs):
        """Execute async call with retry on network errors."""
        last_err = None
        for attempt in range(1, retries + 1):
            try:
                return await coro_func(*args, **kwargs)
            except (ccxt.NetworkError, ccxt.RequestTimeout) as e:
                last_err = e
                logger.warning(f"Binance Spot retry {attempt}/{retries}: {e}")
                if attempt < retries:
                    await asyncio.sleep(0.5 * attempt)
            except ccxt.ExchangeError as e:
                logger.error(f"Binance Spot exchange error: {e}")
                raise
        raise last_err

    async def get_price(self, asset: str) -> float | None:
        """Get current spot price."""
        symbol = self.SYMBOL_MAP.get(asset)
        if not symbol:
            return None
        try:
            ticker = await self._retry(self.exchange.fetch_ticker, symbol)
            return float(ticker["last"])
        except Exception as e:
            logger.error(f"Binance Spot get_price({asset}): {e}")
            return None

    async def get_historical_open(self, asset: str, timestamp_ms: int) -> float | None:
        """Fetch the opening price of the 5-minute candle at the given interval start on Spot."""
        symbol = self.SYMBOL_MAP.get(asset)
        if not symbol:
            return None
        try:
            # Use 5m candles — Polymarket 5-min markets resolve based on the 5m interval
            ohlcv = await self._retry(self.exchange.fetch_ohlcv, symbol, timeframe='5m', since=timestamp_ms, limit=1)
            if ohlcv and len(ohlcv) > 0:
                # ohlcv[0] = [timestamp, open, high, low, close, volume]
                val = float(ohlcv[0][1])
                logger.info(f"[SPOT] Historical Open for {asset} at {timestamp_ms}: ${val:,.2f}")
                return val
        except Exception as e:
            logger.error(f"Binance Spot get_historical_open({asset}, {timestamp_ms}): {e}")
        return None

    async def close(self):
        await self.exchange.close()

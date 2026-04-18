"""
Binance USDT-M Futures connector via ccxt async.

Provides: price feeds, commission info, position management.
All methods retry up to 3 times on network errors.
"""

import time
import asyncio
import ccxt.async_support as ccxt
from loguru import logger
from config import settings


class BinanceFuturesConnector:
    SYMBOL_MAP = {
        "BTC": "BTC/USDT:USDT",
        "ETH": "ETH/USDT:USDT",
        "SOL": "SOL/USDT:USDT",
        "XRP": "XRP/USDT:USDT",
        "DOGE": "DOGE/USDT:USDT",
    }

    def __init__(self):
        self.exchange = ccxt.binanceusdm({
            "apiKey": settings.BINANCE_API_KEY,
            "secret": settings.BINANCE_API_SECRET,
        })
        self._commission_cache: dict = {}
        self._commission_ts: float = 0
        self._connected = False

    async def _retry(self, coro_func, *args, retries: int = 3, **kwargs):
        """Execute async call with retry on network errors."""
        last_err = None
        for attempt in range(1, retries + 1):
            try:
                return await coro_func(*args, **kwargs)
            except (ccxt.NetworkError, ccxt.RequestTimeout) as e:
                last_err = e
                logger.warning(f"Binance retry {attempt}/{retries}: {e}")
                if attempt < retries:
                    await asyncio.sleep(0.5 * attempt)
            except ccxt.ExchangeError as e:
                logger.error(f"Binance exchange error: {e}")
                raise
        raise last_err

    async def connect(self) -> bool:
        """Verify API keys and fetch USDT balance."""
        if not settings.BINANCE_API_KEY or not settings.BINANCE_API_SECRET:
            logger.warning("Binance: no API keys configured")
            return False
        try:
            balance = await self._retry(self.exchange.fetch_balance)
            usdt = balance.get("USDT", {}).get("free", 0)
            logger.info(f"Binance Futures: connected | USDT balance: ${usdt:,.2f}")
            self._connected = True
            return True
        except Exception as e:
            logger.error(f"Binance connect failed: {e}")
            return False

    async def get_price(self, asset: str) -> float | None:
        """Get current mark price for a futures symbol.

        Tries ccxt first, falls back to direct REST API call.
        """
        symbol = self.SYMBOL_MAP.get(asset)
        if not symbol:
            logger.warning(f"Binance: unknown asset {asset}")
            return None

        # Try ccxt
        try:
            ticker = await self._retry(self.exchange.fetch_ticker, symbol)
            price = ticker.get("last") or ticker.get("close")
            if price:
                return float(price)
        except Exception:
            pass

        # Fallback: direct REST API with custom DNS (bypasses local DNS blocks)
        try:
            import aiohttp
            import aiohttp.resolver
            binance_symbol = asset.upper() + "USDT"
            url = f"https://fapi.binance.com/fapi/v1/ticker/price?symbol={binance_symbol}"
            resolver = aiohttp.resolver.AsyncResolver(nameservers=["8.8.8.8", "1.1.1.1"])
            connector = aiohttp.TCPConnector(resolver=resolver)
            async with aiohttp.ClientSession(connector=connector) as session:
                async with session.get(url, timeout=aiohttp.ClientTimeout(total=10)) as resp:
                    if resp.status == 200:
                        data = await resp.json()
                        price = data.get("price")
                        if price:
                            return float(price)
        except Exception as e:
            logger.error(f"Binance get_price({asset}) fallback: {e}")
        return None

    async def get_historical_open(self, asset: str, timestamp_ms: int) -> float | None:
        """Fetch the opening price of a 5-minute candle for a specific start time."""
        symbol = self.SYMBOL_MAP.get(asset)
        if not symbol:
            return None
        try:
            # Fetch 1 candle starting at the exact timestamp
            ohlcv = await self._retry(self.exchange.fetch_ohlcv, symbol, timeframe='5m', since=timestamp_ms, limit=1)
            if ohlcv and len(ohlcv) > 0:
                # ohlcv[0] = [timestamp, open, high, low, close, volume]
                return float(ohlcv[0][1])
        except Exception as e:
            logger.error(f"Binance get_historical_open({asset}, {timestamp_ms}): {e}")
        return None

    async def get_klines(self, asset: str, interval: str = "1m", limit: int = 60) -> list | None:
        """Fetch OHLCV candles. Returns [[ts, open, high, low, close, volume], ...]"""
        symbol = self.SYMBOL_MAP.get(asset)
        if not symbol:
            return None
        try:
            ohlcv = await self._retry(self.exchange.fetch_ohlcv, symbol, timeframe=interval, limit=limit)
            if ohlcv:
                return [[c[0], float(c[1]), float(c[2]), float(c[3]), float(c[4]), float(c[5])] for c in ohlcv]
        except Exception:
            pass
        try:
            import aiohttp
            import aiohttp.resolver
            binance_symbol = asset.upper() + "USDT"
            url = f"https://fapi.binance.com/fapi/v1/klines?symbol={binance_symbol}&interval={interval}&limit={limit}"
            resolver = aiohttp.resolver.AsyncResolver(nameservers=["8.8.8.8", "1.1.1.1"])
            connector = aiohttp.TCPConnector(resolver=resolver)
            async with aiohttp.ClientSession(connector=connector) as session:
                async with session.get(url, timeout=aiohttp.ClientTimeout(total=10)) as resp:
                    if resp.status == 200:
                        raw = await resp.json()
                        return [[r[0], float(r[1]), float(r[2]), float(r[3]), float(r[4]), float(r[5])] for r in raw]
        except Exception as e:
            logger.error(f"get_klines({asset}) fallback: {e}")
        return None

    async def get_prices(self, assets: list[str]) -> dict[str, float]:
        """Get prices for multiple assets in parallel."""
        results = {}
        tasks = {asset: self.get_price(asset) for asset in assets}
        for asset, coro in tasks.items():
            try:
                price = await coro
                if price is not None:
                    results[asset] = price
            except Exception:
                pass
        return results

    async def get_commission(self, asset: str = "BTC") -> dict:
        """Get current taker/maker fees and funding rate.

        Cached for 10 seconds.
        Returns: {"taker": float, "maker": float, "funding_rate": float}
        """
        now = time.time()
        if self._commission_cache and (now - self._commission_ts) < settings.FIVE_MIN_COMMISSION_UPDATE:
            return self._commission_cache

        symbol = self.SYMBOL_MAP.get(asset, "BTC/USDT:USDT")
        try:
            # Fetch trading fees
            markets = await self._retry(self.exchange.load_markets)
            market_info = markets.get(symbol, {})
            taker = market_info.get("taker", 0.0004)
            maker = market_info.get("maker", 0.0002)

            # Fetch funding rate
            funding_rate = 0.0
            try:
                funding = await self._retry(
                    self.exchange.fetch_funding_rate, symbol
                )
                funding_rate = funding.get("fundingRate", 0.0) or 0.0
            except Exception:
                pass

            self._commission_cache = {
                "taker": taker,
                "maker": maker,
                "funding_rate": funding_rate,
            }
            self._commission_ts = now
            return self._commission_cache
        except Exception as e:
            logger.error(f"Binance get_commission: {e}")
            # Return defaults if API fails
            return {"taker": 0.0004, "maker": 0.0002, "funding_rate": 0.0}

    async def set_leverage(self, asset: str, leverage: int) -> bool:
        """Set leverage for a symbol."""
        symbol = self.SYMBOL_MAP.get(asset)
        if not symbol:
            return False
        try:
            await self._retry(self.exchange.set_leverage, leverage, symbol)
            logger.debug(f"Binance: leverage set to {leverage}x for {asset}")
            return True
        except Exception as e:
            logger.error(f"Binance set_leverage({asset}, {leverage}): {e}")
            return False

    async def open_position(
        self, asset: str, side: str, usdt_amount: float, leverage: int = 3
    ) -> dict | None:
        """Open a futures position with market order.

        Args:
            asset: BTC, ETH, etc.
            side: "short" or "long"
            usdt_amount: notional value in USDT
            leverage: leverage multiplier

        Returns: {"order_id", "entry_price", "quantity", "commission"} or None
        """
        symbol = self.SYMBOL_MAP.get(asset)
        if not symbol:
            return None

        t0 = time.time()
        try:
            await self.set_leverage(asset, leverage)

            price = await self.get_price(asset)
            if not price:
                return None
            quantity = usdt_amount / price

            ccxt_side = "sell" if side == "short" else "buy"
            order = await self._retry(
                self.exchange.create_order,
                symbol, "market", ccxt_side, quantity,
            )

            entry_price = order.get("average") or order.get("price") or price
            filled = order.get("filled", quantity)
            commission = order.get("fee", {}).get("cost", 0) or 0

            elapsed_ms = int((time.time() - t0) * 1000)
            logger.info(
                f"Binance: opened {side.upper()} {asset} "
                f"qty={filled:.6f} @ ${entry_price:,.2f} "
                f"({elapsed_ms}ms)"
            )
            return {
                "order_id": order.get("id", ""),
                "entry_price": float(entry_price),
                "quantity": float(filled),
                "commission": float(commission),
                "elapsed_ms": elapsed_ms,
            }
        except Exception as e:
            logger.error(f"Binance open_position({asset}, {side}): {e}")
            return None

    async def close_position(
        self, asset: str, side: str, quantity: float
    ) -> dict | None:
        """Close a futures position with market order.

        Args:
            side: the OPEN side ("short" or "long") — will place opposite order

        Returns: {"exit_price", "pnl", "commission"} or None
        """
        symbol = self.SYMBOL_MAP.get(asset)
        if not symbol:
            return None

        try:
            ccxt_side = "buy" if side == "short" else "sell"
            order = await self._retry(
                self.exchange.create_order,
                symbol, "market", ccxt_side, quantity,
                params={"reduceOnly": True},
            )

            exit_price = order.get("average") or order.get("price") or 0
            commission = order.get("fee", {}).get("cost", 0) or 0

            logger.info(
                f"Binance: closed {side.upper()} {asset} "
                f"qty={quantity:.6f} @ ${float(exit_price):,.2f}"
            )
            return {
                "exit_price": float(exit_price),
                "commission": float(commission),
            }
        except Exception as e:
            logger.error(f"Binance close_position({asset}): {e}")
            return None

    async def get_balance(self) -> float:
        """Get available USDT balance."""
        try:
            balance = await self._retry(self.exchange.fetch_balance)
            return float(balance.get("USDT", {}).get("free", 0))
        except Exception as e:
            logger.error(f"Binance get_balance: {e}")
            return 0.0

    async def close(self):
        """Close the exchange connection."""
        try:
            await self.exchange.close()
            self._connected = False
            logger.info("Binance Futures: disconnected")
        except Exception:
            pass

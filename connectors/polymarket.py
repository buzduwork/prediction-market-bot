"""
Polymarket CLOB API connector.

Public endpoints (no auth required):
  - Markets list via Gamma API
  - Prices and orderbooks via CLOB API

Authenticated endpoints (require Polygon wallet):
  - Place/cancel orders
"""

import aiohttp
import aiohttp.resolver
import asyncio
from loguru import logger
from config import settings

CLOB_BASE = "https://clob.polymarket.com"
GAMMA_BASE = "https://gamma-api.polymarket.com"

# Categories relevant to our arbitrage
PRICE_CATEGORIES = ["crypto", "commodities", "finance", "economics"]

# Retry config
MAX_RETRIES = 3
RETRY_BACKOFF = 1.0  # seconds, multiplied by attempt


_SHARED_SESSION: aiohttp.ClientSession = None

async def _get_shared_session() -> aiohttp.ClientSession:
    """Get or create a persistent global session with custom DNS."""
    global _SHARED_SESSION
    if _SHARED_SESSION is None or _SHARED_SESSION.closed:
        resolver = aiohttp.resolver.AsyncResolver(nameservers=["8.8.8.8", "1.1.1.1"])
        connector = aiohttp.TCPConnector(resolver=resolver)
        _SHARED_SESSION = aiohttp.ClientSession(connector=connector)
    return _SHARED_SESSION

async def _request(
    session: aiohttp.ClientSession,
    url: str,
    params: dict = None,
    retries: int = MAX_RETRIES,
) -> dict | list | None:
    """Make GET request with exponential backoff retry. Uses provided or shared session."""
    if session is None:
        session = await _get_shared_session()
        
    for attempt in range(1, retries + 1):
        try:
            async with session.get(url, params=params, timeout=aiohttp.ClientTimeout(total=10)) as resp:
                if resp.status == 200:
                    return await resp.json()
                elif resp.status == 429:
                    wait = RETRY_BACKOFF * (2 ** attempt)
                    logger.warning(f"Rate limited ({url}), waiting {wait}s")
                    await asyncio.sleep(wait)
                else:
                    logger.warning(f"HTTP {resp.status} from {url}")
                    return None
        except asyncio.TimeoutError:
            logger.warning(f"Timeout ({url}), attempt {attempt}/{retries}")
        except aiohttp.ClientError as e:
            logger.warning(f"Request error ({url}): {e}, attempt {attempt}/{retries}")
        if attempt < retries:
            await asyncio.sleep(RETRY_BACKOFF * attempt)
    logger.error(f"All {retries} attempts failed for {url}")
    return None


async def get_markets(category: str = None, limit: int = 500) -> list[dict]:
    """Fetch active markets from Gamma API.

    Returns list of dicts with fields:
      condition_id, question, tokens, volume, category, end_date_iso, etc.
    """
    markets = []
    params = {
        "limit": min(limit, 100),  # API max per page
        "active": "true",
        "closed": "false",
    }
    if category:
        params["tag"] = category

    offset = 0
    while len(markets) < limit:
        params["offset"] = offset
        data = await _request(None, f"{GAMMA_BASE}/markets", params=params)
        if not data:
            break
        if isinstance(data, list):
            batch = data
        elif isinstance(data, dict):
            batch = data.get("data", data.get("markets", []))
        else:
            break

        if not batch:
            break
        markets.extend(batch)
        offset += len(batch)
        if len(batch) < params["limit"]:
            break

    # Enrich each market with yes_price / no_price
    for m in markets:
        _extract_prices(m)

    logger.info(f"Polymarket: fetched {len(markets)} markets")
    return markets[:limit]


def _extract_prices(market: dict) -> None:
    """Parse yes_price and no_price from Gamma API response fields.

    Gamma returns prices in one of two forms:
      1. tokens[].price  — list of token dicts with outcome + price
      2. outcomePrices   — stringified JSON like '["0.38","0.62"]'
    """
    if "yes_price" in market and market["yes_price"] is not None:
        return  # already set

    # Try tokens[].price first
    tokens = market.get("tokens", [])
    if tokens:
        for t in tokens:
            outcome = (t.get("outcome") or "").upper()
            price = t.get("price")
            if price is not None:
                try:
                    price = float(price)
                except (TypeError, ValueError):
                    continue
                if outcome in ("YES", "HIGHER", "ABOVE", "UP"):
                    market["yes_price"] = price
                elif outcome in ("NO", "LOWER", "BELOW", "DOWN"):
                    market["no_price"] = price
        # If we got yes but not no, derive it
        if market.get("yes_price") is not None and market.get("no_price") is None:
            market["no_price"] = round(1.0 - market["yes_price"], 4)
        elif market.get("no_price") is not None and market.get("yes_price") is None:
            market["yes_price"] = round(1.0 - market["no_price"], 4)
        if market.get("yes_price") is not None:
            return

    # Fallback: outcomePrices string
    outcome_str = market.get("outcomePrices")
    if outcome_str and isinstance(outcome_str, str):
        import json
        try:
            prices = json.loads(outcome_str)
            if isinstance(prices, list) and len(prices) >= 2:
                market["yes_price"] = float(prices[0])
                market["no_price"] = float(prices[1])
                return
        except (json.JSONDecodeError, ValueError, IndexError):
            pass

    # Nothing found
    market.setdefault("yes_price", None)
    market.setdefault("no_price", None)


async def get_market_price(token_id: str) -> float | None:
    """Get current YES price for a token.

    Uses CLOB midpoint endpoint.
    """
    data = await _request(
        None,
        f"{CLOB_BASE}/midpoint",
        params={"token_id": token_id},
    )
    if data and "mid" in data:
        return float(data["mid"])

    # Fallback: try price endpoint
    data = await _request(
        None,
        f"{CLOB_BASE}/price",
        params={"token_id": token_id, "side": "BUY"},
    )
    if data and "price" in data:
        return float(data["price"])
    return None


async def get_orderbook(token_id: str) -> dict | None:
    """Get full order book for a token."""
    data = await _request(
        None,
        f"{CLOB_BASE}/book",
        params={"token_id": token_id},
    )
    return data


async def get_ask_vwap(token_id: str, size_usd: float, detail: bool = False) -> float | dict | None:
    """Compute volume-weighted average ask price to fill a given USD size.

    Walks the ask side of the orderbook and returns the VWAP for the
    requested position size.  Falls back to midpoint if the book is
    too thin or unavailable.

    If detail=True, returns dict with:
      - vwap: volume-weighted average price
      - worst_price: price of the highest ask level needed to fill
      - filled_pct: percentage of requested size that can be filled
      - depth_usd: total USD available in the book
    Otherwise returns just the VWAP float.
    Returns None only when no price source is available at all.
    """
    book = await get_orderbook(token_id)
    if not book:
        p = await get_market_price(token_id)
        if detail and p is not None:
            return {"vwap": p, "worst_price": p, "filled_pct": 100.0, "depth_usd": size_usd}
        return p

    asks = book.get("asks", [])
    if not asks:
        p = await get_market_price(token_id)
        if detail and p is not None:
            return {"vwap": p, "worst_price": p, "filled_pct": 100.0, "depth_usd": size_usd}
        return p

    # Sort asks by price ascending (cheapest first)
    try:
        asks = sorted(asks, key=lambda x: float(x["price"]))
    except (KeyError, ValueError, TypeError):
        p = await get_market_price(token_id)
        if detail and p is not None:
            return {"vwap": p, "worst_price": p, "filled_pct": 100.0, "depth_usd": size_usd}
        return p

    filled_usd = 0.0
    filled_shares = 0.0
    worst_price = 0.0
    total_depth_usd = 0.0

    for level in asks:
        try:
            price = float(level["price"])
            # size can be in "size" or "quantity" field
            qty = float(level.get("size") or level.get("quantity") or 0)
        except (KeyError, ValueError, TypeError):
            continue
        if price <= 0 or qty <= 0:
            continue

        level_usd = price * qty
        total_depth_usd += level_usd
        remaining = size_usd - filled_usd

        if remaining <= 0:
            break

        if level_usd >= remaining:
            # Partial fill of this level completes the order
            shares_needed = remaining / price
            filled_shares += shares_needed
            filled_usd += remaining
            worst_price = price
            break
        else:
            filled_shares += qty
            filled_usd += level_usd
            worst_price = price

    if filled_shares <= 0:
        p = await get_market_price(token_id)
        if detail and p is not None:
            return {"vwap": p, "worst_price": p, "filled_pct": 100.0, "depth_usd": total_depth_usd}
        return p

    vwap = filled_usd / filled_shares
    filled_pct = (filled_usd / size_usd) * 100 if size_usd > 0 else 0

    if filled_usd < size_usd:
        logger.warning(
            f"Orderbook thin: only ${filled_usd:.2f} of ${size_usd:.2f} "
            f"available on ask side for {token_id[:12]}... VWAP={vwap:.4f}"
        )

    if detail:
        return {
            "vwap": round(vwap, 6),
            "worst_price": round(worst_price, 4),
            "filled_pct": round(filled_pct, 1),
            "depth_usd": round(total_depth_usd, 2),
        }
    return round(vwap, 6)


async def get_live_prices(token_ids: list[str]) -> dict[str, float]:
    """Fetch prices for multiple tokens in parallel.

    Returns {token_id: price} dict.
    """
    semaphore = asyncio.Semaphore(10)

    async def _fetch_one(tid: str) -> tuple[str, float | None]:
        async with semaphore:
            price = await get_market_price(tid)
            return tid, price

    tasks = [_fetch_one(tid) for tid in token_ids]
    results = await asyncio.gather(*tasks, return_exceptions=True)

    prices = {}
    for r in results:
        if isinstance(r, tuple) and r[1] is not None:
            prices[r[0]] = r[1]
    return prices


# Keywords that signal finance-relevant events (used to filter events endpoint)
_EVENT_KEYWORDS = [
    "bitcoin", "btc", "eth", "ethereum", "solana", "crypto",
    "oil", "crude", "gold", "silver", "commodity",
    "fed ", "fomc", "rate cut", "rate hike", "interest rate",
    "s&p", "nasdaq", "treasury", "inflation", "cpi", "gdp",
    "ipo", "market cap", "fdv", "token", "price",
]


async def get_relevant_markets(limit_per_page: int = 100) -> list[dict]:
    """Fetch finance-relevant markets via the events endpoint.

    The Gamma /events endpoint returns events with nested markets.
    We scan events for finance keywords, then flatten their markets.
    Falls back to plain /markets listing with keyword filtering.
    """
    all_markets = []
    seen_ids: set[str] = set()

    # Strategy 1: Scan events for finance keywords
    for offset in range(0, 1000, limit_per_page):
        data = await _request(
            None,
            f"{GAMMA_BASE}/events",
            params={
                "limit": limit_per_page,
                "active": "true",
                "closed": "false",
                "offset": offset,
            },
        )
        if not data:
            break

        events = data if isinstance(data, list) else data.get("data", [])
        if not events:
            break

        for ev in events:
            # Check event title/slug for keywords
            text = (
                (ev.get("title", "") + " " + ev.get("slug", ""))
                .lower()
            )
            ev_markets = ev.get("markets", [])

            # Also check individual market questions
            is_relevant = any(kw in text for kw in _EVENT_KEYWORDS)
            if not is_relevant:
                for m in ev_markets:
                    q = m.get("question", "").lower()
                    if any(kw in q for kw in _EVENT_KEYWORDS):
                        is_relevant = True
                        break

            if is_relevant:
                for m in ev_markets:
                    mid = m.get("id") or m.get("conditionId", "")
                    if mid and mid not in seen_ids:
                        seen_ids.add(mid)
                        _extract_prices(m)
                        all_markets.append(m)

        if len(events) < limit_per_page:
            break

    # Strategy 2: Also scan plain /markets listing for any we missed
    for offset in range(0, 500, 100):
        data = await _request(
            None,
            f"{GAMMA_BASE}/markets",
            params={
                "limit": 100,
                "active": "true",
                "closed": "false",
                "offset": offset,
            },
        )
        if not data:
            break

        batch = data if isinstance(data, list) else data.get("data", [])
        if not batch:
            break

        for m in batch:
            q = m.get("question", "").lower()
            mid = m.get("id") or m.get("conditionId", "")
            if mid and mid not in seen_ids:
                if any(kw in q for kw in _EVENT_KEYWORDS):
                    seen_ids.add(mid)
                    _extract_prices(m)
                    all_markets.append(m)

        if len(batch) < 100:
            break

    logger.info(f"Polymarket: {len(all_markets)} relevant markets found")
    return all_markets


async def get_markets_with_prices(
    categories: list[str] = None, min_volume: float = 0
) -> list[dict]:
    """Convenience wrapper: get relevant markets filtered by volume."""
    all_markets = await get_relevant_markets()

    filtered = []
    for m in all_markets:
        vol = 0
        try:
            vol = float(m.get("volume", 0) or m.get("volumeNum", 0) or 0)
        except (TypeError, ValueError):
            pass
        if vol >= min_volume:
            m["_volume"] = vol
            filtered.append(m)

    logger.info(
        f"Polymarket: {len(filtered)} markets after volume filter "
        f"(>= ${min_volume:,.0f})"
    )
    return filtered


# ──────────────────────────────────────────────────
# Always-On WebSocket Client
# ──────────────────────────────────────────────────

class PolymarketWSClient:
    """Maintains an always-on WebSocket connection to Polymarket CLOB to cache live prices."""
    
    URL = "wss://ws-subscriptions-clob.polymarket.com/ws/market"

    def __init__(self):
        self.live_prices_cache: dict[str, float] = {}
        self.last_update_ts: dict[str, float] = {}
        self.subscribed_tokens: set[str] = set()
        self.is_running = False
        self._ws_task = None
        self._session = None
        self._ws = None
        self._dump_count = 0 

    async def start(self):
        """Start the background WebSocket loop."""
        if self.is_running:
            return
        self.is_running = True
        self._ws_task = asyncio.create_task(self._ws_loop())
        logger.info("PolymarketWSClient Background Task started.")

    async def stop(self):
        """Stop the background WebSocket loop."""
        self.is_running = False
        if self._ws:
            await self._ws.close()
        if self._session:
            await self._session.close()
        if self._ws_task:
            self._ws_task.cancel()
        logger.info("PolymarketWSClient Background Task stopped.")

    async def subscribe(self, token_ids: list[str]):
        """Update subscriptions with new token IDs."""
        new_tokens = [t for t in token_ids if t not in self.subscribed_tokens]
        if not new_tokens:
            return
            
        self.subscribed_tokens.update(new_tokens)
        
        if self._ws and not self._ws.closed:
            payload = {
                "type": "subscribe",
                "assets_ids": list(self.subscribed_tokens),
                "channel": "market"
            }
            try:
                import json
                await self._ws.send_str(json.dumps(payload))
                logger.info(f"PolymarketWSClient: Sent subscription for {len(self.subscribed_tokens)} tokens: {list(self.subscribed_tokens)[:3]}...")
            except Exception as e:
                logger.error(f"Failed to send WS subscription: {e}")

    def get_price(self, token_id: str) -> float | None:
        """Get instantaneous live price from cache."""
        return self.live_prices_cache.get(token_id)

    def get_last_update_age(self, token_id: str) -> float:
        """Return seconds since last update for this token. 999 if never."""
        from time import time
        return time() - self.last_update_ts.get(token_id, 0) if token_id in self.last_update_ts else 999.0

    async def _ws_loop(self):
        """Main connection and read loop."""
        import json
        
        while self.is_running:
            try:
                resolver = aiohttp.resolver.AsyncResolver(nameservers=["8.8.8.8", "1.1.1.1"])
                connector = aiohttp.TCPConnector(resolver=resolver)
                self._session = aiohttp.ClientSession(connector=connector)
                
                async with self._session.ws_connect(self.URL, timeout=10) as ws:
                    self._ws = ws
                    logger.info("PolymarketWSClient: Connected to CLOB WebSockets")
                    
                    # Resubscribe upon connection
                    if self.subscribed_tokens:
                        payload = {
                            "type": "subscribe",
                            "assets_ids": list(self.subscribed_tokens),
                            "channel": "market"
                        }
                        await self._ws.send_str(json.dumps(payload))
                    
                    async for msg in ws:
                        if msg.type == aiohttp.WSMsgType.TEXT:
                            try:
                                data = json.loads(msg.data)
                                # Log first few messages as INFO for diagnostics
                                if self._dump_count < 20: 
                                    logger.info(f"WS RAW: {msg.data[:250]}")
                                    self._dump_count += 1
                                    
                                if isinstance(data, list):
                                    for item in data:
                                        self._process_message(item)
                                else:
                                    self._process_message(data)
                            except json.JSONDecodeError:
                                pass
                        elif msg.type in (aiohttp.WSMsgType.CLOSED, aiohttp.WSMsgType.ERROR):
                            break
                            
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error(f"PolymarketWSClient connection error: {e}")
            finally:
                if self._session:
                    await self._session.close()
            
            if self.is_running:
                logger.info("PolymarketWSClient: Reconnecting in 3 seconds...")
                await asyncio.sleep(3)
                
    def _process_message(self, item: dict):
        """Process incoming tick data."""
        # Handle { "topic": "market", "data": { "asset_id": "...", "price": "..." } }
        data = item.get("data", item) if isinstance(item.get("data"), dict) else item
        
        # Asset ID can be 'asset_id' or 'token_id'
        asset_id = data.get("asset_id") or data.get("token_id")
        
        # Prefer best_ask (buy-side cost), then price/mid as fallback
        raw_price = data.get("best_ask") or data.get("price") or data.get("mid")
        
        if asset_id and raw_price is not None:
            try:
                from time import time
                self.live_prices_cache[asset_id] = float(raw_price)
                self.last_update_ts[asset_id] = time()
            except (ValueError, TypeError):
                pass


"""
End-Cycle Penny Sniping bot.

Seconds before a 5-minute binary market expires, buys the winning
token on Polymarket at a discount and collects $1.00 payout.
No hedge — pure directional sniping based on Binance spot price.

Features a Scheduled Weaponized WebSocket Engine that sleeps until
the precise 10-second window before expiry, ensuring zero-latency execution.
"""

import asyncio
import time
from datetime import datetime, timedelta, timezone
from loguru import logger
from config import settings
from storage.database import init_db, get_session
from storage.five_min_models import Alert, FiveMinTrade
from strategy.market_scanner import MarketScanner
from strategy.signal_calculator import calculate_snipe_signal
from strategy.shadow_tracker import ShadowTracker
from strategy.trade_executor import TradeExecutor
from connectors.polymarket import PolymarketWSClient
from connectors.binance_spot import BinanceSpotConnector
from connectors.oracle_client import oracle_client

# Default pair configs
DEFAULT_PAIRS_CONFIG = {
    "BTC": {"enabled": True},
    "ETH": {"enabled": False},
    "SOL": {"enabled": False},
    "XRP": {"enabled": False},
}


class FiveMinBot:
    """End-Cycle Penny Sniping bot with Live WebSocket Tracking."""

    def __init__(self, binance, notifier=None, pairs_config: dict = None):
        self.binance = binance
        self.notifier = notifier
        self.scanner = MarketScanner()
        self.shadow = ShadowTracker()
        self.executor = TradeExecutor(binance, notifier)
        self.binance_spot = BinanceSpotConnector()
        self.pairs_config = pairs_config or DEFAULT_PAIRS_CONFIG.copy()
        self.running = False
        self._cycle_count = 0
        self._consecutive_losses = 0
        
        # Price history (asset -> deque of (timestamp, price))
        from collections import deque
        self._price_history = {asset: deque(maxlen=200) for asset in self.pairs_config}

        # CLOB price history per token_id for stability filter (token_id -> deque of (timestamp, price))
        self._clob_price_history: dict[str, deque] = {}
        
        # Persistent WebSocket Client for instantaneous live prices
        self.ws_client = PolymarketWSClient()
        self._last_announced_market = None
        self._last_rest_fetch: dict[str, float] = {}
        self._last_processed_end = None
        self._last_state_msg = "Scanning..."
        self._last_asset_price: dict = {}  # {asset: price} — last seen prices for status display
        self._started_at: datetime = datetime.utcnow()

        self._depth_cache: dict[str, dict] = {}

        self._stats = {
            "scanned": 0,
            "signals": 0,
            "profitable": 0,
            "trades": 0,
        }

    async def start(self):
        """Start the penny sniping loop."""
        self.running = True
        logger.info(
            f"Penny Sniper started | "
            f"MAX_BUY={settings.MAX_BUY_PRICE} "
            f"MIN_BUY={settings.MIN_BUY_PRICE} "
            f"MIN_BODY=${settings.MIN_CANDLE_BODY_USD:.0f} "
            f"EXPIRE={settings.SECONDS_BEFORE_EXPIRY}s "
            f"POS={settings.FIXED_POSITION_SIZE_USD}$"
        )

        from sqlalchemy import create_engine
        from storage.database import Base
        engine = create_engine(f"sqlite:///{settings.DB_PATH}")
        Base.metadata.create_all(engine)
        engine.dispose()
        
        # Start the background websocket 
        await self.ws_client.start()

        # Start the background redeemer to retry failed collections
        asyncio.create_task(self._redeem_monitor_loop())

        while self.running:
            try:
                await self._cycle()
                self._cycle_count += 1
            except Exception as e:
                logger.error(f"Snipe cycle error: {e}")
                await self._update_status(f"❌ Ошибка цикла: {e}")
                await asyncio.sleep(2)

    async def _update_status(self, state_msg: str = None):
        if state_msg:
            self._last_state_msg = state_msg
        else:
            state_msg = self._last_state_msg

        if not self.notifier or not hasattr(self.notifier, "update_status_message"):
            return

        deposit = self._controller._deposit if hasattr(self, '_controller') and self._controller else 0.0

        # Runtime + candles
        elapsed = (datetime.utcnow() - self._started_at).total_seconds()
        hours = int(elapsed // 3600)
        mins = int((elapsed % 3600) // 60)
        runtime_str = f"{hours}h {mins}m" if hours > 0 else f"{mins}m"
        candles = int(elapsed // 300)

        # Session trades W/L
        trades_str = "—"
        if hasattr(self, '_controller') and self._controller:
            trades = self._controller._session_trades
            resolved = [t for t in trades if t.get("result") in ("WIN", "LOSS")]
            if resolved:
                wins = sum(1 for t in resolved if t["result"] == "WIN")
                losses = len(resolved) - wins
                wr = wins / len(resolved) * 100
                trades_str = f"{wins}W / {losses}L  ({wr:.0f}% WR)"

        # P&L
        controller = getattr(self, '_controller', None)
        initial = controller._initial_deposit if controller and hasattr(controller, '_initial_deposit') else deposit
        pnl = deposit - initial
        pnl_str = f"+${pnl:,.2f}" if pnl >= 0 else f"-${abs(pnl):,.2f}"

        # Polymarket balance (cached, real mode only)
        balance_line = ""
        if settings.FIVE_MIN_REAL_TRADING:
            try:
                now = time.time()
                if not hasattr(self, "_last_balance") or (now - getattr(self, "_last_balance_ts", 0)) > 60:
                    self._last_balance = await self.executor.get_balance()
                    self._last_balance_ts = now
                if self._last_balance is not None:
                    balance_line = f"  |  💎 ${self._last_balance:,.2f} USDC"
            except Exception:
                pass

        # Active asset price (most recently traded or scanned)
        price_line = ""
        if self._last_asset_price:
            # Show the asset from the latest open trade, or just the last scanned
            active_asset = None
            if controller:
                open_trades = [t for t in controller._session_trades if t.get("result") is None]
                if open_trades:
                    active_asset = open_trades[-1].get("asset")
            if not active_asset:
                active_asset = next(iter(self._last_asset_price))
            price = self._last_asset_price.get(active_asset)
            if price:
                price_line = f"\n━━━━━━━━━━━━━━\n{active_asset} ${price:,.2f}"

        full_msg = (
            f"⚡ {state_msg}\n"
            f"━━━━━━━━━━━━━━\n"
            f"Runtime:  {runtime_str}  |  {candles} candles\n"
            f"Trades:   {trades_str}\n"
            f"P&L:      {pnl_str}\n"
            f"💼 ${deposit:,.2f}{balance_line}"
            f"{price_line}"
        )
        await self.notifier.update_status_message(full_msg.strip())

    async def _cycle(self):
        """Single event-scheduled cycle."""
        # 1. Check enabled configuration and balance
        enabled = [a for a, cfg in self.pairs_config.items() if cfg.get("enabled")]
        if not enabled:
            await asyncio.sleep(5)
            return

        # 1a. Check toxic hours block (UTC)
        _block_hours_str = settings.TRADE_BLOCK_HOURS_UTC
        if _block_hours_str:
            try:
                _block_hours = [int(h.strip()) for h in _block_hours_str.split(",") if h.strip()]
                _current_utc_hour = datetime.now(timezone.utc).hour
                if _current_utc_hour in _block_hours:
                    await self._update_status(
                        f"🚫 Toxic hour: {_current_utc_hour:02d}:xx UTC — торговля заблокирована.\n"
                        f"Блок-часы: {_block_hours_str}"
                    )
                    await asyncio.sleep(30)
                    return
            except Exception:
                pass

        position_usd = settings.FIXED_POSITION_SIZE_USD
        if hasattr(self, '_controller') and self._controller:
            pct = self._controller._config.get("position_pct", settings.POSITION_SIZE_PCT)
            deposit = self._controller._deposit
            position_usd = deposit * pct / 100
            if position_usd < 0.10:
                await asyncio.sleep(5)
                return

        # 2. Fetch the upcoming 5-minute active markets
        markets = await self.scanner.scan_active_markets(enabled)
        if not markets:
            now = datetime.now(timezone.utc)
            now_ts = int(now.timestamp())
            next_interval_ts = now_ts + (300 - now_ts % 300)
            next_time = datetime.fromtimestamp(next_interval_ts, timezone.utc).strftime('%H:%M:%S')
            await self._update_status(f"Ожидаю старта следующей 5-минутки.\nВернусь к работе в {next_time} UTC...")
            await asyncio.sleep(2)
            return
            
        self._stats["scanned"] += len(markets)

        # 3. IMMEDIATELY subscribe to WebSocket prizes to fill cache during dive
        token_ids_to_sub = []
        for m in markets:
            if m.get("yes_token"): token_ids_to_sub.append(m["yes_token"])
            if m.get("no_token"): token_ids_to_sub.append(m["no_token"])
        
        # DEBUG: log token IDs found
        for m in markets:
            logger.debug(
                f"Market {m.get('asset')}: yes_token='{m.get('yes_token')}', "
                f"no_token='{m.get('no_token')}', "
                f"yes_price={m.get('yes_price')}, no_price={m.get('no_price')}"
            )

        if token_ids_to_sub:
            logger.debug(f"Subscribing to {len(token_ids_to_sub)} token price streams via WebSocket...")
            await self.ws_client.subscribe(token_ids_to_sub)

            # Fetch fresh ask-side VWAP prices as a baseline at start of cycle
            from connectors.polymarket import get_ask_vwap, get_orderbook
            for tid in token_ids_to_sub:
                # DEBUG: dump raw orderbook for first token
                book = await get_orderbook(tid)
                if book:
                    asks = book.get("asks", [])[:3]
                    bids = book.get("bids", [])[:3]
                    logger.debug(f"Orderbook {tid[:16]}... top3 asks={asks}, top3 bids={bids}")
                else:
                    logger.warning(f"[DEBUG] Orderbook EMPTY for {tid[:16]}...")

                if self.ws_client.get_price(tid) is None:
                    vwap = await get_ask_vwap(tid, position_usd)
                    logger.info(f"[DEBUG] Baseline VWAP for {tid[:16]}... = {vwap}")
                    if vwap is not None:
                        self.ws_client.live_prices_cache[tid] = vwap
                        self.ws_client.last_update_ts[tid] = time.time()
        else:
            logger.warning(f"[DEBUG] NO token IDs found! Markets have no yes_token/no_token. Cannot subscribe WS or fetch VWAP.")

        # 4. Calculate pinpoint execution timings
        now = datetime.now(timezone.utc)
        closest_market = min(markets, key=lambda m: m["end_time"])
        end_time = closest_market["end_time"]
        
        window_seconds = settings.SECONDS_BEFORE_EXPIRY
        
        target_eval_time = end_time - timedelta(seconds=window_seconds)
        warmup_start_time = target_eval_time - timedelta(seconds=5)
        
        # Clean up entries (Removed with re-enter logic)
        

        sleep_to_warmup = (warmup_start_time - now).total_seconds()

        if sleep_to_warmup > 0:
            target_str = target_eval_time.strftime('%H:%M:%S')
            assets_found = ", ".join([m["asset"] for m in markets])

            if getattr(self, "_last_announced_market", None) != end_time:
                await self._update_status(f"Нашел активные маркеты: {assets_found}.\nСплю и жду ровно до {target_str} (UTC) для входа.")
                self._last_announced_market = end_time

            logger.info(f"Sniper sleeping for {sleep_to_warmup:.1f}s until warmup phase (Expiry in {(end_time-now).total_seconds():.1f}s)...")

            # Sleep in chunks — resolve any pending trades while waiting
            sleep_remaining = sleep_to_warmup
            while sleep_remaining > 0 and self.running:
                chunk = min(sleep_remaining, 15)  # wake every 15s to resolve
                await asyncio.sleep(chunk)
                sleep_remaining -= chunk
                if sleep_remaining > 0:
                    await self._resolve_expired()

        # 4. Determine if we are before, during, or after the window
        if now < warmup_start_time:
            # We have more than 5 seconds before the window opens.
            # (Wait logic already handled above in sleep_to_warmup loop)
            pass
            
        if now < target_eval_time:
            # --- WARMUP PHASE (5 seconds before window) ---
            logger.info(f"Sniper Warmup Phase initiated! (Approx 5s to combat window)")
            await self._update_status(f"Проснулся! Готовлюсь к входу...")
            
            # PRE-WARM: Force initialization of CLOB client and sessions before combat window
            if settings.FIVE_MIN_REAL_TRADING:
                asyncio.create_task(asyncio.to_thread(self.executor._get_clob_client))
            
            # Ensure shared session is ready
            from connectors.polymarket import _get_shared_session, get_ask_vwap as _get_ask_vwap
            asyncio.create_task(_get_shared_session())

            # Pre-fetch orderbook depth for all tokens in parallel (zero latency in combat)
            if settings.FIVE_MIN_REAL_TRADING and markets:
                self._depth_cache.clear()
                depth_tasks = {}
                for m in markets:
                    for tid in [m.get("yes_token"), m.get("no_token")]:
                        if tid:
                            depth_tasks[tid] = asyncio.create_task(
                                _get_ask_vwap(tid, position_usd, detail=True)
                            )
                for tid, task in depth_tasks.items():
                    try:
                        result = await task
                        if isinstance(result, dict):
                            self._depth_cache[tid] = result
                            logger.debug(
                                f"[DEPTH PRE-FETCH] {tid[:12]}... "
                                f"depth=${result['depth_usd']:.2f} worst={result['worst_price']}"
                            )
                    except Exception as e:
                        logger.warning(f"[DEPTH PRE-FETCH] Failed for {tid[:12]}...: {e}")

            # Wait for the exact start of the window
            wait_for_window = (target_eval_time - datetime.now(timezone.utc)).total_seconds()
            if wait_for_window > 0:
                await asyncio.sleep(wait_for_window)

        # 5. Combat Window Open! 
        now = datetime.now(timezone.utc)
        if now >= end_time:
            logger.debug("Market expired while syncing. Skipping cycle.")
            return

        if self._last_processed_end == end_time:
            logger.debug(f"Already processed combat for {end_time}. Skipping duplicate cycle.")
            return

        last_rejections = {}
        traded_assets = set()
        _combat_tick = 0

        while datetime.now(timezone.utc) < end_time and self.running:
            _combat_tick += 1
            
            # Fetch Oracle Price (for consensus validation)
            # Only needed for BTC for now (could be expanded)
            oracle_price = None
            if settings.USE_CHAINLINK_VALIDATION:
                oracle_price = oracle_client.get_latest_btc_price()

            # Rapidly grab binance futures prices
            prices = {}
            for asset in enabled:
                price = await self.binance.get_price(asset)
                if price:
                    prices[asset] = price
                    self._last_asset_price[asset] = price
                    self._price_history.setdefault(asset, __import__('collections').deque(maxlen=200)).append((time.time(), price))

            for market in markets:
                asset = market.get("asset")
                if asset not in prices or asset in traded_assets:
                    continue

                # INJECT Zero-Latency WebSockets prices into the market dictionary
                yes_t = market.get("yes_token")
                no_t = market.get("no_token")

                # WS Fallback: if WS price is missing or older than 3s, fetch
                # ask-side VWAP from the orderbook for accurate executable price
                from connectors.polymarket import get_ask_vwap

                async def _ensure_fresh(tid: str, side: str):
                    if not tid: return
                    age = self.ws_client.get_last_update_age(tid)
                    last_rest = self._last_rest_fetch.get(tid, 0)

                    if age > 3.0 and (time.time() - last_rest) > 2.0:
                        logger.info(f"[REST Fallback] Refreshing {asset} {side} via orderbook VWAP (WS age: {age:.1f}s)")
                        rest_price = await get_ask_vwap(tid, position_usd)
                        logger.info(f"[REST Fallback] {asset} {side} VWAP result: {rest_price}")
                        if rest_price:
                            self.ws_client.live_prices_cache[tid] = rest_price
                            self.ws_client.last_update_ts[tid] = time.time()
                        self._last_rest_fetch[tid] = time.time()

                await _ensure_fresh(yes_t, "YES")
                await _ensure_fresh(no_t, "NO")

                ws_yes = self.ws_client.get_price(yes_t) if yes_t else None
                ws_no = self.ws_client.get_price(no_t) if no_t else None

                if yes_t and ws_yes is not None:
                    market["yes_price"] = ws_yes
                if no_t and ws_no is not None:
                    market["no_price"] = ws_no

                # Track CLOB price history for stability filter
                # Only store prices > 0.05 — values like 0.01 are empty orderbook
                # defaults for the losing token and must not pollute stability check
                from collections import deque as _deque
                _now_ts = time.time()
                for _tid, _wp in [(yes_t, ws_yes), (no_t, ws_no)]:
                    if _tid and _wp is not None and _wp > 0.05:
                        if _tid not in self._clob_price_history:
                            self._clob_price_history[_tid] = _deque(maxlen=300)
                        self._clob_price_history[_tid].append((_now_ts, _wp))

                # DEBUG: log every 5th tick to see price movement
                if _combat_tick % 5 == 1:
                    yes_age = self.ws_client.get_last_update_age(yes_t) if yes_t else -1
                    no_age = self.ws_client.get_last_update_age(no_t) if no_t else -1
                    logger.info(
                        f"[COMBAT #{_combat_tick}] {asset} | "
                        f"yes={market.get('yes_price')} (ws={ws_yes}, age={yes_age:.1f}s) | "
                        f"no={market.get('no_price')} (ws={ws_no}, age={no_age:.1f}s) | "
                        f"binance=${prices[asset]:,.2f} vs threshold=${market.get('threshold', '?')}"
                    )

                # --- DYNAMIC THRESHOLD RESOLUTION (STRICT BINANCE) ---
                # We always try to get the FRESH Binance Open at interval start
                # This prevents using junk thresholds from metadata
                try:
                    # Calculate start of the interval strictly (end_time - 300s)
                    interval_start_ts = int(market["end_time"].timestamp()) - 300
                    interval_start_ms = interval_start_ts * 1000
                    threshold = await self.binance_spot.get_historical_open(asset, interval_start_ms)
                    
                    if threshold:
                        # SANITY CHECK: if threshold is > 10% away from current price, it's likely wrong
                        cur_p = prices[asset]
                        diff = abs(threshold - cur_p) / cur_p
                        if diff > 0.10:
                            logger.error(f"STRIKE ERROR: Suspicious threshold for {asset}: ${threshold:,.2f} vs Market ${cur_p:,.2f} (diff {diff:.1%})")
                            continue # Skip this asset for this tick
                            
                        market["threshold"] = threshold
                        # logger.info(f"Strike Set: {asset} = ${threshold:,.2f}")
                    elif market.get("threshold") is None:
                        logger.warning(f"Strike Missing: Failed to get Binance Spot threshold for {asset}")
                        continue # Cannot trade without threshold
                except Exception as e:
                    logger.error(f"Dynamic Resolve Error: {e}")
                    if market.get("threshold") is None: continue

                # Pick depth_info for the winning side token
                _yes_wins = (
                    (market.get("direction") == "above" and prices[asset] > market.get("threshold", 0)) or
                    (market.get("direction") == "below" and prices[asset] < market.get("threshold", float("inf")))
                )
                _winning_tid = market.get("yes_token") if _yes_wins else market.get("no_token")
                depth_info = self._depth_cache.get(_winning_tid) if _winning_tid else None

                # ── FILTER 1: CLOB Price Stability ──────────────────────────────
                # Only active when current winning-token price is already >= MIN_BUY_PRICE.
                # Checks if the price DROPPED below MIN_BUY_PRICE within last STABILITY_SEC.
                # Rejects unstable spikes (was 0.80 → spiked to 0.97 → still volatile).
                # PRICE_STABILITY_SEC=0 → filter disabled
                _STABILITY_SEC = settings.PRICE_STABILITY_SEC
                _cur_winning_price = ws_yes if _yes_wins else ws_no
                if (_STABILITY_SEC > 0 and _winning_tid
                        and _cur_winning_price is not None
                        and _cur_winning_price >= settings.MIN_BUY_PRICE):
                    _clob_hist = self._clob_price_history.get(_winning_tid)
                    if _clob_hist and len(_clob_hist) >= 5:
                        _recent = [p for ts, p in _clob_hist if _now_ts - ts <= _STABILITY_SEC]
                        if _recent and min(_recent) < settings.MIN_BUY_PRICE:
                            _msg = (
                                f"CLOB нестабильна: мин {min(_recent):.4f} < "
                                f"{settings.MIN_BUY_PRICE} за {_STABILITY_SEC:.1f}с"
                            )
                            logger.info(f"[REJECT] {asset} {_msg}")
                            last_rejections[asset] = _msg
                            continue

                # ── FILTER 2: Binance Momentum ───────────────────────────────────
                # Reject if BTC is creeping back toward threshold (distance shrinking).
                # Compares avg distance of last 5 ticks vs previous 5 ticks.
                # MOMENTUM_LOOKBACK_TICKS=0 → filter disabled
                _MOMENTUM_TICKS = settings.MOMENTUM_LOOKBACK_TICKS
                _asset_hist = list(self._price_history.get(asset, []))
                if _MOMENTUM_TICKS > 0 and threshold and len(_asset_hist) >= _MOMENTUM_TICKS:
                    _recent_b = [p for _, p in _asset_hist[-_MOMENTUM_TICKS:]]
                    _mid = len(_recent_b) // 2
                    _dist_old = sum(abs(p - threshold) for p in _recent_b[:_mid]) / _mid
                    _dist_new = sum(abs(p - threshold) for p in _recent_b[_mid:]) / (_len := len(_recent_b) - _mid)
                    # momentum_pct from controller config, default 25%
                    _mom_threshold = 1.0 - (getattr(self, '_controller', None) and
                                            self._controller._config.get('momentum_pct', 25) or 25) / 100
                    if _dist_new < _dist_old * _mom_threshold:  # distance shrinking beyond threshold → retreating
                        _msg = (
                            f"Momentum к порогу: "
                            f"dist {_dist_old:.2f}$ → {_dist_new:.2f}$ (-{(1 - _dist_new/_dist_old)*100:.0f}%)"
                        )
                        logger.info(f"[REJECT] {asset} {_msg}")
                        last_rejections[asset] = _msg
                        continue
                # ────────────────────────────────────────────────────────────────

                signal = calculate_snipe_signal(
                    market, prices[asset],
                    position_usd=position_usd,
                    candle_open=market.get("threshold"),
                    depth_info=depth_info,
                    oracle_price=oracle_price if asset == "BTC" else None
                )
                if not signal:
                    continue
                    
                if "error" in signal:
                    last_rejections[asset] = signal["error"]
                    continue

                self._stats["signals"] += 1
                alert_id = self.shadow.log_signal(signal)

                if signal.get("is_profitable", False):
                    self._stats["profitable"] += 1
                    market_id = signal["market_id"]

                    logger.info(
                        f"SNIPE: {asset} {signal['direction']} | "
                        f"buy@{signal['buy_price']:.4f} "
                        f"binance=${prices[asset]:,.2f} "
                        f"dist={signal['distance_pct']:.3f}% | "
                        f"net={signal['net_profit_pct']:.2f}% "
                        f"(${signal['net_profit_usd']:.2f}) | "
                        f"{signal['time_to_expiry_sec']}s left"
                    )

                    if settings.FIVE_MIN_REAL_TRADING and alert_id:
                        # Pass token IDs from market to signal for executor
                        signal["yes_token"] = market.get("yes_token")
                        signal["no_token"] = market.get("no_token")
                        trade_res = await self.executor.execute_trade(
                            signal, alert_id,
                            usdt_amount=position_usd,
                        )

                        filled = trade_res and trade_res.get("status") in ("full", "partial", "matched")
                        if filled:
                            self._stats["trades"] += 1
                            self._last_balance_ts = 0
                            # Only notify on successful fill
                            if self.notifier and hasattr(self.notifier, 'send_signal_alert'):
                                asyncio.create_task(self.notifier.send_signal_alert(signal, alert_id=alert_id))
                        else:
                            # Order rejected — notify with rejection reason
                            err = (trade_res or {}).get("error", "Нет ликвидности") if trade_res else "Нет ответа от биржи"
                            if self.notifier and hasattr(self.notifier, 'send_message'):
                                side = "YES" if "yes" in signal["direction"] else "NO"
                                asyncio.create_task(self.notifier.send_message(
                                    f"❌ <b>REJECTED — {asset} {side}</b>\n"
                                    f"Цена: {signal['buy_price']:.4f}  |  {signal['time_to_expiry_sec']}s\n"
                                    f"{err}"
                                ))

                        # Block re-entry for this asset regardless of success/failure
                        traded_assets.add(asset)
                        if asset in last_rejections:
                            del last_rejections[asset]
                    elif not settings.FIVE_MIN_REAL_TRADING:
                        # Shadow mode — always notify
                        if self.notifier and hasattr(self.notifier, 'send_signal_alert'):
                            asyncio.create_task(self.notifier.send_signal_alert(signal, alert_id=alert_id))
                        traded_assets.add(asset)
                        if asset in last_rejections:
                            del last_rejections[asset]

            # If all enabled tracking assets traded, break early
            if len(traded_assets) >= len(markets):
                break

            # Ultra-tight combat tick (20Hz)
            await asyncio.sleep(0.05)

        if last_rejections and hasattr(self.notifier, "send_message"):
            def _esc(s: str) -> str:
                return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
            lines = "\n".join(f"{asset}  {_esc(err)}" for asset, err in last_rejections.items())
            combined_msg = f"⏭ <b>Skipped</b>\n━━━━━━━━━━━━━━\n{lines}"
            await getattr(self.notifier, "send_message")(combined_msg)

        self._depth_cache.clear()

        # 6. Mark as processed & Spawn background task for resolution
        self._last_processed_end = end_time
        wait_for_expiry = (end_time - now).total_seconds()
        asyncio.create_task(self._resolve_in_background(wait_for_expiry, end_time, markets))
        logger.info("Spawned background resolution task. Cycle complete.")

    async def _resolve_in_background(self, wait_for_expiry: float, end_time: datetime, markets: dict):
        """Background task to wait for expiry, capture exit price, and poll resolution."""
        try:
            if wait_for_expiry > 0:
                logger.info(f"[BG-RESOLVE] Waiting {wait_for_expiry:.0f}s for market expiry...")
                await asyncio.sleep(wait_for_expiry)
            
            # 1. Capture Binance exit prices ASAP at expiry
            exit_prices = {}
            for asset in self.pairs_config:
                if self.pairs_config[asset]["enabled"]:
                    try:
                        price = await self.binance.get_price(asset)
                        exit_prices[asset] = price
                    except Exception as e:
                        logger.error(f"[BG-RESOLVE] Failed to capture exit price for {asset}: {e}")

            # 2. Smart Polling for resolution (max 10 mins)
            logger.info("[BG-RESOLVE] Market expired. Polling Gamma API for resolution status...")
            poll_start = time.time()
            is_resolved = False
            
            # Use the first available market ID from the list to poll
            poll_mid = None
            if markets and len(markets) > 0:
                poll_mid = markets[0].get("market_id")

            if poll_mid:
                import httpx
                while time.time() - poll_start < 600: # 10 min timeout
                    try:
                        async with httpx.AsyncClient(timeout=10.0) as h:
                            r = await h.get(f"https://gamma-api.polymarket.com/markets/{poll_mid}")
                            if r.status_code == 200:
                                m_data = r.json()
                                # Check resolution via token prices/outcomePrices (not 'resolved' field — Gamma returns null)
                                import json as _j
                                _pr = m_data.get("outcomePrices", [])
                                if isinstance(_pr, str):
                                    try: _pr = _j.loads(_pr)
                                    except: _pr = []
                                _price_settled = any(
                                    float(p) >= 0.99 for p in _pr
                                    if str(p).replace('.', '', 1).lstrip('-').isdigit()
                                ) if _pr else False
                                _token_settled = any(
                                    float(t.get("price", 0)) >= 0.99
                                    for t in m_data.get("tokens", [])
                                )
                                if m_data.get("resolved") is True or _price_settled or _token_settled:
                                    logger.info(f"[BG-RESOLVE] ✅ Market {poll_mid} RESOLVED! Proceeding.")
                                    is_resolved = True
                                    break
                    except Exception as poll_err:
                        logger.warning(f"[BG-RESOLVE] Polling error: {poll_err}")
                    await asyncio.sleep(15)
            else:
                logger.warning("[BG-RESOLVE] No market_id found in markets list for polling.")
            
            if not is_resolved:
                logger.info("[BG-RESOLVE] Polling timed out. Running best-effort resolution.")

            # 3. Finalize resolution and redemption
            await self._resolve_expired(manual_exit_prices=exit_prices)
            logger.info("[BG-RESOLVE] Background resolution complete.")
            
        except Exception as e:
            logger.error(f"[BG-RESOLVE] Critical error in background resolution: {e}")


    async def _resolve_expired(self, manual_exit_prices: dict = None):
        unresolved = self.shadow.get_unresolved_alerts()
        now = datetime.now(timezone.utc)

        for alert in unresolved:
            if alert.time_to_expiry_sec is not None:
                expected_end = alert.timestamp.replace(
                    tzinfo=timezone.utc
                ) + __import__("datetime").timedelta(
                    seconds=alert.time_to_expiry_sec + 10
                )
                if now < expected_end:
                    continue

            asset = alert.asset
            if asset:
                # Use manual_exit_prices (captured at exact expiry) if available
                if manual_exit_prices and asset in manual_exit_prices:
                    exit_price = manual_exit_prices[asset]
                else:
                    # Fallback for old alerts
                    exit_price = alert.binance_price or alert.shadow_entry_price
                    
                if not exit_price:
                    logger.warning(f"[RESOLVE] {asset} alert {alert.id} has no stored price, fetching from Binance Spot")
                    exit_price = await self.binance_spot.get_price(asset)
                if exit_price:
                    logger.info(f"[RESOLVE] {asset} alert {alert.id} RESOLVED: exit_price={exit_price:,.2f}, threshold={alert.threshold:,.2f} (Source: Binance Spot)")
                    self.shadow.resolve_alert(alert.id, exit_price)

                    if hasattr(self, '_controller') and self._controller:
                        # 1. Determine if this signal would have been a WIN or LOSS
                        buy_side = alert.direction or "" # buy_yes | buy_no
                        market_dir = alert.market_direction or "above" # default for legacy
                        
                        # Fallback for legacy: if direction starts with 'above' or 'below', it's the market dir
                        if market_dir == "above" and buy_side in ("above", "below"):
                             market_dir = buy_side

                        threshold = alert.threshold or 0
                        
                        if market_dir == "above":
                             # YES wins if P > T. NO wins if P <= T.
                             if "yes" in buy_side:
                                  won = exit_price > threshold
                             else:
                                  won = exit_price <= threshold
                        else:
                             # BELOW market: YES wins if P < T. NO wins if P >= T.
                             if "yes" in buy_side:
                                  won = exit_price < threshold
                             else:
                                  won = exit_price >= threshold

                        # 2. Check the database to see if we ACTUALLY entered this trade
                        session = get_session(settings.DB_PATH)
                        trade = session.query(FiveMinTrade).filter_by(alert_id=alert.id).first()
                        
                        if trade:
                            # This was a REAL trade — attempt immediate redemption.
                            # The blockchain is the ONLY source of truth for WIN/LOSS.
                            # Local Binance math is used for signal generation only, NOT for
                            # determining outcome (oracle may use a different price source).
                            buy_price = trade.poly_avg_price or 0
                            pos_usd = (trade.poly_quantity * buy_price) if buy_price > 0 else settings.FIXED_POSITION_SIZE_USD
                            market_id = trade.condition_id or trade.market_id or ''

                            logger.info(f"[RESOLVE] Local math: {'WIN' if won else 'LOSS'} | Attempting immediate redeem for {asset}...")
                            redeemed = False
                            if settings.FIVE_MIN_REAL_TRADING and market_id:
                                redeemed = await self.executor.redeem_winning_position(market_id)

                            if redeemed:
                                # Blockchain confirmed WIN — money received.
                                pnl = (1.0 - buy_price) * trade.poly_quantity
                                self._consecutive_losses = 0
                                trade.status = 'closed'
                                trade.poly_payout = pnl
                                trade.total_pnl = pnl
                                self._controller.update_deposit(pnl)
                                self._last_balance_ts = 0
                                asyncio.create_task(self._update_status())
                                logger.info(f"[RESOLVE] ✅ WIN CONFIRMED via redeem for {asset}: +${pnl:.2f}")
                                session.commit()
                                await self._controller.send_close_alert(
                                    alert_id=alert.id, won=True,
                                    pnl_usd=pnl, exit_price=exit_price, redeemed=True,
                                )
                            else:
                                # Redeem failed — Polygon oracle likely hasn't settled the market yet.
                                # This is NOT a confirmed loss. keep status='open' so the
                                # redeem monitor (5-min loop) retries until it succeeds or times out.
                                # FIX: Never increment consecutive_losses on a revert — it's a timing
                                # issue, NOT proof of loss (confirmed: force_redeem recovers 100% of
                                # these trades once oracle settles, ~5-30 min after expiry).
                                trade.status = 'open'
                                session.commit()
                                logger.warning(
                                    f"[RESOLVE] Redeem pending for {asset} market={market_id[:16]}... "
                                    f"Oracle not settled yet. Monitor will retry every 5 min."
                                )
                        else:
                            # No DB trade found — signal was fired but order was rejected/not placed
                            if settings.FIVE_MIN_REAL_TRADING:
                                # In REAL mode: rejected order = no position, nothing to resolve
                                logger.info(f"[RESOLVE] REAL mode: alert {alert.id} has no trade entry (order was rejected). Skipping.")
                                session.close()
                                continue
                            # Shadow trade — no real execution, but still notify
                            buy_price = alert.buy_price or 0
                            pos_usd = alert.position_usd or settings.FIXED_POSITION_SIZE_USD
                            pnl = (1.0 - buy_price) * pos_usd if buy_price > 0 else 0
                            logger.info(f"[RESOLVE] Shadow {alert.id} resolved as {'WIN' if won else 'LOSS'} pnl={pnl:.2f}")
                            if won:
                                self._controller.update_deposit(pnl)
                            else:
                                self._controller.update_deposit(-pos_usd)
                                self._consecutive_losses += 1
                                if self._consecutive_losses >= settings.MAX_CONSECUTIVE_LOSSES:
                                    logger.error(f"[SAFE-STOP] {self._consecutive_losses} consecutive losses.")
                                    self.running = False
                            asyncio.create_task(self._update_status())
                            await self._controller.send_close_alert(
                                alert_id=alert.id, won=won,
                                pnl_usd=pnl if won else -pos_usd,
                                exit_price=exit_price, redeemed=False,
                            )

                        session.close()

    async def _check_market_resolution(self, market_id: str) -> tuple[bool, str | None]:
        """Ask Polymarket Gamma API if market is resolved and who won.

        Returns (resolved, winner) where winner is 'YES', 'NO', or None (unknown/cancelled).
        """
        import httpx
        try:
            async with httpx.AsyncClient(timeout=10.0) as h:
                r = await h.get(f"https://gamma-api.polymarket.com/markets/{market_id}")
                if r.status_code != 200:
                    return False, None
                d = r.json()
                # NOTE: Do NOT check d.get("resolved") — Gamma API returns null even for
                # settled markets. Rely exclusively on token prices and outcomePrices.

                # Primary: tokens[] array — winning token has price ≈ 1.0
                for token in d.get("tokens", []):
                    try:
                        if float(token.get("price", 0)) >= 0.99:
                            return True, token.get("outcome", "").upper()
                    except (ValueError, TypeError):
                        pass
                # Fallback: outcomePrices ["1","0"] → YES won; ["0","1"] → NO won
                # Gamma API returns this as a JSON string '["1","0"]', not a list — must parse
                prices_raw = d.get("outcomePrices", [])
                if isinstance(prices_raw, str):
                    try:
                        import json as _json
                        prices_raw = _json.loads(prices_raw)
                    except Exception:
                        prices_raw = []
                if len(prices_raw) >= 2:
                    try:
                        if float(prices_raw[0]) >= 0.99:
                            return True, "YES"
                        if float(prices_raw[1]) >= 0.99:
                            return True, "NO"
                    except (ValueError, TypeError):
                        pass
                # No definitive winner found — market still in progress
                return False, None
        except Exception as e:
            logger.warning(f"[MONITOR] Gamma API error for market {market_id}: {e}")
            return False, None

    async def _redeem_monitor_loop(self):
        """Background task: for each open trade, ask Polymarket oracle who won, then act."""
        logger.info("[MONITOR] Монитор запущен (первая проверка через 30с)")
        await asyncio.sleep(30)

        while True:
            # If bot has stopped, keep looping only while there are open trades
            if not self.running:
                _s = get_session(settings.DB_PATH)
                try:
                    _remaining = _s.query(FiveMinTrade).filter(FiveMinTrade.status == 'open').count()
                finally:
                    _s.close()
                if _remaining == 0:
                    logger.info("[MONITOR] Bot stopped, no open trades — monitor exiting.")
                    break
                logger.info(f"[MONITOR] Bot stopped but {_remaining} open trade(s) remain — continuing to monitor.")

            try:
                if not settings.FIVE_MIN_REAL_TRADING:
                    await asyncio.sleep(120)
                    continue

                session = get_session(settings.DB_PATH)
                try:
                    open_trades = session.query(FiveMinTrade).filter(FiveMinTrade.status == 'open').all()

                    if not open_trades:
                        logger.debug("[MONITOR] No open trades.")
                        await asyncio.sleep(120)
                        continue

                    logger.info(f"[MONITOR] {len(open_trades)} open trade(s) — checking Polymarket oracle...")

                    for trade in open_trades:
                        gamma_market_id = trade.market_id  # numeric ID for Gamma API
                        condition_id = trade.condition_id or trade.market_id  # 0x... for redeem

                        if not gamma_market_id:
                            continue

                        trade_ts = (trade.timestamp or datetime.utcnow()).replace(tzinfo=None)
                        age_min = (datetime.utcnow() - trade_ts).total_seconds() / 60

                        # Ask Polymarket oracle
                        resolved, winner = await self._check_market_resolution(gamma_market_id)

                        if not resolved:
                            logger.info(f"[MONITOR] {trade.asset} market={gamma_market_id} not resolved yet (age={age_min:.1f}m). Waiting...")
                            continue

                        our_side = (trade.poly_side or "").upper()  # "YES" or "NO"
                        buy_price = trade.poly_avg_price or 0
                        pos_usd = trade.poly_quantity * buy_price

                        logger.info(f"[MONITOR] {trade.asset} market={gamma_market_id} RESOLVED: winner={winner}, our_side={our_side}")

                        if winner is None:
                            # Cancelled/invalid market — try redeem for refund
                            logger.info(f"[MONITOR] Market cancelled/invalid — attempting refund redeem...")
                            success = await self.executor.redeem_winning_position(condition_id)
                            if success:
                                pnl = (1.0 - buy_price) * trade.poly_quantity
                                trade.status = 'closed'
                                trade.poly_payout = pnl
                                trade.total_pnl = pnl
                                session.commit()
                                if hasattr(self, '_controller') and self._controller:
                                    self._controller.update_deposit(pnl)
                                    self._consecutive_losses = 0
                                    asyncio.create_task(self.notifier.send_redeem_success(trade.asset, pnl, alert_id=trade.alert_id))
                                asyncio.create_task(self._update_status())
                            else:
                                logger.warning(f"[MONITOR] Refund redeem failed for {trade.asset}, will retry.")
                            continue

                        won = (our_side == winner)

                        if won:
                            # We're on the winning side — redeem on-chain
                            success = await self.executor.redeem_winning_position(condition_id)
                            if success:
                                pnl = (1.0 - buy_price) * trade.poly_quantity
                                trade.status = 'closed'
                                trade.poly_payout = pnl
                                trade.total_pnl = pnl
                                session.commit()
                                logger.info(f"[MONITOR] ✅ WIN — {trade.asset} +${pnl:.2f}")
                                if hasattr(self, '_controller') and self._controller:
                                    self._controller.update_deposit(pnl)
                                    self._consecutive_losses = 0
                                    asyncio.create_task(self.notifier.send_redeem_success(trade.asset, pnl, alert_id=trade.alert_id))
                                asyncio.create_task(self._update_status())
                            else:
                                # Oracle resolved but tx failed — retry next cycle
                                logger.warning(f"[MONITOR] WIN but redeem tx failed for {trade.asset}, will retry.")
                        else:
                            # Oracle confirmed we lost — mark immediately, no redeem
                            trade.status = 'closed'
                            trade.total_pnl = -pos_usd
                            session.commit()
                            self._consecutive_losses += 1
                            logger.error(
                                f"[MONITOR] ❌ LOSS — {trade.asset} oracle={winner}, we bought={our_side} "
                                f"({self._consecutive_losses}/{settings.MAX_CONSECUTIVE_LOSSES})"
                            )
                            if hasattr(self, '_controller') and self._controller:
                                self._controller.update_deposit(-pos_usd)
                                asyncio.create_task(self._update_status())
                                await self._controller.send_close_alert(
                                    alert_id=trade.alert_id, won=False,
                                    pnl_usd=-pos_usd, exit_price=0, redeemed=False,
                                )
                                if self._consecutive_losses >= settings.MAX_CONSECUTIVE_LOSSES:
                                    logger.error(f"[SAFE-STOP] {self._consecutive_losses} consecutive losses. Stopping.")
                                    self.running = False
                                    deposit = self._controller._deposit if self._controller else 0
                                    asyncio.create_task(self.notifier.send_message(
                                        f"🛑 <b>SAFE-STOP</b>\n"
                                        f"━━━━━━━━━━━━━━\n"
                                        f"{self._consecutive_losses} consecutive losses — bot stopped.\n"
                                        f"💼 ${deposit:,.2f}"
                                    ))
                finally:
                    session.close()
                await asyncio.sleep(120)  # check every 2 min
            except Exception as e:
                logger.error(f"[MONITOR] Error: {e}")
                await asyncio.sleep(30)
                await asyncio.sleep(30)


    def stop(self):
        self.running = False
        if self.ws_client:
            asyncio.create_task(self.ws_client.stop())
        logger.info("Penny Sniper: stopped")

    @staticmethod
    async def run_standalone():
        """Run standalone (for Docker)."""
        from connectors.binance_futures import BinanceFuturesConnector
        from notifications.telegram_bot import TelegramNotifier

        init_db(settings.DB_PATH)

        binance = BinanceFuturesConnector()
        if not await binance.connect():
            logger.error("Binance connection failed, exiting")
            return

        notifier = TelegramNotifier()

        bot = FiveMinBot(binance=binance, notifier=notifier)
        try:
            await bot.start()
        except (KeyboardInterrupt, asyncio.CancelledError):
            bot.stop()
        finally:
            await binance.close()


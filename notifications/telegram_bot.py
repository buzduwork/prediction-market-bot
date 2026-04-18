"""
Telegram controller for Penny Sniper bot.

Full bot lifecycle via Telegram:
  /start  → Setup wizard (configure params) → [▶️ START]
  Running → alerts with deposit balance
  [⏹ STOP] → session statement

Commands:
  /start     — setup wizard
  /stop      — stop bot + session report
  /status    — current status
  /deposit   — current deposit
"""

from __future__ import annotations

import asyncio
import json
import os
import time
from datetime import datetime, timezone
from loguru import logger
from config import settings

_CONFIG_FILE = "user_config.json"

try:
    from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
    from telegram.ext import (
        Application, CommandHandler, CallbackQueryHandler,
        MessageHandler, ContextTypes, filters,
    )
    HAS_TELEGRAM = True
except ImportError:
    HAS_TELEGRAM = False
    logger.warning("python-telegram-bot not installed — Telegram disabled")


class TelegramController:
    """Telegram-based control panel for the Penny Sniper."""

    def __init__(self, binance):
        self.binance = binance
        self.app = None
        self._bot = None          # FiveMinBot instance
        self._bot_task = None     # asyncio.Task running the bot
        self._editing_param = None  # which param user is editing
        self._status_msg_ids = {} # chat_id -> message_id

        # Session tracking
        self._session_start: datetime | None = None
        self._deposit = 0.0
        self._initial_deposit = 0.0
        self._session_trades: list[dict] = []  # full trade log for session report

        # Editable config (applied to settings before bot start)
        self._config = {
            "mode": "real",  # "shadow" or "real"
            "max_buy_price": settings.MAX_BUY_PRICE,
            "seconds_before": settings.SECONDS_BEFORE_EXPIRY,
            "min_profit": settings.MIN_NET_PROFIT_PERCENT,
            "min_buy_price": settings.MIN_BUY_PRICE,
            "position_pct": settings.POSITION_SIZE_PCT,
            "deposit": 1000.0,
            "max_losses": settings.MAX_CONSECUTIVE_LOSSES,
            "min_candle_body": settings.MIN_CANDLE_BODY_USD,
            "momentum_pct": 25,      # % shrinkage in BTC distance to trigger momentum reject
            "stability_sec": 1.0,    # seconds CLOB price must stay >= MIN_BUY_PRICE
            "assets": ["BTC"],
        }
        # Load persisted config (survives Docker restarts)
        if os.path.exists(_CONFIG_FILE):
            try:
                saved = json.loads(open(_CONFIG_FILE).read())
                self._config.update(saved)
                logger.info(f"[CONFIG] Loaded persisted config: MAX_BUY={self._config['max_buy_price']} SECONDS={self._config['seconds_before']}")
            except Exception as e:
                logger.warning(f"[CONFIG] Failed to load {_CONFIG_FILE}: {e}")

        if HAS_TELEGRAM and settings.TELEGRAM_TOKEN:
            self.app = Application.builder().token(settings.TELEGRAM_TOKEN).build()
            self._setup_handlers()
            
            from strategy.trade_executor import TradeExecutor
            self._executor = TradeExecutor(notifier=self) if settings.FIVE_MIN_REAL_TRADING else None
            
            logger.info("Telegram controller initialized")
        else:
            self._executor = None
            logger.warning("Telegram: no token, controller disabled")

    def _setup_handlers(self):
        self.app.add_handler(CommandHandler("start", self._cmd_start))
        self.app.add_handler(CommandHandler("stop", self._cmd_stop))
        self.app.add_handler(CommandHandler("status", self._cmd_status))
        self.app.add_handler(CommandHandler("deposit", self._cmd_deposit))
        self.app.add_handler(CommandHandler("min_buy", self._cmd_min_buy))
        self.app.add_handler(CallbackQueryHandler(self._handle_callback))
        self.app.add_handler(
            MessageHandler(filters.TEXT & ~filters.COMMAND, self._handle_text)
        )

    # ── Helpers ──

    def _get_allowed_chat_ids(self) -> list[str]:
        ids = [settings.TELEGRAM_CHAT_ID] if settings.TELEGRAM_CHAT_ID else []
        friend_id = "1664115219"
        if friend_id not in ids:
            ids.append(friend_id)
        return ids

    def _is_authorized(self, update: Update) -> bool:
        chat_id = str(update.effective_chat.id)
        return chat_id in self._get_allowed_chat_ids()

    def _is_running(self) -> bool:
        return self._bot is not None and self._bot.running

    # ── Send message (used by FiveMinBot) ──

    async def send_message(self, text: str, reply_markup=None):
        if not self.app:
            logger.debug(f"TG (not sent): {text[:80]}")
            return
            
        for cid in self._get_allowed_chat_ids():
            try:
                # When forcing a regular message, delete old status message to keep it at the very bottom later
                msg_id = self._status_msg_ids.get(cid)
                if msg_id:
                    try:
                        await self.app.bot.delete_message(chat_id=cid, message_id=msg_id)
                    except Exception:
                        pass
                    self._status_msg_ids[cid] = None
                    
                try:
                    await self.app.bot.send_message(
                        chat_id=cid,
                        text=text, parse_mode="HTML",
                        reply_markup=reply_markup,
                    )
                except Exception as e:
                    logger.warning(f"TG HTML parse failed for {cid}, retrying as plain text: {e}")
                    await self.app.bot.send_message(
                        chat_id=cid,
                        text=text,
                    )
            except Exception as e:
                logger.error(f"TG send error to {cid}: {e}")

    def _running_keyboard(self, chat_id: str = None) -> InlineKeyboardMarkup:
        """Persistent keyboard shown while bot is running."""
        OWNER_ID = settings.TELEGRAM_OWNER_ID
        buttons = [
            [
                InlineKeyboardButton("📊 STATS", callback_data="show_stats"),
                InlineKeyboardButton("⏹ STOP BOT", callback_data="stop_bot"),
                InlineKeyboardButton("🔄 REDEEM ALL", callback_data="redeem_all"),
            ]
        ]
        # Withdraw — owner only
        if OWNER_ID and str(chat_id) == OWNER_ID:
            buttons.append([
                InlineKeyboardButton("💸 WITHDRAW", callback_data="withdraw_start"),
            ])
        return InlineKeyboardMarkup(buttons)

    async def update_status_message(self, text: str):
        """Send or update the bottom-anchored status message with STATS + STOP buttons."""
        if not self.app:
            logger.debug(f"TG Status: {text[:80]}")
            return

        for cid in self._get_allowed_chat_ids():
            try:
                keyboard = self._running_keyboard(chat_id=cid) if self._is_running() else None
                msg_id = self._status_msg_ids.get(cid)
                if msg_id:
                    try:
                        await self.app.bot.delete_message(chat_id=cid, message_id=msg_id)
                    except Exception:
                        pass

                msg = await self.app.bot.send_message(
                    chat_id=cid,
                    text=text, parse_mode="HTML",
                    reply_markup=keyboard,
                )
                self._status_msg_ids[cid] = msg.message_id
            except Exception as e:
                logger.error(f"TG update_status_message error to {cid}: {e}")

    async def send_signal_alert(self, signal: dict, alert_id: int | None = None):
        """Send trade alert with deposit balance and trade number."""
        asset = signal["asset"]
        pos_usd = signal.get("position_usd", 0)
        mode = "🔴 LIVE" if settings.FIVE_MIN_REAL_TRADING else "👁 SHADOW"

        # Register trade in session log — use alert_id (DB primary key) as trade number
        # so Telegram #N == DB Alert.id == FiveMinTrade.alert_id
        trade_num = alert_id if alert_id is not None else len(self._session_trades) + 1
        market_direction = signal.get("market_direction", "above")
        trade_record = {
            "num": trade_num, "alert_id": alert_id, "asset": asset,
            "direction": signal["direction"], "market_direction": market_direction,
            "buy_price": signal["buy_price"],
            "binance_price": signal["binance_price"], "threshold": signal["threshold"],
            "distance_pct": signal["distance_pct"], "position_usd": pos_usd,
            "net_profit_pct": signal["net_profit_pct"], "net_profit_usd": signal["net_profit_usd"],
            "fee_pct": signal["fee_pct"], "time_to_expiry_sec": signal["time_to_expiry_sec"],
            "opened_at": datetime.now(timezone.utc), "result": None, "pnl_usd": None,
        }
        self._session_trades.append(trade_record)

        side = self._side_label(signal["direction"])
        bet_dir = self._bet_direction_text(market_direction, signal["direction"])
        ttl = int(signal["time_to_expiry_sec"])

        tg = (
            f"<b>🎯 #{trade_num} | {asset} → {side}</b>\n"
            f"━━━━━━━━━━━━━━\n"
            f"<b>Action:</b>   BUY {side} @ <b>{signal['buy_price']:.4f}</b>\n"
            f"<b>Profit:</b>   <b>+{signal['net_profit_pct']:.2f}%</b> (+${signal['net_profit_usd']:.2f})\n"
            f"<b>Distance:</b> {signal['distance_pct']:.3f}% | {ttl}s left\n"
            f"━━━━━━━━━━━━━━\n"
            f"<b>Bet:</b>  {asset} {bet_dir} <b>${signal['threshold']:,.2f}</b>\n"
            f"<b>Now:</b>  ${signal['binance_price']:,.2f}\n"
            f"━━━━━━━━━━━━━━\n"
            f"<b>Stake:</b> ${pos_usd:.2f}  |  💼 ${self._deposit:,.2f}  |  {mode}"
        )
        if self.app:
            keyboard = self._running_keyboard()
            for cid in self._get_allowed_chat_ids():
                try:
                    await self.app.bot.send_message(chat_id=cid, text=tg, parse_mode="HTML", reply_markup=keyboard)
                except Exception as e:
                    logger.error(f"TG alert error: {e}")

    async def send_execution_report(self, asset: str, side: str, result: dict):
        """Send concise fill confirmation."""
        status = result.get("status")
        requested = result.get("requested", 0)
        filled_usd = result.get("filled", requested)
        price = result.get("price", 0)
        error = result.get("error")
        shares = result.get("shares", 0)

        # trade # — look up the last registered trade for this asset
        trade_num = next(
            (t["num"] for t in reversed(self._session_trades) if t["asset"] == asset),
            len(self._session_trades),
        )
        side_label = self._side_label(side)

        if status in ("full", "matched"):
            icon = "⚡"
            shares_str = f"{shares:.3f} shares @ avg {price:.4f}" if shares else f"@ {price:.4f}"
            msg = (
                f"<b>{icon} #{trade_num} FILLED — {asset} {side_label}</b>\n"
                f"{shares_str}  |  ${filled_usd:.2f}"
            )
        elif status == "partial":
            icon = "⚠️"
            shares_str = f"{shares:.3f} shares @ avg {price:.4f}" if shares else f"@ {price:.4f}"
            msg = (
                f"<b>{icon} #{trade_num} PARTIAL — {asset} {side_label}</b>\n"
                f"{shares_str}  |  ${filled_usd:.2f} / ${requested:.2f}"
            )
        elif status == "rejected":
            msg = f"<b>❌ #{trade_num} REJECTED — {asset} {side_label}</b>\n{error or 'No liquidity'}"
        else:
            msg = f"<b>🚨 #{trade_num} ERROR — {asset} {side_label}</b>\n{error}"

        await self.send_message(msg)

    async def send_close_alert(self, alert_id: int, won: bool, pnl_usd: float, exit_price: float, redeemed: bool = False):
        """Send detailed close notification matching the open trade."""
        trade = next((t for t in self._session_trades if t["alert_id"] == alert_id), None)

        if not trade:
            # Trade not in session memory (e.g. after bot restart) — use DB data
            from storage.database import get_session as get_db_session
            from storage.five_min_models import Alert
            db = get_db_session(settings.DB_PATH)
            try:
                a = db.query(Alert).filter_by(id=alert_id).first()
            finally:
                db.close()
            icon = "✅" if won else "🔴"
            result_str = "WIN" if won else "LOSS"
            if a:
                side = self._side_label(a.direction or "")
                pnl_pct = (pnl_usd / a.position_usd * 100) if a.position_usd else 0
                resolved = [t for t in self._session_trades if t.get("result") in ("WIN", "LOSS")]
                wins = sum(1 for t in resolved if t["result"] == "WIN")
                total = len(resolved)
                wr = (wins / total * 100) if total else 0
                await self.send_message(
                    f"<b>{icon} #{alert_id} {result_str} — {a.asset} {side}</b>\n"
                    f"━━━━━━━━━━━━━━\n"
                    f"P&L:   {'+' if won else ''}{pnl_usd:.2f}  ({'+' if won else ''}{pnl_pct:.1f}%)\n"
                    f"Entry: {a.buy_price:.4f}  |  Exit: ${exit_price:,.2f}\n"
                    f"━━━━━━━━━━━━━━\n"
                    f"Session:  {wins}W / {total - wins}L  ({wr:.0f}% WR)\n"
                    f"💼 ${self._deposit:,.2f}"
                )
            else:
                await self.send_message(f"{icon} #{alert_id} {result_str} | P&L: {'+' if won else ''}{pnl_usd:.2f}")
            return

        trade["closed_at"] = datetime.now(timezone.utc)

        # PENDING: redeem deferred to monitor — send short notice and return
        if not redeemed and won is True and pnl_usd > 0:
            # won=True but redeemed=False means we kept status='open' for monitor retry
            pass  # fall through to normal win display with ⏳ redeem line

        if not redeemed and not won:
            # Trade deferred — oracle not settled yet
            trade["result"] = "PENDING"
            side = self._side_label(trade["direction"])
            await self.send_message(
                f"<b>⏳ #{trade['num']} PENDING — {trade['asset']} {side}</b>\n"
                f"Oracle settling on Polygon...\n"
                f"Monitor retrying every 30s."
            )
            return

        trade["result"] = "WIN" if won else "LOSS"
        trade["pnl_usd"] = pnl_usd

        num = trade["num"]
        asset = trade["asset"]
        direction = trade["direction"]
        market_direction = trade.get("market_direction", "above")
        buy_price = trade["buy_price"]
        threshold = trade["threshold"]
        pos_usd = trade["position_usd"]

        # Duration
        opened_at = trade["opened_at"]
        closed_at = trade["closed_at"]
        duration_sec = int((closed_at - opened_at).total_seconds())
        dur_str = f"{duration_sec // 60}m {duration_sec % 60}s" if duration_sec >= 60 else f"{duration_sec}s"

        # Direction context
        side = self._side_label(direction)
        bet_dir = self._bet_direction_text(market_direction, direction)
        # What actually happened: if bet was LOWER and exit < threshold → confirmed ✅
        actual_outcome = "✅" if won else "❌"

        # Session stats
        resolved = [t for t in self._session_trades if t.get("result") in ("WIN", "LOSS")]
        wins = sum(1 for t in resolved if t["result"] == "WIN")
        total = len(resolved)
        wr = (wins / total * 100) if total else 0

        # Wallet balance
        wallet_str = ""
        if settings.FIVE_MIN_REAL_TRADING and self._executor:
            try:
                if redeemed:
                    await asyncio.sleep(2)
                b = await self._executor.get_balance()
                if b is not None:
                    wallet_str = f"  |  💎 ${b:,.2f}"
            except Exception:
                pass

        pnl_pct = (pnl_usd / pos_usd * 100) if pos_usd > 0 else 0

        if won:
            icon = "✅"
            pnl_str = f"+${pnl_usd:.2f}  (+{pnl_pct:.1f}%)"
            redeem_line = "\n💰 <i>Redeemed on-chain</i>" if redeemed else "\n⏳ <i>Redeem pending</i>"
        else:
            icon = "🔴"
            pnl_str = f"-${abs(pnl_usd):.2f}  (-{abs(pnl_pct):.1f}%)"
            redeem_line = ""

        tg = (
            f"<b>{icon} #{num} {'WIN' if won else 'LOSS'} — {asset} {side}</b>\n"
            f"━━━━━━━━━━━━━━\n"
            f"<b>P&L:</b>      {pnl_str}\n"
            f"<b>Entry:</b>    {buy_price:.4f}  |  Duration: {dur_str}\n"
            f"<b>{asset} was:</b>  ${exit_price:,.2f} {bet_dir} ${threshold:,.2f} {actual_outcome}\n"
            f"━━━━━━━━━━━━━━\n"
            f"<b>Session:</b>  {wins}W / {total - wins}L  ({wr:.0f}% WR)\n"
            f"💼 ${self._deposit:,.2f}{wallet_str}"
            f"{redeem_line}"
        )
        await self.send_message(tg)

    async def send_redeem_success(self, asset: str, pnl_usd: float, alert_id: int | None = None):
        """Notification for a successful background redemption by the monitor loop."""
        # Find trade record for #N and direction
        trade = None
        if alert_id is not None:
            trade = next((t for t in self._session_trades if t["alert_id"] == alert_id), None)
        if trade is None:
            # Fallback: last unresolved trade for this asset
            trade = next(
                (t for t in reversed(self._session_trades)
                 if t["asset"] == asset and t.get("result") in (None, "PENDING")),
                None,
            )

        if trade:
            trade["result"] = "WIN"
            trade["pnl_usd"] = pnl_usd
            trade["closed_at"] = datetime.now(timezone.utc)
            num = trade["num"]
            side = self._side_label(trade["direction"])
            opened_at = trade["opened_at"]
            delay_sec = int((trade["closed_at"] - opened_at).total_seconds())
            delay_str = f"{delay_sec // 60}m {delay_sec % 60}s" if delay_sec >= 60 else f"{delay_sec}s"
        else:
            num = "?"
            side = ""
            delay_str = "?"

        resolved = [t for t in self._session_trades if t.get("result") in ("WIN", "LOSS")]
        wins = sum(1 for t in resolved if t["result"] == "WIN")
        total = len(resolved)
        wr = (wins / total * 100) if total else 0

        wallet_str = ""
        if self._executor:
            try:
                b = await self._executor.get_balance()
                if b is not None:
                    wallet_str = f"  |  💎 ${b:,.2f}"
            except Exception:
                pass

        msg = (
            f"<b>💰 #{num} DELAYED WIN — {asset} {side}</b>\n"
            f"━━━━━━━━━━━━━━\n"
            f"<b>P&L:</b>    +${pnl_usd:.2f}\n"
            f"<b>Delay:</b>  {delay_str} after expiry\n"
            f"━━━━━━━━━━━━━━\n"
            f"<b>Session:</b>  {wins}W / {total - wins}L  ({wr:.0f}% WR)\n"
            f"💼 ${self._deposit:,.2f}{wallet_str}"
        )
        await self.send_message(msg)

    # ── Notification helpers ──

    @staticmethod
    def _side_label(direction: str) -> str:
        """Returns display label: UP (yes) or DOWN (no)."""
        return "UP" if "yes" in direction else "DOWN"

    @staticmethod
    def _bet_direction_text(market_direction: str, buy_side: str) -> str:
        """Returns human-readable bet direction, e.g. 'LOWER than' or 'HIGHER than'."""
        going_up = (market_direction == "above") == ("yes" in buy_side)
        return "HIGHER than" if going_up else "LOWER than"

    def update_deposit(self, pnl_usd: float):
        """Called by FiveMinBot when a shadow alert is resolved."""
        self._deposit += pnl_usd

    def _save_config(self):
        """Persist _config to disk so it survives Docker restarts."""
        try:
            with open(_CONFIG_FILE, "w") as f:
                json.dump(self._config, f)
        except Exception as e:
            logger.warning(f"[CONFIG] Failed to save {_CONFIG_FILE}: {e}")

    # ── Setup wizard ──

    async def _config_text(self) -> str:
        c = self._config
        assets_str = " ".join(c["assets"])
        mode_icon = "🔴 REAL" if c["mode"] == "real" else "👁 SHADOW"
        pos_usd = c["deposit"] * c["position_pct"] / 100

        balance_info = ""
        if c["mode"] == "real":
            try:
                if not self._executor:
                    from strategy.trade_executor import TradeExecutor
                    self._executor = TradeExecutor(notifier=self)

                balance = await self._executor.get_balance()
                if balance is not None:
                    balance_info = f"💎 Balance: <b>${balance:,.2f} USDC</b>"
                    if balance < pos_usd:
                        balance_info += "  ⚠️ <i>Insufficient funds!</i>"
                    balance_info += "\n"
                else:
                    balance_info = "💎 Balance: <b>⚠️ Error</b>\n"
            except Exception as e:
                balance_info = f"💎 Balance: <b>⚠️ {e}</b>\n"

        return (
            f"<b>⚙️ Penny Sniper Setup</b>\n"
            f"━━━━━━━━━━━━━━\n"
            f"MODE:       <b>{mode_icon}</b>\n"
            f"{balance_info}"
            f"Deposit:    <b>${c['deposit']:,.0f}</b>  |  Stake: <b>{c['position_pct']}% = ${pos_usd:,.0f}</b>\n"
            f"Assets:     <b>{assets_str}</b>\n"
            f"━━━━━━━━━━━━━━\n"
            f"Min Buy:    <b>{c['min_buy_price']}</b>  |  Max Buy: <b>{c['max_buy_price']}</b>\n"
            f"Min Profit: <b>{c['min_profit']}%</b>  |  Entry: <b>{c['seconds_before']}s</b> before\n"
            f"Min Body:   <b>${c['min_candle_body']:.0f}</b> (candle body in USD)\n"
            f"Momentum:   <b>{c.get('momentum_pct', 25)}%</b> threshold  |  Stability: <b>{c.get('stability_sec', 1.0)}s</b>\n"
            f"Safe-Stop:  <b>{c['max_losses']} loss</b>"
        )

    def _config_keyboard(self) -> InlineKeyboardMarkup:
        c = self._config
        mode = c["mode"]
        mode_label = "🔴 REAL MODE" if mode == "real" else "👁 SHADOW MODE"
        buttons = [
            [
                InlineKeyboardButton(mode_label, callback_data="toggle:mode"),
            ],
            [
                InlineKeyboardButton(f"💰 Deposit: ${c['deposit']:,.0f}", callback_data="edit:deposit"),
                InlineKeyboardButton(f"📊 Stake: {c['position_pct']}%", callback_data="edit:position_pct"),
            ],
            [
                InlineKeyboardButton(f"⬇️ Min Buy: {c['min_buy_price']}", callback_data="edit:min_buy_price"),
                InlineKeyboardButton(f"⬆️ Max Buy: {c['max_buy_price']}", callback_data="edit:max_buy_price"),
            ],
            [
                InlineKeyboardButton(f"💵 Min Profit: {c['min_profit']}%", callback_data="edit:min_profit"),
                InlineKeyboardButton(f"⏱ Entry: {c['seconds_before']}s", callback_data="edit:seconds_before"),
            ],
            [
                InlineKeyboardButton(f"📏 Min Body: ${c['min_candle_body']:.0f}", callback_data="edit:min_candle_body"),
                InlineKeyboardButton(f"🛑 Stop loss: {c['max_losses']}", callback_data="edit:max_losses"),
            ],
            [
                InlineKeyboardButton(f"📈 Momentum: {c.get('momentum_pct', 25)}%", callback_data="edit:momentum_pct"),
                InlineKeyboardButton(f"⏳ Stability: {c.get('stability_sec', 1.0)}s", callback_data="edit:stability_sec"),
            ],
            [
                InlineKeyboardButton(f"🪙 Assets: {' '.join(c['assets'])}", callback_data="edit:assets"),
            ],
            [
                InlineKeyboardButton("▶️ START BOT", callback_data="start_bot"),
            ],
        ]
        return InlineKeyboardMarkup(buttons)

    # ── Command handlers ──

    async def _cmd_start(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        if not self._is_authorized(update):
            return

        if self._is_running():
            await update.message.reply_text(
                "Bot is already running. Use /stop to stop first.",
                parse_mode="HTML",
            )
            return

        self._editing_param = None
        await update.message.reply_text(
            await self._config_text(),
            parse_mode="HTML",
            reply_markup=self._config_keyboard(),
        )

    async def _cmd_stop(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        if not self._is_authorized(update):
            return
        await self._stop_bot_and_report()

    async def _cmd_status(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        if not self._is_authorized(update):
            return

        if not self._is_running():
            await update.message.reply_text("Bot is not running. Send /start")
            return

        bot = self._bot
        elapsed = (datetime.now(timezone.utc) - self._session_start).total_seconds() if self._session_start else 0
        hours = int(elapsed // 3600)
        mins = int((elapsed % 3600) // 60)
        runtime_str = f"{hours}h {mins}m" if hours > 0 else f"{mins}m"
        candles = int(elapsed // 300)

        trades_str = "—"
        resolved = [t for t in self._session_trades if t.get("result") in ("WIN", "LOSS")]
        if resolved:
            wins = sum(1 for t in resolved if t["result"] == "WIN")
            losses = len(resolved) - wins
            wr = wins / len(resolved) * 100
            trades_str = f"{wins}W / {losses}L  ({wr:.0f}% WR)"

        pnl = self._deposit - self._initial_deposit
        pnl_str = f"+${pnl:,.2f}" if pnl >= 0 else f"-${abs(pnl):,.2f}"

        price_line = ""
        if bot and bot._last_asset_price:
            asset = next(iter(bot._last_asset_price))
            price = bot._last_asset_price[asset]
            price_line = f"\n━━━━━━━━━━━━━━\n{asset} ${price:,.2f}"

        text = (
            f"⚡ {bot._last_state_msg if bot else 'Scanning...'}\n"
            f"━━━━━━━━━━━━━━\n"
            f"Runtime:  {runtime_str}  |  {candles} candles\n"
            f"Trades:   {trades_str}\n"
            f"P&L:      {pnl_str}\n"
            f"💼 ${self._deposit:,.2f}"
            f"{price_line}"
        )
        await update.message.reply_text(text, parse_mode="HTML")

    async def _cmd_deposit(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        if not self._is_authorized(update):
            return
        pnl = self._deposit - self._initial_deposit
        pnl_str = f"+${pnl:,.2f}" if pnl >= 0 else f"-${abs(pnl):,.2f}"
        await update.message.reply_text(
            f"💼 ${self._deposit:,.2f}  ({pnl_str})",
            parse_mode="HTML",
        )

    async def _cmd_min_buy(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        if not self._is_authorized(update):
            return
        
        args = context.args
        if not args:
            await update.message.reply_text("Usage: /min_buy [value], e.g., /min_buy 0.90")
            return
            
        try:
            val = float(args[0])
            if val > 1:
                val = val / 100.0
            if not (0 < val < 1):
                await update.message.reply_text(f"Price must be between 0 and 1. Got: {args[0]}")
                return
            self._config["min_buy_price"] = val
            settings.MIN_BUY_PRICE = val
            output = f"✅ MIN_BUY_PRICE set to <b>{val}</b>"
            if self._is_running():
                output += "\n<i>(Effect applied immediately)</i>"
            await update.message.reply_text(output, parse_mode="HTML")
        except ValueError:
            await update.message.reply_text("Invalid value. Must be a number.")

    # ── Callback handlers ──

    async def _handle_callback(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        query = update.callback_query
        if not self._is_authorized(update):
            await query.answer()
            return

        data = query.data
        await query.answer()

        # Toggle mode
        if data == "toggle:mode":
            new_mode = "real" if self._config["mode"] == "shadow" else "shadow"
            self._config["mode"] = new_mode
            
            # If switching to real, let's fetch balance immediately for feeedback
            if new_mode == "real":
                if not self._executor:
                    from strategy.trade_executor import TradeExecutor
                    self._executor = TradeExecutor(notifier=self)
                
                balance = await self._executor.get_balance()
                if balance is not None:
                    # Inject balance into the text temporarily or just update config
                    logger.info(f"REAL mode toggled. Balance: {balance}")

            await query.edit_message_text(
                await self._config_text(), parse_mode="HTML",
                reply_markup=self._config_keyboard(),
            )
            return

        # Edit parameter
        if data.startswith("edit:"):
            param = data.split(":")[1]
            self._editing_param = param
            labels = {
                "max_buy_price": f"MAX_BUY_PRICE (current: {self._config['max_buy_price']})",
                "seconds_before": "SECONDS_BEFORE_EXPIRY (e.g. 5)",
                "min_profit": "MIN_NET_PROFIT % (e.g. 1.0)",
                "position_pct": "POSITION SIZE as % of deposit (e.g. 10)",
                "deposit": "Initial DEPOSIT in USD (e.g. 1000)",
                "assets": "ASSETS space-separated (e.g. BTC ETH SOL)",
                "max_losses": "SAFE-STOP: Max consecutive losses (e.g. 1)",
                "min_candle_body": "MIN CANDLE BODY USD (e.g. 50)",
                "momentum_pct": "MOMENTUM reject threshold % (e.g. 25). Rejects if BTC distance to threshold shrinks by this %. 0 = OFF",
                "stability_sec": "CLOB STABILITY window in seconds (e.g. 1.0). 0 = OFF",
            }
            await query.edit_message_text(
                f"Enter new value for <b>{labels.get(param, param)}</b>:",
                parse_mode="HTML",
            )
            return

        # Start bot
        if data == "start_bot":
            await query.edit_message_text("⏳ Starting bot...")
            await self._start_bot()
            return

        # Stop bot
        if data == "stop_bot":
            try:
                await query.edit_message_text(
                    query.message.text + "\n\n⏹ Stopping...",
                    parse_mode="HTML",
                )
            except Exception:
                pass
            await self._stop_bot_and_report()
            return

        # Live stats
        if data == "show_stats":
            await self._show_live_stats(query)
            return

        # Withdraw start (owner only)
        if data == "withdraw_start":
            OWNER_ID = settings.TELEGRAM_OWNER_ID
            if not OWNER_ID or str(query.from_user.id) != OWNER_ID:
                return
            self._editing_param = "withdraw_amount"
            await query.edit_message_text(
                "💸 <b>WITHDRAW</b>\n\n"
                "Enter the amount of USDC.e to withdraw to your wallet "
                "(or 0 to withdraw the entire balance):",
                parse_mode="HTML",
            )
            return

        # Redeem All (owner only)
        if data == "redeem_all":
            OWNER_ID = settings.TELEGRAM_OWNER_ID
            if not OWNER_ID or str(query.from_user.id) != OWNER_ID:
                await query.answer("Not authorized", show_alert=True)
                return
            await query.answer("Redeeming...")
            await self._do_redeem_all(query)
            return

        # New session (shown after stop report)
        if data == "new_session":
            self._editing_param = None
            await query.edit_message_text(
                await self._config_text(),
                parse_mode="HTML",
                reply_markup=self._config_keyboard(),
            )
            return

    async def _handle_text(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        """Handle parameter value input."""
        if not self._is_authorized(update):
            return

        if self._editing_param is None:
            return  # not editing anything

        param = self._editing_param
        value = update.message.text.strip()
        self._editing_param = None

        try:
            # Handle withdraw amount input (owner only)
            if param == "withdraw_amount":
                OWNER_ID = settings.TELEGRAM_OWNER_ID
                if not OWNER_ID or str(update.effective_user.id) != OWNER_ID:
                    return

                try:
                    amount = float(value.replace(",", "."))
                except ValueError:
                    await update.message.reply_text("❌ Invalid amount. Please enter a number.")
                    return

                address = settings.POLYMARKET_WITHDRAW_ADDRESS
                if not address:
                    await update.message.reply_text(
                        "❌ POLYMARKET_WITHDRAW_ADDRESS is not configured in .env"
                    )
                    return
                amount_str = f"${amount:.2f}" if amount > 0 else "ENTIRE BALANCE"
                await update.message.reply_text(f"⏳ Withdrawing {amount_str} to your wallet...")

                if not self._executor:
                    from strategy.trade_executor import TradeExecutor
                    self._executor = TradeExecutor(notifier=self)

                result = await self._executor.withdraw_funds(address, amount_usd=amount)
                if result.get("success"):
                    await self.send_message(
                        f"✅ <b>WITHDRAW SUCCESS</b>\n"
                        f"Amount: <b>${result['amount']:.2f}</b> USDC.e\n"
                        f"Address: <code>{address}</code>\n"
                        f"Tx: <code>{result['tx_hash'][:16]}...</code>"
                    )
                else:
                    await update.message.reply_text(
                        f"❌ Withdraw error: {result.get('error', 'unknown')}"
                    )
                return
            if param == "assets":
                assets = [a.upper() for a in value.split()]
                valid = {"BTC", "ETH", "SOL", "XRP"}
                assets = [a for a in assets if a in valid]
                if not assets:
                    await update.message.reply_text("No valid assets. Use: BTC ETH SOL XRP")
                    return
                self._config["assets"] = assets
            elif param in ():
                self._config[param] = value.lower() in ("true", "1", "on", "yes")
            elif param in ("seconds_before",):
                self._config[param] = int(value)
            elif param in ("min_buy_price", "max_buy_price"):
                v = float(value)
                # Auto-convert: if user enters 88 or 95, treat as 0.88 or 0.95
                if v > 1:
                    v = v / 100.0
                if not (0 < v < 1):
                    await update.message.reply_text(
                        f"Price must be between 0 and 1 (e.g. 0.85 or 85). Got: {value}"
                    )
                    return
                self._config[param] = v
            elif param in ("max_losses",):
                self._config[param] = int(value)
                settings.MAX_CONSECUTIVE_LOSSES = int(value)
            elif param == "min_candle_body":
                self._config[param] = float(value)
                settings.MIN_CANDLE_BODY_USD = float(value)
            elif param == "momentum_pct":
                self._config[param] = float(value)
                settings.MOMENTUM_LOOKBACK_TICKS = 0 if float(value) == 0 else 10
            elif param == "stability_sec":
                self._config[param] = float(value)
                settings.PRICE_STABILITY_SEC = float(value)
            else:
                self._config[param] = float(value)
        except (ValueError, TypeError):
            await update.message.reply_text(f"Invalid value: {value}")
            return

        self._save_config()
        await update.message.reply_text(
            await self._config_text(),
            parse_mode="HTML",
            reply_markup=self._config_keyboard(),
        )

    # ── Live stats ──

    async def _show_live_stats(self, query):
        """Show full session report (same as stop report, but without stopping)."""
        if not self._is_running():
            await query.answer("Bot is not running", show_alert=True)
            return

        await query.answer()

        report, tx_log = self._build_session_report(title="📊 LIVE STATS")
        await self._send_report(report, tx_log)

    # ── Redeem All ──

    async def _do_redeem_all(self, query=None):
        """Force-redeem all open trades in DB. Works even when bot is stopped."""
        from storage.database import get_session as _get_session
        from storage.five_min_models import FiveMinTrade as _FiveMinTrade
        from strategy.trade_executor import TradeExecutor as _TradeExecutor

        db = _get_session(settings.DB_PATH)
        open_trades = db.query(_FiveMinTrade).filter(_FiveMinTrade.status == 'open').all()
        # Detach before closing session
        trade_snapshots = [
            {"id": t.id, "alert_id": t.alert_id, "asset": t.asset,
             "poly_side": t.poly_side, "market_id": t.market_id or "",
             "poly_avg_price": t.poly_avg_price or 0,
             "poly_quantity": t.poly_quantity or 0}
            for t in open_trades
        ]
        db.close()

        if not trade_snapshots:
            msg = "✅ Нет открытых сделок для редима."
            if query:
                await query.edit_message_text(msg)
            else:
                await self.send_message(msg)
            return

        # Notify start
        start_msg = f"⏳ Redeeming {len(trade_snapshots)} open trade(s)..."
        if query:
            try:
                await query.edit_message_text(start_msg)
            except Exception:
                pass
        else:
            await self.send_message(start_msg)

        executor = _TradeExecutor()
        results = []
        for snap in trade_snapshots:
            market_id = snap["market_id"]
            if not market_id:
                results.append(f"⚠️ #{snap['alert_id']} {snap['asset']} — нет market_id")
                continue
            try:
                success = await executor.redeem_winning_position(market_id)
                db2 = _get_session(settings.DB_PATH)
                tr = db2.query(_FiveMinTrade).filter_by(id=snap["id"]).first()
                if tr:
                    if success:
                        pnl = (1.0 - snap["poly_avg_price"]) * snap["poly_quantity"]
                        tr.status = 'closed'
                        tr.total_pnl = pnl
                        db2.commit()
                        self.update_deposit(pnl)
                        results.append(f"✅ #{snap['alert_id']} {snap['asset']} {snap['poly_side']} +${pnl:.2f}")
                    else:
                        pos_usd = snap["poly_avg_price"] * snap["poly_quantity"]
                        tr.status = 'closed'
                        tr.total_pnl = -pos_usd
                        db2.commit()
                        self.update_deposit(-pos_usd)
                        results.append(f"❌ #{snap['alert_id']} {snap['asset']} {snap['poly_side']} -${pos_usd:.2f}")
                db2.close()
            except Exception as e:
                results.append(f"⚠️ #{snap['alert_id']} {snap['asset']} ошибка: {str(e)[:60]}")

        report = "\n".join(results)
        msg = (
            f"<b>🔄 REDEEM ALL завершён</b>\n"
            f"━━━━━━━━━━━━━━\n"
            f"{report}\n"
            f"━━━━━━━━━━━━━━\n"
            f"💼 ${self._deposit:,.2f}"
        )
        if query:
            try:
                await query.edit_message_text(msg, parse_mode="HTML")
            except Exception:
                await self.send_message(msg)
        else:
            await self.send_message(msg)

    # ── Bot lifecycle ──

    async def _start_bot(self):
        """Apply config, create FiveMinBot, start in background."""
        c = self._config

        # Apply config to settings
        settings.MAX_BUY_PRICE = c["max_buy_price"]
        settings.SECONDS_BEFORE_EXPIRY = c["seconds_before"]
        settings.MIN_NET_PROFIT_PERCENT = c["min_profit"]
        settings.MIN_BUY_PRICE = c["min_buy_price"]
        settings.MAX_BUY_PRICE = c["max_buy_price"]
        settings.POSITION_SIZE_PCT = c["position_pct"]
        settings.MAX_CONSECUTIVE_LOSSES = c.get("max_losses", 1)
        settings.MIN_CANDLE_BODY_USD = c.get("min_candle_body", 50.0)
        settings.PRICE_STABILITY_SEC = c.get("stability_sec", 1.0)
        # momentum_pct=0 means OFF (set lookback ticks to 0 to skip filter)
        _mom_pct = c.get("momentum_pct", 25)
        settings.MOMENTUM_LOOKBACK_TICKS = 0 if _mom_pct == 0 else 10

        # Mode
        is_real = c["mode"] == "real"
        settings.FIVE_MIN_REAL_TRADING = is_real

        # Deposit & position
        self._deposit = c["deposit"]
        self._initial_deposit = c["deposit"]
        pos_usd = c["deposit"] * c["position_pct"] / 100
        settings.FIXED_POSITION_SIZE_USD = pos_usd

        # Build pairs config
        from strategy.five_min_bot import FiveMinBot
        pairs = {}
        for asset in ["BTC", "ETH", "SOL", "XRP"]:
            pairs[asset] = {"enabled": asset in c["assets"]}

        # Create bot
        self._bot = FiveMinBot(
            binance=self.binance,
            notifier=self,
            pairs_config=pairs,
        )
        self._bot._controller = self

        self._session_start = datetime.now(timezone.utc)
        self._session_trades = []  # reset trade log for new session

        # Check Polymarket balance in REAL mode
        balance_str = ""
        if is_real:
            try:
                from strategy.trade_executor import TradeExecutor
                executor = TradeExecutor()
                balance = await executor.get_balance()
                if balance is not None:
                    balance_str = f"\n💰 Polymarket USDC: ${balance:,.2f}"
                    if balance < pos_usd:
                        balance_str += f"\n⚠️ Balance below position size (${pos_usd:,.0f})!"
                else:
                    balance_str = "\n⚠️ Could not check Polymarket balance"
            except Exception as e:
                logger.error(f"Balance check failed: {e}")
                balance_str = f"\n⚠️ Balance check error: {e}"

        # Start in background
        self._bot_task = asyncio.create_task(self._run_bot())

        assets_str = " ".join(c["assets"])
        mode_str = "🔴 REAL TRADING" if is_real else "👁 SHADOW MODE"
        keyboard = InlineKeyboardMarkup([
            [InlineKeyboardButton("⏹ STOP BOT", callback_data="stop_bot")]
        ])
        await self.send_message(
            f"▶️ STARTED — <b>{mode_str}</b>\n"
            f"━━━━━━━━━━━━━━\n"
            f"Deposit:    <b>${c['deposit']:,.0f}</b>  |  Stake: {c['position_pct']}% = ${pos_usd:,.0f}/trade\n"
            f"Assets:     <b>{assets_str}</b>\n"
            f"━━━━━━━━━━━━━━\n"
            f"MAX_BUY:    {c['max_buy_price']}\n"
            f"MIN_PROFIT: {c['min_profit']}%\n"
            f"MIN_BODY:   ${c['min_candle_body']:.0f}\n"
            f"ENTRY:      {c['seconds_before']}s before expiry\n"
            f"SAFE-STOP:  {c['max_losses']} loss"
            f"{balance_str}",
            reply_markup=keyboard
        )

    async def _run_bot(self):
        try:
            await self._bot.start()
        except asyncio.CancelledError:
            pass
        except Exception as e:
            logger.error(f"Bot crashed: {e}")
            await self.send_message(f"❌ <b>BOT CRASHED</b>\n{e}")
        finally:
            if self._bot:
                self._bot.running = False

    def _build_session_report(self, title: str = "📊 SESSION REPORT") -> tuple[str, str]:
        """Build session report text + transaction log. Returns (report, tx_log)."""
        now = datetime.now(timezone.utc)
        duration = now - self._session_start if self._session_start else None

        hours = int(duration.total_seconds() // 3600) if duration else 0
        mins = int((duration.total_seconds() % 3600) // 60) if duration else 0

        stats = self._bot._stats if self._bot else {"scanned": 0, "signals": 0, "profitable": 0, "trades": 0}
        pnl = self._deposit - self._initial_deposit
        pnl_pct = (pnl / self._initial_deposit * 100) if self._initial_deposit > 0 else 0
        sign = "+" if pnl >= 0 else ""

        # Session-based win rate from trade log
        resolved = [t for t in self._session_trades if t.get("result") is not None]
        wins = sum(1 for t in resolved if t["result"] == "WIN")
        losses = len(resolved) - wins
        wr = (wins / len(resolved) * 100) if resolved else 0
        total_trades = len(self._session_trades)
        unresolved = total_trades - len(resolved)

        # Per-asset breakdown from session trades
        by_asset: dict[str, dict] = {}
        for t in resolved:
            a = t["asset"]
            if a not in by_asset:
                by_asset[a] = {"count": 0, "wins": 0, "pnl": 0.0}
            by_asset[a]["count"] += 1
            if t["result"] == "WIN":
                by_asset[a]["wins"] += 1
            by_asset[a]["pnl"] += t.get("pnl_usd") or 0

        c = self._config
        mode_str = "🔴 REAL" if c["mode"] == "real" else "👁 SHADOW"
        start_str = self._session_start.strftime("%H:%M") if self._session_start else "?"
        now_str = now.strftime("%H:%M")
        pos_usd = c["deposit"] * c["position_pct"] / 100

        candles = int(duration.total_seconds() // 300) if duration else 0
        assets_str = " ".join(c["assets"])
        unresolved_str = f" ({unresolved} open)" if unresolved else ""

        report = (
            f"<b>{title}</b>\n"
            f"━━━━━━━━━━━━━━\n"
            f"{start_str} — {now_str} UTC  |  {hours}h {mins}m  |  {candles} candles\n"
            f"━━━━━━━━━━━━━━\n"
            f"Trades:   <b>{wins}W / {losses}L  ({wr:.0f}% WR)</b>{unresolved_str}\n"
            f"P&L:      <b>{sign}${pnl:,.2f}</b>  ({sign}{pnl_pct:.2f}%)\n"
            f"💼 ${self._deposit:,.2f}  (started: ${self._initial_deposit:,.2f})\n"
        )

        # Per-asset breakdown
        if by_asset:
            report += f"━━━━━━━━━━━━━━\n"
            for asset, data in by_asset.items():
                a_wr = data["wins"] / data["count"] * 100 if data["count"] else 0
                a_pnl = data["pnl"]
                a_sign = "+" if a_pnl >= 0 else ""
                report += (
                    f"{asset}  {data['count']} trades  "
                    f"{a_wr:.0f}% WR  {a_sign}${a_pnl:,.2f}\n"
                )

        report += (
            f"━━━━━━━━━━━━━━\n"
            f"⚙️ {mode_str}  |  Assets: {assets_str}\n"
            f"Stake: {c['position_pct']}% = ${pos_usd:,.0f}  |  Entry: {c['seconds_before']}s before\n"
            f"MAX_BUY: {c['max_buy_price']}  |  MIN_PROFIT: {c['min_profit']}%  |  MIN_BODY: ${c['min_candle_body']:.0f}\n"
            f"SAFE-STOP: {c['max_losses']} loss\n"
        )

        # Transaction log
        tx_log = ""
        if self._session_trades:
            tx_log = f"<b>📋 Trades ({total_trades})</b>\n"
            for t in self._session_trades:
                num = t["num"]
                asset = t["asset"]
                side = TelegramController._side_label(t["direction"])
                buy_price = t["buy_price"]
                open_time = t["opened_at"].strftime("%H:%M")
                result = t.get("result") or "OPEN"
                pnl_t = t.get("pnl_usd")

                if result == "WIN":
                    icon = "✅"
                    pnl_str = f"  +${pnl_t:.2f}" if pnl_t else ""
                elif result == "LOSS":
                    icon = "❌"
                    pnl_str = f"  -${abs(pnl_t):.2f}" if pnl_t else ""
                else:
                    icon = "⏳"
                    pnl_str = ""

                tx_log += (
                    f"{icon} #{num} {asset} {side} "
                    f"@{buy_price:.4f}  {open_time}"
                    f"{pnl_str}\n"
                )

        return report, tx_log

    async def _send_report(self, report: str, tx_log: str, footer_keyboard=None):
        """Send report + transaction log as separate messages."""
        if not self.app or not settings.TELEGRAM_CHAT_ID:
            return

        try:
            await self.app.bot.send_message(
                chat_id=settings.TELEGRAM_CHAT_ID,
                text=report, parse_mode="HTML",
            )
        except Exception as e:
            logger.error(f"TG report error: {e}")

        if tx_log:
            try:
                await self.app.bot.send_message(
                    chat_id=settings.TELEGRAM_CHAT_ID,
                    text=tx_log, parse_mode="HTML",
                    reply_markup=footer_keyboard,
                )
            except Exception as e:
                logger.error(f"TG tx log error: {e}")
        elif footer_keyboard:
            try:
                await self.app.bot.send_message(
                    chat_id=settings.TELEGRAM_CHAT_ID,
                    text="—",
                    reply_markup=footer_keyboard,
                )
            except Exception as e:
                logger.error(f"TG footer error: {e}")

    async def _stop_bot_and_report(self):
        """Stop the bot and send session statement with full transaction log."""
        if not self._is_running():
            await self.send_message("Bot is not running.")
            return

        # Stop
        self._bot.stop()
        if self._bot_task:
            self._bot_task.cancel()
            try:
                await self._bot_task
            except asyncio.CancelledError:
                pass

        report, tx_log = self._build_session_report(title="⏹ SESSION ENDED")

        restart_kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("🚀 START NEW SESSION", callback_data="new_session")]
        ])
        await self._send_report(report, tx_log, footer_keyboard=restart_kb)

        self._bot = None
        self._bot_task = None

    # ── Lifecycle ──

    async def start(self):
        if not self.app:
            return
        await self.app.initialize()
        await self.app.start()
        await self.app.updater.start_polling()
        logger.info("Telegram controller polling started")

    async def stop(self):
        if self._is_running():
            self._bot.stop()
            if self._bot_task:
                self._bot_task.cancel()
        if self.app and self.app.running:
            await self.app.updater.stop()
            await self.app.stop()
            await self.app.shutdown()


# Backward compat alias
TelegramNotifier = TelegramController

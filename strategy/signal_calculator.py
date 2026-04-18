"""
Signal calculator for End-Cycle Penny Sniping strategy.

Seconds before a 5-min binary market expires, determines the likely
winner from Binance spot price, checks if the winning token is cheap
enough on Polymarket, and calculates net profit after fees.

No hedge — just buy the winning token and collect $1.00 at expiry.

Polymarket fee formula:
  fee_percent = 0.25 * price * (1 - price) * 100
  Max fee = 1.56% at price = 0.50
"""

from datetime import datetime, timezone
from loguru import logger
from config import settings


def poly_fee_percent(price: float) -> float:
    """Polymarket taker fee as a percentage of the trade amount.

    fee_percent = 0.25 * price * (1 - price) * 100
    """
    return 0.25 * price * (1.0 - price) * 100


def calculate_snipe_signal(
    market: dict,
    binance_price: float,
    position_usd: float = None,
    candle_open: float | None = None,
    depth_info: dict | None = None,
    oracle_price: float | None = None,
) -> dict | None:
    """Calculate penny sniping signal for a market near expiry.

    Args:
        market: parsed market dict from MarketScanner
        binance_price: current Binance spot/futures price
        position_usd: override position size (default: from settings)
        candle_open: BTC price at the start of the current 5-min interval
        oracle_price: official Chainlink oracle price for consensus
    """
    direction = market.get("direction")  # "above" or "below"
    threshold = market.get("threshold")
    
    # --- ORACLE CONSENSUS LAYER ---
    if settings.USE_CHAINLINK_VALIDATION and oracle_price is not None:
        # Check for extreme divergence (Safety break)
        divergence = abs(binance_price - oracle_price)
        if divergence > settings.ORACLE_MAX_DISCREPANCY_USD:
            msg = f"ORACLE_DIVERGENCE: ${divergence:.2f} > Max ${settings.ORACLE_MAX_DISCREPANCY_USD}"
            logger.warning(f"[REJECT] {market.get('asset')} {msg}")
            return {"error": msg, "asset": market.get("asset")}

        # Check for Consensus
        if direction == "above":
            binance_wins = binance_price > threshold
            oracle_wins = oracle_price > threshold
        else: # below
            binance_wins = binance_price < threshold
            oracle_wins = oracle_price < threshold
            
        if binance_wins != oracle_wins:
            msg = f"ORACLE_DISCREPANCY: Binance wins={'YES' if binance_wins else 'NO'}, Oracle wins={'YES' if oracle_wins else 'NO'}"
            logger.info(f"[REJECT] {market.get('asset')} {msg} | B:${binance_price:,.2f} O:${oracle_price:,.2f} T:${threshold:,.2f}")
            return {"error": "Oracle Consensus Failed", "asset": market.get("asset")}
    # ------------------------------

    yes_price = market.get("yes_price")
    no_price = market.get("no_price")

    if threshold is None:
        return {"error": "Strike threshold not found in market data", "asset": market.get("asset")}
    if yes_price is None:
        return {"error": "Polymarket orderbook is empty/closed (no yes_price)", "asset": market.get("asset")}

    if no_price is None:
        no_price = round(1.0 - yes_price, 4)

    # 1. Time to expiry check
    end_time = market.get("end_time")
    if not end_time:
        return None

    now = datetime.now(timezone.utc)
    time_to_expiry = (end_time - now).total_seconds()
    if time_to_expiry <= 0:
        return None
    if time_to_expiry > settings.SECONDS_BEFORE_EXPIRY:
        logger.info(f"[REJECT] {market.get('asset')} time_to_expiry {time_to_expiry:.1f}s > {settings.SECONDS_BEFORE_EXPIRY}s")
        # Time to expiry error usually happens exactly at boundary, no need to spam Telegram for this unless requested.
        return None

    # 2. Candle body protection — price must have moved at least MIN_CANDLE_BODY_USD from interval open
    if threshold <= 0:
        return None
    if candle_open is not None and candle_open > 0:
        body_signed = binance_price - candle_open  # + = цена выросла (YES), - = упала (NO)
        min_body = settings.MIN_CANDLE_BODY_USD
        if not (body_signed > min_body or body_signed < -min_body):
            msg = f"Candle body {body_signed:+.1f}$ не достигает ±{min_body:.0f}$"
            logger.info(f"[REJECT] {market.get('asset')} {msg}")
            return {"error": msg, "asset": market.get("asset")}

    # 3. Determine winner
    if direction == "above":
        yes_wins = binance_price > threshold
    else:  # below
        yes_wins = binance_price < threshold

    # 4. Get winning token price
    if yes_wins:
        side = "buy_yes"
        buy_price = yes_price
        token_id = market.get("yes_token")
    else:
        side = "buy_no"
        buy_price = no_price
        token_id = market.get("no_token")

    # 5. Check MIN/MAX_BUY_PRICE (initial screen with WS/best price)
    direction_label = "YES(UP)" if yes_wins else "NO(DOWN)"
    if buy_price < settings.MIN_BUY_PRICE:
        msg = f"{direction_label} price {buy_price:.4f} below MIN {settings.MIN_BUY_PRICE}"
        logger.info(f"[REJECT] {market.get('asset')} {msg}")
        return {"error": msg, "asset": market.get('asset')}
    if buy_price > settings.MAX_BUY_PRICE:
        msg = f"{direction_label} price {buy_price:.4f} above MAX {settings.MAX_BUY_PRICE}"
        logger.info(f"[REJECT] {market.get('asset')} {msg}")
        return {"error": msg, "asset": market.get("asset")}

    # 5b. Depth check: use pre-fetched orderbook depth from warmup phase.
    # NOTE: depth_info prices (vwap/worst_price) are NOT used to override buy_price —
    # binary markets can reprice from 0.34 → 0.94 in seconds, making cached prices stale.
    # We only check depth_usd to detect a persistently empty book before sending an order.
    limit_price = buy_price  # always use current WS price as limit

    if isinstance(depth_info, dict) and depth_info.get("depth_usd", 0) == 0:
        msg = f"{side} orderbook empty (pre-fetch)"
        logger.info(f"[REJECT] {market.get('asset')} {msg}")
        return {"error": msg, "asset": market.get("asset")}

    if buy_price <= 0:
        return {"error": "Invalid buy price 0.0", "asset": market.get("asset")}

    # 6. Metrics & Profit
    distance_pct = abs(binance_price - threshold) / threshold * 100
    candle_body_usd = abs(binance_price - candle_open) if candle_open is not None and candle_open > 0 else None

    if position_usd is None:
        position_usd = settings.FIXED_POSITION_SIZE_USD
    shares = position_usd / buy_price
    gross_profit = (1.0 - buy_price) * position_usd
    fee_pct = poly_fee_percent(buy_price)
    fee_amount = gross_profit * (fee_pct / 100)
    net_profit = gross_profit - fee_amount
    net_profit_pct = (net_profit / position_usd) * 100

    # 7. Check MIN_NET_PROFIT_PERCENT
    is_profitable = net_profit_pct >= settings.MIN_NET_PROFIT_PERCENT
    
    if not is_profitable:
        msg = f"{side} net_profit {net_profit_pct:.2f}% below {settings.MIN_NET_PROFIT_PERCENT}%"
        logger.info(f"[REJECT] {market.get('asset')} {msg}")
        return {"error": msg, "asset": market.get("asset")}

    return {
        "market_id": market.get("market_id", ""),
        "asset": market.get("asset", ""),
        "question": market.get("question", ""),
        "direction": side,
        "market_direction": direction, # above | below
        "threshold": threshold,
        "binance_price": binance_price,
        "distance_pct": round(distance_pct, 4),
        "candle_body_usd": round(candle_body_usd, 2) if candle_body_usd is not None else None,
        "buy_price": round(buy_price, 4),
        "shares": round(shares, 2),
        "position_usd": position_usd,
        "gross_profit_usd": round(gross_profit, 4),
        "fee_pct": round(fee_pct, 4),
        "fee_amount_usd": round(fee_amount, 4),
        "net_profit_usd": round(net_profit, 4),
        "net_profit_pct": round(net_profit_pct, 4),
        "is_profitable": is_profitable,
        "time_to_expiry_sec": int(time_to_expiry),
        "end_time": end_time,
        "limit_price": round(limit_price, 4),
        "depth_info": depth_info if isinstance(depth_info, dict) else None,
    }

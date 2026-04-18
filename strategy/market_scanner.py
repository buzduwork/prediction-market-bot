"""
Scanner for 5-minute binary crypto price markets on Polymarket.

This uses dynamic slug prefixes to locate the current active 5-minute
intervals for BTC, ETH, SOL, and XRP.
"""

from datetime import datetime, timedelta, timezone
from loguru import logger
from config import settings
from connectors import polymarket as poly_api


# ──────────────────────────────────────────────────
# Polymarket Event Slug Prefixes
# ──────────────────────────────────────────────────
# 5-min intervals are dynamically generated with slugs like 'btc-updown-5m-<timestamp>'
SLUG_PREFIXES = {
    "BTC": "btc-updown-5m-",
    "ETH": "eth-updown-5m-",
    "SOL": "sol-updown-5m-",
    "XRP": "xrp-updown-5m-",
}


class MarketScanner:
    """Scans Polymarket for active crypto price binary markets using dynamic slugs."""

    def __init__(self):
        self.expiry_window = settings.FIVE_MIN_EXPIRY_WINDOW

    async def scan_active_markets(
        self, assets: list[str] = None
    ) -> list[dict]:
        """Fetch active 5-min intervals for the configured assets."""
        if assets is None:
            assets = list(SLUG_PREFIXES.keys())

        asset_set = {a.upper() for a in assets}
        now = datetime.now(timezone.utc)
        window_end = now + timedelta(seconds=self.expiry_window)

        results = []
        
        # Determine relevant prefixes to search for
        active_prefixes = {asset: SLUG_PREFIXES[asset] for asset in asset_set if asset in SLUG_PREFIXES}
        if not active_prefixes:
            return []

        # MAthematical deterministic slug discovery
        # 5-minute intervals end strictly at timestamps divisible by 300
        now_ts = int(now.timestamp())
        current_interval_ts = now_ts - now_ts % 300
        next_interval_ts = current_interval_ts + 300
        
        # Fetch the currently running interval and the next one
        target_timestamps = [current_interval_ts, next_interval_ts]

        for ts in target_timestamps:
            for asset, prefix in active_prefixes.items():
                slug = f"{prefix}{ts}"
                
                data = await poly_api._request(
                    None,
                    f"{poly_api.GAMMA_BASE}/events",
                    params={"slug": slug, "active": "true", "closed": "false"},
                )

                if not data:
                    continue

                events = data if isinstance(data, list) else data.get("data", [])
                if not events:
                    continue
                
                for ev in events:
                    ev_markets = ev.get("markets", [])
                    for m in ev_markets:
                        parsed = self.parse_market(m, asset)
                        if not parsed:
                            continue

                        end_time = parsed["end_time"]
                        if end_time is None:
                            continue
                        # If the market already ended, or ends too far in the future
                        if end_time <= now or end_time > window_end:
                            continue
                        if parsed["yes_price"] is None:
                            continue

                        results.append(parsed)

        logger.debug(f"5min scanner: {len(results)} active intervals found using exact mathematical slugs.")
        return results

    def parse_market(self, market: dict, asset: str) -> dict | None:
        """Parse the specific interval market from a dynamically found event."""
        poly_api._extract_prices(market)

        end_time = self._parse_end_time(market)
        threshold = self._extract_strike_price(market)

        yes_price = _safe_float(market.get("yes_price"))
        no_price = _safe_float(market.get("no_price"))
        volume = _safe_float(market.get("volume") or market.get("volumeNum") or 0)
        market_id = (market.get("id") or market.get("conditionId") or market.get("condition_id", ""))

        yes_token = None
        no_token = None

        # Strategy 1: tokens[] array (has outcome + clobTokenId per token)
        raw_tokens = market.get("tokens", [])
        for t in raw_tokens:
            outcome = str(t.get("outcome", "")).upper()
            tid = (
                t.get("id")
                or t.get("tokenId")
                or t.get("token_id")
                or t.get("clobTokenId")
            )
            if outcome in ("YES", "HIGHER", "ABOVE", "UP"):
                yes_token = tid
            elif outcome in ("NO", "LOWER", "BELOW", "DOWN"):
                no_token = tid

        # Strategy 2: clobTokenIds + outcomes arrays (Gamma API flat format)
        if not yes_token:
            clob_ids = market.get("clobTokenIds")
            outcomes = market.get("outcomes")

            # clobTokenIds can be a JSON string or a list
            if isinstance(clob_ids, str):
                import json
                try:
                    clob_ids = json.loads(clob_ids)
                except (json.JSONDecodeError, ValueError):
                    clob_ids = None

            if isinstance(outcomes, str):
                import json
                try:
                    outcomes = json.loads(outcomes)
                except (json.JSONDecodeError, ValueError):
                    outcomes = None

            if clob_ids and outcomes and len(clob_ids) >= 2 and len(outcomes) >= 2:
                for i, outcome_name in enumerate(outcomes):
                    o = str(outcome_name).upper()
                    if o in ("YES", "HIGHER", "ABOVE", "UP"):
                        yes_token = clob_ids[i]
                    elif o in ("NO", "LOWER", "BELOW", "DOWN"):
                        no_token = clob_ids[i]

                # If outcomes don't match known names, assume first=YES, second=NO
                if not yes_token and len(clob_ids) >= 2:
                    logger.info(f"[DEBUG] Unknown outcomes {outcomes} for {asset}, assuming index 0=YES, 1=NO")
                    yes_token = clob_ids[0]
                    no_token = clob_ids[1]

        if yes_token:
            logger.debug(f"Token IDs for {asset}: YES={yes_token[:16]}... NO={str(no_token)[:16] if no_token else 'None'}...")
        else:
            logger.warning(f"No token IDs found for {asset}! keys={list(market.keys())[:10]}")

        # Detect direction from question
        question = market.get("question", "").lower()
        direction = "above"
        # Expanded keywords for "below" markets
        below_keywords = ["below", "less than", "under", "lower", "stays below", "not above", "<"]
        if any(k in question for k in below_keywords):
            direction = "below"

        return {
            "market_id": market_id,
            "question": market.get("question", f"{asset} 5-min Interval"),
            "asset": asset,
            "direction": direction,
            "threshold": threshold,
            "end_time": end_time,
            "yes_price": yes_price,
            "no_price": no_price,
            "yes_token": yes_token,
            "no_token": no_token,
            "volume": volume,
            "is_neg_risk": market.get("negRisk") is True or market.get("neg_risk") is True,
            "raw_market": market,
            "slug": market.get("slug", "")
        }

    def _extract_strike_price(self, market: dict) -> float | None:
        """Extract the starting strike price for the Up/Down market."""
        # 1. Try common metadata fields
        for field in ("strike", "initialStrike", "price"):
            val = market.get(field)
            if val is not None:
                sf = _safe_float(val)
                if sf is not None and sf > 0:
                    return sf

        # 2. Try regex scanning on question and description
        # Targets: "above 65,123.50", "below 65123", "at 65123.50", "$65,123.50"
        import re
        patterns = [
            r"(?:greater than|above|at|below|strike|price)\s+\$?\s*([\d,]+(?:\.\d+)?)",
            r"\$?\s*([\d,]+(?:\.\d+)?)\s+at\s+", # "65000 at 12:00"
        ]
        
        texts_to_scan = [
            market.get("question", ""),
            market.get("description", ""),
            market.get("title", "")
        ]

        for text in texts_to_scan:
            if not text: continue
            for pattern in patterns:
                match = re.search(pattern, text, re.IGNORECASE)
                if match:
                    raw = match.group(1).replace(",", "")
                    sf = _safe_float(raw)
                    if sf is not None and sf > 0:
                        return sf
                    
        return None

    def _parse_end_time(self, market: dict) -> datetime | None:
        """Extract expiry datetime from market metadata."""
        for field in ("endDate", "end_date_iso", "expirationDate", "end_date", "end_time"):
            val = market.get(field)
            if val and isinstance(val, str):
                try:
                    val = val.replace("Z", "+00:00")
                    dt = datetime.fromisoformat(val)
                    if dt.tzinfo is None:
                        dt = dt.replace(tzinfo=timezone.utc)
                    return dt
                except (ValueError, TypeError):
                    continue
        return None


def _safe_float(val) -> float | None:
    if val is None:
        return None
    try:
        return float(val)
    except (TypeError, ValueError):
        return None


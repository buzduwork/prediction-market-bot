# Prediction Market Penny Sniper

A Polymarket trading bot that buys the winning side of 5-minute binary crypto markets seconds before expiry, when the outcome is already mathematically decided but the token is still trading below $1.00.

Built for Polymarket's BTC/ETH/XRP/SOL/DOGE hourly "Will X be above $Y at HH:MM?" markets. No hedge, no directional bets — a pure convergence trade on an already-resolved outcome.

```
                ┌──────────────────────────┐
                │   Polymarket Gamma API   │◄─── market scan (REST + WS)
                └──────────────────────────┘
                             │
     price feed              │              winner lookup
  ┌─────────────┐            ▼            ┌──────────────────┐
  │  Binance    │ ──► signal_calculator ──►  TradeExecutor   │
  │  Futures/Sp │     + Chainlink oracle   │   (CLOB signer)  │
  └─────────────┘        consensus         └──────────────────┘
        │                    │                      │
        │                    ▼                      ▼
        │             Telegram alerts         Polymarket CLOB
        │         (shadow + real P&L)            signed orders
        ▼
  REST fallback
  via custom DNS
  (8.8.8.8 / 1.1.1.1)
```

## What it does

Polymarket lists binary markets like **"Will BTC be above $83,000 at 15:05 UTC?"** that expire every 5 minutes. As expiry approaches, if the underlying asset is far enough from the strike, the outcome becomes a near-certainty — but the winning YES/NO token often still trades at $0.92–$0.97 due to illiquidity and taker fees. Buying at $0.95 and holding through resolution at $1.00 returns a ~5% gross on a position that clears in seconds.

This bot:

1. **Scans** Polymarket every 5 seconds for BTC/ETH/XRP/SOL/DOGE 5-min markets near expiry (`T-45s` by default).
2. **Determines the winner** from live Binance Futures/Spot price, cross-validated against a Chainlink oracle on Polygon for consensus.
3. **Filters** signals through a tunable pipeline: minimum candle-body movement (rejects coin-flip closes), max buy price, min net profit after fees, toxic-hour blocklist, price-stability over N seconds, orderbook depth check.
4. **Executes** a marketable buy on the Polymarket CLOB via `py-clob-client`, with a floor-rounded `takerAmount` that provably stays below the limit price (a subtle rounding edge case that otherwise triggers `"invalid amount for a marketable BUY order"` rejections).
5. **Monitors** resolution via the Polymarket oracle event log, auto-redeems winning positions, and reports P&L per trade to Telegram.

Runs two parallel tracks: **shadow mode** logs every signal with simulated P&L for strategy validation, and **real mode** places actual on-chain orders.

## Features

- **Shadow + real trading.** Every rejected, accepted, and executed signal is persisted with full P&L math, so you can backtest filter changes against live data without risking capital.
- **Chainlink oracle consensus.** Won't enter a trade if the on-chain BTC/USD feed disagrees with Binance by more than a configurable threshold — catches stale or manipulated CEX prints at the boundary.
- **Telegram-first control surface.** Wizard-style setup (`/start`), live session reports with win rate and per-asset breakdown, inline keyboards for STATS / STOP / REDEEM / WITHDRAW. Bot doesn't auto-start; every run is user-initiated.
- **Dynamic position sizing.** Position grows with deposit on wins, shrinks on losses (`position_usd = deposit * POSITION_PCT / 100`).
- **Polygon network resilience.** Custom DNS resolver (8.8.8.8 / 1.1.1.1) with REST fallback for Binance, because ccxt breaks when the ISP blocks `api.binance.com`.
- **Streamlit dashboard.** Four-tab view: live settings + fee table, current signals, shadow stats, real trades.
- **Test coverage** on fee formula, signal edge cases, market parsing, and profit math (19 pytest cases).

## Quickstart

### 1. Prerequisites

- Python 3.11+ or Docker
- A Telegram bot token ([@BotFather](https://t.me/BotFather)) and your numeric `chat_id` ([@userinfobot](https://t.me/userinfobot))
- A funded Polygon wallet with USDC.e for real trading (optional — can run shadow-only)
- Polymarket API credentials (generated once via `py-clob-client` using your private key)

### 2. Configure

```bash
cp .env.example .env
# Fill in TELEGRAM_TOKEN, TELEGRAM_CHAT_ID, POLYMARKET_KEY, ...
```

### 3. Run with Docker

```bash
docker compose up -d --build
docker compose logs -f
```

### 4. Or run locally

```bash
python -m venv venv
# Windows
venv\Scripts\activate
# Linux/macOS
source venv/bin/activate

pip install -r requirements.txt
python main.py
```

### 5. Control via Telegram

Send `/start` to your bot → configure parameters inline → press **START BOT**. The bot does nothing until you explicitly start it.

| Command    | Action                                                   |
|------------|----------------------------------------------------------|
| `/start`   | Open the setup wizard and parameter editor               |
| `/stop`    | Stop the bot and print a full session report             |
| `/status`  | Uptime, signals counted, current deposit                 |
| `/deposit` | Current deposit and running P&L                          |

## Dashboard

```bash
streamlit run dashboard/five_min_app.py --server.port 8502
```

Tabs: **Settings** (with live fee table), **Live Signals**, **Shadow Stats**, **Real Trading**.

## How the signal is calculated

For each candidate market within `SECONDS_BEFORE_EXPIRY` of expiry:

```text
winner_side       = "above" if binance_price > threshold else "below"
buy_price         = yes_price  if winner == YES else no_price
candle_body_usd   = |binance_price - five_min_open|
oracle_consensus  = sign(binance_price - threshold) == sign(oracle_price - threshold)

gross_profit      = (1.00 - buy_price) * position_usd
fee               = gross_profit * 0.25 * buy_price * (1 - buy_price)    # Polymarket taker fee
net_profit_pct    = (gross_profit - fee) / position_usd * 100

emit_signal = (
    oracle_consensus
    and time_to_expiry <= SECONDS_BEFORE_EXPIRY
    and candle_body_usd >= MIN_CANDLE_BODY_USD
    and MIN_BUY_PRICE <= buy_price <= MAX_BUY_PRICE
    and net_profit_pct >= MIN_NET_PROFIT_PERCENT
    and orderbook_depth_usd > 0
    and current_hour_utc not in TRADE_BLOCK_HOURS_UTC
    and no_recent_consecutive_losses
)
```

### Polymarket fee reference

```
fee_percent = 0.25 * price * (1 - price) * 100
```

| Buy price | Taker fee | Net profit on $100 |
|-----------|-----------|--------------------|
| 0.90      | 2.25%     | $9.78              |
| 0.93      | 1.63%     | $6.89              |
| 0.95      | 1.19%     | $4.94              |
| 0.96      | 0.96%     | $3.96              |
| 0.97      | 0.73%     | $2.98              |

## Configuration reference

All parameters are editable at runtime through the Telegram setup wizard, or via `.env`.

| Parameter                     | Default | Description                                             |
|-------------------------------|---------|---------------------------------------------------------|
| `MODE`                        | SHADOW  | `SHADOW` (simulated) or `REAL` (live CLOB orders)       |
| `FIXED_POSITION_SIZE_USD`     | 100.0   | Per-trade position in USDC.e                            |
| `POSITION_SIZE_PCT`           | 10.0    | Alternative: % of current deposit per trade             |
| `MAX_BUY_PRICE`               | 0.97    | Skip if winning token trades above this                 |
| `MIN_BUY_PRICE`               | 0.88    | Skip if winning token trades below this                 |
| `SECONDS_BEFORE_EXPIRY`       | 45      | Enter only within this window before expiry             |
| `MIN_CANDLE_BODY_USD`         | 50.0    | Reject if 5-min candle body is smaller than this        |
| `MIN_NET_PROFIT_PERCENT`      | 1.0     | Min net profit after fees to emit a signal              |
| `PRICE_STABILITY_SEC`         | 3.0     | Winner must hold price ≥ MIN for this many seconds      |
| `MOMENTUM_LOOKBACK_TICKS`     | 10      | Ticks for BTC distance-to-threshold trend check         |
| `TRADE_BLOCK_HOURS_UTC`       | 0,3,12,17 | Comma-sep UTC hours to skip (illiquid / news)         |
| `MAX_CONSECUTIVE_LOSSES`      | 1       | Pause after N losses in a row                           |
| `USE_CHAINLINK_VALIDATION`    | true    | Require Binance/oracle consensus before trading         |
| `ORACLE_MAX_DISCREPANCY_USD`  | 10.0    | Reject if feeds diverge by more than this               |

## Project layout

```
main.py                      — entrypoint; starts Telegram controller
config.py                    — pydantic-settings loaded from .env
connectors/
  binance_futures.py         — futures price feed via ccxt + REST fallback
  binance_spot.py            — spot feed (used for official market resolution)
  polymarket.py              — Gamma REST + WS orderbook client
  oracle_client.py           — Chainlink price feed on Polygon
  dns_patch.py               — DNS override for blocked ISPs
strategy/
  market_scanner.py          — regex parser for "Will X be above $Y at HH:MM"
  signal_calculator.py       — profitability math + oracle consensus gate
  five_min_bot.py            — main scan/filter/execute loop
  shadow_tracker.py          — virtual P&L book; validates strategy tweaks
  trade_executor.py          — CLOB order signing; takerAmount rounding fix
storage/
  database.py                — SQLAlchemy engine + session factory
  five_min_models.py         — Alert, FiveMinTrade, FiveMinMarket, Commission
notifications/
  telegram_bot.py            — setup wizard, live alerts, session reports
dashboard/
  five_min_app.py            — Streamlit: settings, signals, shadow, real P&L
tests/
  test_five_min.py           — 19 tests: fees, signals, parser, edge cases
```

## Testing

```bash
python -m pytest tests/test_five_min.py -v
```

## Caveats

- **The CLOB signing path assumes you understand Polygon gas and allowance flows.** First run requires approving USDC.e to the CTF Exchange; the bot does not do this automatically.
- **Polymarket resolves markets via its own oracle (Chainlink + UMA optimistic).** In rare dispute windows, settlement can be delayed. The bot monitors `PayoutRedemption` events directly on-chain rather than relying on the API's `resolved` field.
- **This is research software.** Penny sniping on prediction markets has structural edge but negative skew — you win small, often; you lose rarely, but you lose the full premium. Read the code, run it in shadow mode for at least a week against live data, and size positions you can afford to lose.

## License

MIT. See [LICENSE](LICENSE).

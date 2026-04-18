"""Tests for penny sniping signal calculator and market scanner."""

import pytest
from datetime import datetime, timedelta, timezone
from strategy.signal_calculator import calculate_snipe_signal, poly_fee_percent


# --- Helper ---

def _make_market(asset="BTC", direction="above", threshold=83000,
                 yes_price=0.94, no_price=0.06, seconds_left=3):
    end = datetime.now(timezone.utc) + timedelta(seconds=seconds_left)
    return {
        "market_id": "test-123",
        "question": f"Will {asset} be {direction} ${threshold:,.0f}?",
        "asset": asset,
        "direction": direction,
        "threshold": threshold,
        "end_time": end,
        "yes_price": yes_price,
        "no_price": no_price,
    }


# --- Fee formula tests ---

def test_poly_fee_at_097():
    """fee_percent = 0.25 * 0.97 * 0.03 * 100 = 0.7275%."""
    fee = poly_fee_percent(0.97)
    assert abs(fee - 0.7275) < 0.001


def test_poly_fee_at_050():
    """Max fee at price=0.50: 0.25 * 0.5 * 0.5 * 100 = 6.25%."""
    fee = poly_fee_percent(0.50)
    assert abs(fee - 6.25) < 0.001


def test_poly_fee_at_095():
    fee = poly_fee_percent(0.95)
    assert abs(fee - 1.1875) < 0.001


# --- Signal calculator tests ---

def test_snipe_btc_above_profitable():
    """BTC=83500, threshold=83000, YES=0.94, 3s left → buy_yes."""
    market = _make_market(threshold=83000, yes_price=0.94, seconds_left=3)
    signal = calculate_snipe_signal(market, 83500)
    assert signal is not None
    assert signal["direction"] == "buy_yes"
    assert signal["buy_price"] == 0.94
    assert signal["is_profitable"] is True
    assert signal["net_profit_pct"] > 0


def test_snipe_too_expensive():
    """YES=0.98 > MAX_BUY_PRICE=0.97 → rejected with error."""
    market = _make_market(threshold=83000, yes_price=0.98, seconds_left=3)
    signal = calculate_snipe_signal(market, 83500)
    assert signal is not None
    assert "error" in signal


def test_snipe_too_far_from_expiry():
    """60 seconds left > SECONDS_BEFORE_EXPIRY=5 → None."""
    market = _make_market(threshold=83000, yes_price=0.94, seconds_left=60)
    signal = calculate_snipe_signal(market, 83500)
    assert signal is None


def test_snipe_too_close_to_threshold():
    """BTC=83015, candle_open=83000, body=$15 < MIN_CANDLE_BODY_USD=$50 → rejected."""
    market = _make_market(threshold=83000, yes_price=0.94, seconds_left=3)
    signal = calculate_snipe_signal(market, 83015, candle_open=83000)
    assert signal is not None
    assert "error" in signal


def test_snipe_below_buy_no():
    """BTC=84000, threshold=83000, direction=below → NO wins → buy_no."""
    market = _make_market(direction="below", threshold=83000,
                          yes_price=0.10, no_price=0.90, seconds_left=3)
    signal = calculate_snipe_signal(market, 84000)
    assert signal is not None
    assert signal["direction"] == "buy_no"
    assert signal["buy_price"] == 0.90


def test_snipe_profit_calculation():
    """Verify profit math: price=0.95, position=$100 (explicit to avoid .env dependency)."""
    market = _make_market(threshold=83000, yes_price=0.95, seconds_left=3)
    signal = calculate_snipe_signal(market, 85000, position_usd=100.0)
    assert signal is not None
    # gross = (1 - 0.95) * 100 = $5.00
    assert abs(signal["gross_profit_usd"] - 5.0) < 0.01
    # fee_pct = 0.25 * 0.95 * 0.05 * 100 = 1.1875%
    assert abs(signal["fee_pct"] - 1.1875) < 0.01
    # fee = 5.0 * 0.011875 = $0.059375
    assert abs(signal["fee_amount_usd"] - 0.0594) < 0.01
    # net = 5.0 - 0.059375 = $4.940625
    assert abs(signal["net_profit_usd"] - 4.9406) < 0.01
    # net_pct = 4.940625 / 100 * 100 = 4.94%
    assert abs(signal["net_profit_pct"] - 4.9406) < 0.01


def test_snipe_no_price_derivation():
    """If no_price is None, derived as 1 - yes_price."""
    market = _make_market(threshold=80000, yes_price=0.10, no_price=None,
                          seconds_left=3)
    # BTC=75000 < 80000 → above market: YES loses → buy_no
    # no_price derived as 1 - 0.10 = 0.90 (above MIN_BUY_PRICE=0.85)
    signal = calculate_snipe_signal(market, 75000)
    assert signal is not None
    assert signal["direction"] == "buy_no"
    assert signal["buy_price"] == 0.90


def test_snipe_expired_market():
    """Market already expired → None."""
    market = _make_market(threshold=83000, yes_price=0.94, seconds_left=-5)
    signal = calculate_snipe_signal(market, 85000)
    assert signal is None


# --- Market scanner parse tests ---

def test_parse_market_btc_above():
    from strategy.market_scanner import MarketScanner
    scanner = MarketScanner()
    market = {
        "id": "test-1",
        "question": "Will BTC be above $83,000 on April 1, 03:45?",
        "yes_price": 0.94,
        "no_price": 0.06,
        "endDate": "2026-04-01T03:45:00Z",
    }
    parsed = scanner.parse_market(market, "BTC")
    assert parsed is not None
    assert parsed["asset"] == "BTC"
    assert parsed["direction"] == "above"
    assert parsed["threshold"] == 83000


def test_parse_market_eth_below():
    from strategy.market_scanner import MarketScanner
    scanner = MarketScanner()
    market = {
        "id": "test-2",
        "question": "Will Ethereum be below $1,800 at 14:30 UTC on April 2?",
        "yes_price": 0.85,
    }
    parsed = scanner.parse_market(market, "ETH")
    assert parsed is not None
    assert parsed["asset"] == "ETH"
    assert parsed["direction"] == "below"
    assert parsed["threshold"] == 1800


def test_parse_market_5min_with_strike_field():
    """5-min market with explicit strike metadata field → threshold extracted."""
    from strategy.market_scanner import MarketScanner
    scanner = MarketScanner()
    market = {
        "id": "test-4",
        "question": "Will BTC be above $83,500 at 14:10 UTC?",
        "yes_price": 0.91,
        "no_price": 0.09,
        "strike": "83500",
        "endDate": "2026-04-08T14:10:00Z",
        "clobTokenIds": '["111", "222"]',
        "outcomes": '["Yes", "No"]',
    }
    parsed = scanner.parse_market(market, "BTC")
    assert parsed is not None
    assert parsed["asset"] == "BTC"
    assert parsed["direction"] == "above"
    assert parsed["threshold"] == 83500.0


def test_parse_market_5min_threshold_from_question():
    """5-min market where threshold is parsed from question text."""
    from strategy.market_scanner import MarketScanner
    scanner = MarketScanner()
    market = {
        "id": "test-5",
        "question": "Will BTC be above $72,000 at 18:30?",
        "yes_price": 0.93,
        "endDate": "2026-04-08T18:30:00Z",
    }
    parsed = scanner.parse_market(market, "BTC")
    assert parsed is not None
    assert parsed["threshold"] == 72000.0

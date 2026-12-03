"""
tests/test_stock_session_manager.py
===================================
Unit tests for the 1-hour HTTP polling multi-stock StockSessionManager.
"""

from __future__ import annotations

import os
from datetime import date, datetime, timedelta
from unittest.mock import MagicMock

try:
    import zoneinfo
    IST = zoneinfo.ZoneInfo("Asia/Kolkata")
except Exception:
    import pytz
    IST = pytz.timezone("Asia/Kolkata")

from config.settings import Settings
from src.stock_session_manager import StockSessionManager


def _mock_stock_settings(tmp_path) -> Settings:
    os.environ["KITE_API_KEY"] = "mock_key"
    os.environ["KITE_API_SECRET"] = "mock_secret"
    os.environ["KITE_ACCESS_TOKEN"] = "mock_token"
    os.environ["DISCORD_WEBHOOK_URL"] = "https://discord.com/api/webhooks/test"
    os.environ["LIVE_ORDER_PLACEMENT"] = "false"
    s = Settings.load("config/settings.yml")
    s.stocks = ["LT", "ICICIBANK"]
    s.max_open_positions = 1
    s.candle_interval_minutes = 60
    s.positional = True
    return s


def _make_candles(days: int = 8, breakout_last: bool = True) -> list[dict]:
    """Generate synthetic market-hours 60-minute candles ending at 2026-12-29 11:15 IST."""
    start_day = date(2026, 12, 29) - timedelta(days=days - 1)
    bar_hours = [9, 10, 11, 12, 13, 14, 15]
    rows = []
    idx = 0
    for d_off in range(days):
        d = start_day + timedelta(days=d_off)
        for h in bar_hours:
            if d == date(2026, 12, 29) and h > 11:
                break
            dt = datetime(d.year, d.month, d.day, h, 15, tzinfo=IST)
            price = 1000.0 + (2.0 if idx % 2 == 0 else -2.0)
            if breakout_last and d == date(2026, 12, 29) and h == 11:
                price = 1200.0  # Strong CE breakout above R1, Upper BB, RSI > 70
            rows.append({
                "date": dt,
                "open": price - 2.0,
                "high": price + 3.0,
                "low": price - 3.0,
                "close": price,
                "volume": 10000,
            })
            idx += 1
    return rows


def test_resolve_stock_tokens(tmp_path) -> None:
    s = _mock_stock_settings(tmp_path)
    kite = MagicMock()
    kite.instruments.return_value = [
        {"instrument_type": "EQ", "tradingsymbol": "LT", "instrument_token": 111},
        {"instrument_type": "EQ", "tradingsymbol": "ICICIBANK", "instrument_token": 222},
        {"instrument_type": "EQ", "tradingsymbol": "OTHER", "instrument_token": 333},
    ]
    kite.positions.return_value = {"net": []}
    sm = StockSessionManager(
        settings=s,
        kite_client=kite,
        notifier=MagicMock(),
        state_manager=MagicMock(**{"reconcile.return_value": {"status": "CLEAN"}}),
    )
    tokens = sm.resolve_stock_tokens()
    assert tokens == {"LT": 111, "ICICIBANK": 222}


def test_max_open_positions_gate_and_expiry_exit(tmp_path) -> None:
    s = _mock_stock_settings(tmp_path)
    kite = MagicMock()
    kite.positions.return_value = {"net": []}

    expiry_d = date(2026, 12, 29)
    def mock_instruments(exch):
        if exch == "NSE":
            return [
                {"instrument_type": "EQ", "tradingsymbol": "LT", "instrument_token": 111},
                {"instrument_type": "EQ", "tradingsymbol": "ICICIBANK", "instrument_token": 222},
            ]
        return [
            {"name": "LT", "tradingsymbol": "LT26DEC1200CE", "instrument_type": "CE", "strike": 1200.0, "expiry": expiry_d, "lot_size": 175},
            {"name": "ICICIBANK", "tradingsymbol": "ICICIBANK26DEC1200CE", "instrument_type": "CE", "strike": 1200.0, "expiry": expiry_d, "lot_size": 700},
        ]

    kite.instruments.side_effect = mock_instruments
    kite.ltp.return_value = {
        "NFO:LT26DEC1200CE": {"last_price": 45.0},
        "NFO:ICICIBANK26DEC1200CE": {"last_price": 40.0},
    }
    candles = _make_candles(8, breakout_last=True)
    kite.historical_data.return_value = candles

    sm = StockSessionManager(
        settings=s,
        kite_client=kite,
        notifier=MagicMock(),
        state_manager=MagicMock(**{"reconcile.return_value": {"status": "CLEAN"}}),
    )

    now_after_close = candles[-1]["date"] + timedelta(minutes=61)
    sm.evaluate_all_stocks(now_ist=now_after_close)

    # LT entered first; ICICIBANK blocked by max_open_positions=1
    assert sm._active_underlying == "LT"
    assert sm._order_mgr.open_symbol == "LT26DEC1200CE"

    # Simulate expiry day at 15:15 IST -> should force-close LT position
    expiry_now = datetime(2026, 12, 29, 15, 16, tzinfo=IST)
    sm.evaluate_all_stocks(now_ist=expiry_now)
    assert sm._active_underlying is None
    assert sm._order_mgr.open_symbol is None


def test_liquidity_spread_guard(tmp_path) -> None:
    from src.strike_selector import StrikeSelector
    kite = MagicMock()
    sel = StrikeSelector(kite=kite, underlying="LT")

    # 1. Tight spread & sufficient volume -> pass
    kite.quote.return_value = {
        "NFO:LT26DEC1200CE": {
            "volume": 500,
            "depth": {"buy": [{"price": 49.5}], "sell": [{"price": 50.0}]},
        }
    }
    ok, reason = sel.check_liquidity("LT26DEC1200CE", max_spread_pct=2.0, min_volume=1)
    assert ok is True
    assert "OK" in reason

    # 2. Wide spread (>2%) -> reject
    kite.quote.return_value = {
        "NFO:LT26DEC1200CE": {
            "volume": 500,
            "depth": {"buy": [{"price": 45.0}], "sell": [{"price": 50.0}]},
        }
    }
    ok, reason = sel.check_liquidity("LT26DEC1200CE", max_spread_pct=2.0, min_volume=1)
    assert ok is False
    assert "Wide spread" in reason

    # 3. Zero volume -> reject
    kite.quote.return_value = {
        "NFO:LT26DEC1200CE": {
            "volume": 0,
            "depth": {"buy": [{"price": 49.5}], "sell": [{"price": 50.0}]},
        }
    }
    ok, reason = sel.check_liquidity("LT26DEC1200CE", max_spread_pct=2.0, min_volume=1)
    assert ok is False
    assert "Zero/low volume" in reason


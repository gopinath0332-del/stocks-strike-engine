"""
tests/test_session_manager.py
=============================
Unit tests for weekend detection and market hours enforcement.
"""

from datetime import datetime, timezone, timedelta, date
from unittest.mock import MagicMock
import pandas as pd
import pytest
from src.session_manager import is_weekend, is_market_hours, SessionManager
from config.settings import Settings
from src.indicators import apply_all

IST = timezone(timedelta(hours=5, minutes=30))


def _mock_settings() -> Settings:
    import os
    os.environ["KITE_API_KEY"] = "mock_key"
    os.environ["KITE_API_SECRET"] = "mock_secret"
    os.environ["KITE_ACCESS_TOKEN"] = "mock_token"
    os.environ["DISCORD_WEBHOOK_URL"] = "https://discord.com/api/webhooks/test"
    s = Settings.load("config/settings.yml")
    s.positional = False
    s.eod_exit_time = "15:20"
    return s


def test_is_weekend():
    # 2026-11-07 is Saturday
    sat = datetime(2026, 11, 7, 12, 0, tzinfo=IST)
    assert is_weekend(sat) is True

    # 2026-11-08 is Sunday
    sun = datetime(2026, 11, 8, 12, 0, tzinfo=IST)
    assert is_weekend(sun) is True

    # 2026-11-06 is Friday
    fri = datetime(2026, 11, 6, 12, 0, tzinfo=IST)
    assert is_weekend(fri) is False

    # 2026-11-09 is Monday
    mon = datetime(2026, 11, 9, 10, 0, tzinfo=IST)
    assert is_weekend(mon) is False


def test_is_market_hours():
    # Saturday afternoon: Market is closed
    sat = datetime(2026, 11, 7, 12, 0, tzinfo=IST)
    assert is_market_hours(sat) is False

    # Monday 08:50 AM (pre-market): Market is not open yet
    mon_early = datetime(2026, 11, 9, 8, 50, tzinfo=IST)
    assert is_market_hours(mon_early) is False

    # Monday 09:14 AM (tick stream warmup / open): Market is open
    mon_open = datetime(2026, 11, 9, 9, 14, tzinfo=IST)
    assert is_market_hours(mon_open) is True

    # Monday 11:30 AM (active session): Market is open
    mon_mid = datetime(2026, 11, 9, 11, 30, tzinfo=IST)
    assert is_market_hours(mon_mid) is True

    # Monday 15:30 PM: Market close cutoff
    mon_close = datetime(2026, 11, 9, 15, 30, tzinfo=IST)
    assert is_market_hours(mon_close) is True

    # Monday 15:31 PM: Market is closed
    mon_late = datetime(2026, 11, 9, 15, 31, tzinfo=IST)
    assert is_market_hours(mon_late) is False


def _mock_premarket_datetime(monkeypatch, fake_now=None):
    if fake_now is None:
        fake_now = datetime(2026, 11, 26, 9, 0, 0, tzinfo=IST)

    class MockDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return fake_now

    monkeypatch.setattr("src.session_manager.datetime", MockDatetime)
    return fake_now


def test_preseed_historical_candles_success(monkeypatch):
    mock_kite = MagicMock()
    now_ist = _mock_premarket_datetime(monkeypatch)
    yesterday = datetime(2026, 11, 25, 9, 15, tzinfo=IST)

    # 300 dummy historical candles
    sample_records = [
        {
            "date": yesterday + timedelta(minutes=5 * i),
            "open": 24000.0 + i,
            "high": 24010.0 + i,
            "low": 23990.0 + i,
            "close": 24005.0 + i,
            "volume": 1000 + i,
        }
        for i in range(300)
    ]
    mock_kite.historical_data.return_value = sample_records

    mock_notifier = MagicMock()
    mock_firestore = MagicMock()
    mock_state = MagicMock()
    mock_state.reconcile.return_value = {"status": "CLEAN"}

    sm = SessionManager(
        settings=_mock_settings(),
        kite_client=mock_kite,
        notifier=mock_notifier,
        firestore=mock_firestore,
        state_manager=mock_state,
    )

    # sm.__init__ calls preseed_historical_candles(count=250) and fetch_daily_pivots()
    assert len(sm._candle_buffer) == 250
    assert mock_kite.historical_data.call_count == 2

    # Check candle fields
    first_candle = sm._candle_buffer[0]
    assert "open" in first_candle
    assert "high" in first_candle
    assert "low" in first_candle
    assert "close" in first_candle
    assert "volume" in first_candle
    assert "timestamp" in first_candle
    assert "date" in first_candle
    assert first_candle["date"] == yesterday.date()


def test_preseed_historical_candles_empty(monkeypatch):
    _mock_premarket_datetime(monkeypatch)
    mock_kite = MagicMock()
    mock_kite.historical_data.return_value = []

    mock_notifier = MagicMock()
    mock_firestore = MagicMock()
    mock_state = MagicMock()
    mock_state.reconcile.return_value = {"status": "CLEAN"}

    sm = SessionManager(
        settings=_mock_settings(),
        kite_client=mock_kite,
        notifier=mock_notifier,
        firestore=mock_firestore,
        state_manager=mock_state,
    )

    assert len(sm._candle_buffer) == 0


def test_preseed_historical_candles_exception_graceful(monkeypatch):
    _mock_premarket_datetime(monkeypatch)
    mock_kite = MagicMock()
    mock_kite.historical_data.side_effect = Exception("API connection timed out")

    mock_notifier = MagicMock()
    mock_firestore = MagicMock()
    mock_state = MagicMock()
    mock_state.reconcile.return_value = {"status": "CLEAN"}

    sm = SessionManager(
        settings=_mock_settings(),
        kite_client=mock_kite,
        notifier=mock_notifier,
        firestore=mock_firestore,
        state_manager=mock_state,
    )

    assert len(sm._candle_buffer) == 0


def test_preseed_enables_immediate_pivot_and_indicator_readiness(monkeypatch):
    _mock_premarket_datetime(monkeypatch)
    mock_kite = MagicMock()
    yesterday = datetime(2026, 11, 6, 9, 15, tzinfo=IST)
    today = datetime(2026, 11, 9, 9, 15, tzinfo=IST)

    # Pre-seed 50 bars from yesterday (2026-11-06)
    yesterday_records = [
        {
            "date": yesterday + timedelta(minutes=5 * i),
            "open": 24500.0 + (i % 4) * 5,
            "high": 24520.0 + (i % 4) * 5,
            "low": 24480.0 + (i % 4) * 5,
            "close": 24500.0 + ((i + 1) % 4) * 5,
            "volume": 5000,
        }
        for i in range(50)
    ]
    mock_kite.historical_data.return_value = yesterday_records

    mock_notifier = MagicMock()
    mock_firestore = MagicMock()
    mock_state = MagicMock()
    mock_state.reconcile.return_value = {"status": "CLEAN"}

    sm = SessionManager(
        settings=_mock_settings(),
        kite_client=mock_kite,
        notifier=mock_notifier,
        firestore=mock_firestore,
        state_manager=mock_state,
    )

    assert len(sm._candle_buffer) == 50

    # Now add the very first 09:20 AM closed candle of today (2026-11-09)
    sm._candle_buffer.append({
        "open": 24560.0,
        "high": 24590.0,
        "low": 24550.0,
        "close": 24580.0,
        "volume": 6000.0,
        "timestamp": today + timedelta(minutes=5),
        "date": today.date(),
    })

    assert len(sm._candle_buffer) == 51

    # Convert buffer to DataFrame and apply indicators
    df = pd.DataFrame(list(sm._candle_buffer))
    df = apply_all(
        df,
        st_atr_period=10,
        st_factor=3.0,
        st_buffer_points=0.0,
        rsi_length=14,
        bb_length=20,
        bb_mult=2.0,
    )

    # Inspect the latest bar (the first candle of today)
    latest_bar = df.iloc[-1]
    assert pd.notna(latest_bar["pivot"]), "Pivot should NOT be NaN on the first morning candle"
    assert pd.notna(latest_bar["r1"]), "R1 should NOT be NaN on the first morning candle"
    assert pd.notna(latest_bar["s1"]), "S1 should NOT be NaN on the first morning candle"
    assert pd.notna(latest_bar["st"]), "Supertrend should NOT be NaN"
    assert pd.notna(latest_bar["rsi"]), "RSI should NOT be NaN"
    assert pd.notna(latest_bar["bb_basis"]), "Bollinger Bands should NOT be NaN"

    # Expected pivots based on yesterday's day range:
    # High max = 24535, Low min = 24480, Close last = 24510
    expected_p = (24535.0 + 24480.0 + 24510.0) / 3.0
    assert round(latest_bar["pivot"], 2) == round(expected_p, 2)


def test_session_watchdog_eod_exit_triggers(monkeypatch):
    mock_kite = MagicMock()
    mock_notifier = MagicMock()
    mock_state = MagicMock()
    mock_state.reconcile.return_value = {"status": "CLEAN"}

    sm = SessionManager(
        settings=_mock_settings(),
        kite_client=mock_kite,
        notifier=mock_notifier,
        state_manager=mock_state,
    )
    sm._running = True
    sm._order_mgr._open_symbol = "NIFTY26NOV25200CE"
    sm._order_mgr._entry_price = 250.0
    sm._spot = 25300.0

    fake_now = datetime(2026, 11, 19, 15, 20, 5, tzinfo=IST)
    class MockDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return fake_now

    monkeypatch.setattr("src.session_manager.datetime", MockDatetime)
    sm._order_mgr.handle_exit = MagicMock()

    def stop_after_one(*args, **kwargs):
        sm._running = False
    monkeypatch.setattr("src.session_manager._time.sleep", stop_after_one)

    sm._session_watchdog()

    sm._order_mgr.handle_exit.assert_called_once()
    call_kwargs = sm._order_mgr.handle_exit.call_args[1]
    assert "EOD 15:20 Watchdog Exit" in call_kwargs["reason"]
    assert call_kwargs["candle_time"] == fake_now


def test_session_watchdog_stale_websocket_recovery(monkeypatch):
    mock_kite = MagicMock()
    mock_notifier = MagicMock()
    mock_state = MagicMock()
    mock_state.reconcile.return_value = {"status": "CLEAN"}

    sm = SessionManager(
        settings=_mock_settings(),
        kite_client=mock_kite,
        notifier=mock_notifier,
        state_manager=mock_state,
    )
    sm._running = True
    mock_ticker = MagicMock()
    mock_ws = MagicMock()
    mock_ticker.ws = mock_ws
    sm._ticker = mock_ticker

    fake_now = datetime(2026, 11, 19, 11, 30, 0, tzinfo=IST)
    class MockDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return fake_now

    monkeypatch.setattr("src.session_manager.datetime", MockDatetime)

    import time as _t
    sm._last_tick_time = _t.time() - 75.0
    sm._last_reconnect_attempt = 0.0

    def stop_after_one(*args, **kwargs):
        sm._running = False
    monkeypatch.setattr("src.session_manager._time.sleep", stop_after_one)

    sm._session_watchdog()

    mock_ws.dropConnection.assert_called_once_with(abort=True)
    mock_notifier.info.assert_called()


def test_startup_reconciliation_past_eod_auto_closes(monkeypatch):
    mock_kite = MagicMock()
    mock_notifier = MagicMock()
    mock_state = MagicMock()

    def mock_rec(kite, order_manager, signal_engine, live_mode, notifier):
        order_manager.restore_state(symbol="NIFTY26NOV25200CE", entry_price=260.0)
        signal_engine.restore_state(position="CE", trade_today=1)
        return {"status": "recovered_simulation_position"}
    mock_state.reconcile.side_effect = mock_rec

    fake_now = datetime(2026, 11, 19, 15, 25, 0, tzinfo=IST)
    class MockDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return fake_now

    monkeypatch.setattr("src.session_manager.datetime", MockDatetime)

    sm = SessionManager(
        settings=_mock_settings(),
        kite_client=mock_kite,
        notifier=mock_notifier,
        state_manager=mock_state,
    )

    assert sm._order_mgr.open_symbol is None
    assert sm._engine.position is None


def test_session_watchdog_dispatches_eod_summary_after_1530(monkeypatch):
    mock_kite = MagicMock()
    mock_notifier = MagicMock()
    mock_state = MagicMock()
    mock_state.reconcile.return_value = {"status": "CLEAN"}

    sm = SessionManager(
        settings=_mock_settings(),
        kite_client=mock_kite,
        notifier=mock_notifier,
        state_manager=mock_state,
    )
    sm._running = True

    # 2026-11-26 15:30:03 IST (Thursday, trading day, 3s past market close)
    fake_now = datetime(2026, 11, 26, 15, 30, 3, tzinfo=IST)

    class MockDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return fake_now

    monkeypatch.setattr("src.session_manager.datetime", MockDatetime)
    sm._send_eod_summary = MagicMock()
    sm.stop = MagicMock(side_effect=lambda: setattr(sm, "_running", False))

    sm._session_watchdog()

    sm._send_eod_summary.assert_called_once_with(fake_now)
    sm.stop.assert_called_once()


def test_standby_skips_init_warmup(monkeypatch):
    # Post-market 15:35 IST on a trading day should skip pivot & candle warmup on __init__
    _mock_premarket_datetime(monkeypatch, datetime(2026, 11, 26, 15, 35, 0, tzinfo=IST))
    mock_kite = MagicMock()
    mock_notifier = MagicMock()
    mock_state = MagicMock()
    mock_state.reconcile.return_value = {"status": "CLEAN"}

    sm = SessionManager(
        settings=_mock_settings(),
        kite_client=mock_kite,
        notifier=mock_notifier,
        state_manager=mock_state,
    )

    assert len(sm._candle_buffer) == 0
    assert sm._daily_pivots is None
    mock_kite.historical_data.assert_not_called()


def test_intentional_stop_suppresses_ws_error(monkeypatch):
    _mock_premarket_datetime(monkeypatch, datetime(2026, 11, 26, 11, 0, 0, tzinfo=IST))
    mock_kite = MagicMock()
    mock_notifier = MagicMock()
    mock_state = MagicMock()
    mock_state.reconcile.return_value = {"status": "CLEAN"}

    sm = SessionManager(
        settings=_mock_settings(),
        kite_client=mock_kite,
        notifier=mock_notifier,
        state_manager=mock_state,
    )
    sm._ticker = MagicMock()
    sm.stop()

    sm._on_error(None, 1006, "connection was closed uncleanly")
    sm._on_close(None, 1006, "connection was closed uncleanly")
    mock_notifier.error.assert_not_called()


def test_heartbeat_watchdog_holiday_recheck_stops_session(monkeypatch):
    _mock_premarket_datetime(monkeypatch, datetime(2026, 11, 26, 10, 0, 0, tzinfo=IST))
    mock_kite = MagicMock()
    mock_notifier = MagicMock()
    mock_state = MagicMock()
    mock_state.reconcile.return_value = {"status": "CLEAN"}

    sm = SessionManager(
        settings=_mock_settings(),
        kite_client=mock_kite,
        notifier=mock_notifier,
        state_manager=mock_state,
    )
    sm._running = True
    sm._ticker = MagicMock()

    import time as _t
    sm._last_tick_time = _t.time() - 400.0
    sm._last_reconnect_attempt = 0.0
    sm._consecutive_stale_reconnects = 2  # Next attempt is #3 -> triggers holiday re-check

    monkeypatch.setattr("src.session_manager.sync_nse_holidays", MagicMock(return_value={}))
    # First call (is_trading_day at 15:30 check) False/True doesn't matter since time < 15:30;
    # is_market_hours -> True; is_market_holiday(..., auto_sync=False) -> True
    monkeypatch.setattr("src.session_manager.is_market_holiday", lambda *a, **kw: True)
    monkeypatch.setattr("src.session_manager.get_holiday_name", lambda *a, **kw: "Special Exchange Holiday")
    sm.stop = MagicMock(side_effect=lambda: setattr(sm, "_running", False))

    sm._session_watchdog()

    mock_notifier.market_holiday.assert_called_once()
    sm.stop.assert_called_once()


def test_signals_logger_not_propagating(tmp_path, monkeypatch):
    import logging
    import src.logger as logger_mod

    monkeypatch.setattr(logger_mod, "LOG_DIR", str(tmp_path))
    logger_mod.setup_logger("INFO")
    sig_logger = logging.getLogger("signals")
    assert sig_logger.propagate is False






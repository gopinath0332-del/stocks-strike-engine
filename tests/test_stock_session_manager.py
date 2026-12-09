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

    # Simulate 1 trading day before expiry (2026-12-28, Mon) at 15:16 IST -> should force-close LT position
    expiry_minus_1 = datetime(2026, 12, 28, 15, 16, tzinfo=IST)
    sm.evaluate_all_stocks(now_ist=expiry_minus_1)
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


def test_morning_restart_at_0930_when_started_before_0930(tmp_path, monkeypatch) -> None:
    s = _mock_stock_settings(tmp_path)
    s.enforce_market_hours = True
    kite = MagicMock()
    kite.instruments.return_value = [
        {"instrument_type": "EQ", "tradingsymbol": "LT", "instrument_token": 111},
        {"instrument_type": "EQ", "tradingsymbol": "ICICIBANK", "instrument_token": 222},
    ]
    kite.positions.return_value = {"net": []}
    kite.profile.return_value = {"user_id": "TESTUSER"}
    notifier = MagicMock()

    sm = StockSessionManager(
        settings=s,
        kite_client=kite,
        notifier=notifier,
        state_manager=MagicMock(**{"reconcile.return_value": {"status": "CLEAN"}}),
    )

    # 2026-12-04 is a Friday (trading day)
    times = iter([
        datetime(2026, 12, 4, 0, 43, 33, tzinfo=IST),  # startup before 09:30
        datetime(2026, 12, 4, 9, 29, 55, tzinfo=IST),  # first loop tick
        datetime(2026, 12, 4, 9, 30, 1, tzinfo=IST),   # crossed 09:30 -> should exit for restart
    ])
    fake_dt = MagicMock(wraps=datetime)
    fake_dt.now.side_effect = lambda tz=None: next(times)
    monkeypatch.setattr("src.stock_session_manager.datetime", fake_dt)
    monkeypatch.setattr("src.stock_session_manager._time.sleep", lambda _: None)
    monkeypatch.setattr("src.stock_session_manager.is_market_holiday", lambda _: False)

    sm.start()

    assert sm._running is False
    notifier.morning_briefing.assert_called_once()
    notifier.eod_summary.assert_not_called()
    notifier.flush.assert_called_once()
    notifier.stop.assert_called_once()


def test_no_morning_restart_when_started_after_0930(tmp_path, monkeypatch) -> None:
    s = _mock_stock_settings(tmp_path)
    s.enforce_market_hours = True
    kite = MagicMock()
    kite.instruments.return_value = [
        {"instrument_type": "EQ", "tradingsymbol": "LT", "instrument_token": 111},
        {"instrument_type": "EQ", "tradingsymbol": "ICICIBANK", "instrument_token": 222},
    ]
    kite.positions.return_value = {"net": []}
    kite.profile.return_value = {"user_id": "TESTUSER"}
    notifier = MagicMock()

    sm = StockSessionManager(
        settings=s,
        kite_client=kite,
        notifier=notifier,
        state_manager=MagicMock(**{"reconcile.return_value": {"status": "CLEAN"}}),
    )

    # Started at 09:30:10 (after 09:30 restart), reaches EOD 15:30, then enters standby until next morning 09:30
    times = iter([
        datetime(2026, 12, 4, 9, 30, 10, tzinfo=IST),  # startup after 09:30
        datetime(2026, 12, 4, 9, 30, 15, tzinfo=IST),  # stays running
        datetime(2026, 12, 4, 15, 30, 1, tzinfo=IST),  # EOD summary -> enters standby
        datetime(2026, 12, 4, 15, 30, 31, tzinfo=IST), # still in standby
        datetime(2026, 12, 5, 9, 30, 1, tzinfo=IST),   # next day 09:30 -> clean exit for restart
    ])
    fake_dt = MagicMock(wraps=datetime)
    fake_dt.now.side_effect = lambda tz=None: next(times)
    monkeypatch.setattr("src.stock_session_manager.datetime", fake_dt)
    monkeypatch.setattr("src.stock_session_manager._time.sleep", lambda _: None)
    monkeypatch.setattr("src.stock_session_manager.is_market_holiday", lambda _: False)

    sm.start()

    notifier.morning_briefing.assert_called_once()
    notifier.eod_summary.assert_called_once()


def test_expiry_minus_1_rollover_to_next_month() -> None:
    from src.strike_selector import StrikeSelector
    kite = MagicMock()
    exp1 = date(2026, 12, 29)  # Tuesday
    exp2 = date(2027, 1, 26)   # Next month
    kite.instruments.return_value = [
        {"name": "HAL", "tradingsymbol": "HAL26DEC5000CE", "instrument_type": "CE", "strike": 5000.0, "expiry": exp1, "lot_size": 150},
        {"name": "HAL", "tradingsymbol": "HAL27JAN5000CE", "instrument_type": "CE", "strike": 5000.0, "expiry": exp2, "lot_size": 150},
    ]
    sel = StrikeSelector(kite=kite, underlying="HAL")

    # On 2026-12-24 (Thu, >1 trading day before 2026-12-29), keeps current expiry
    assert sel.get_target_expiry(current_date=date(2026, 12, 24), roll_if_today=True, roll_days_before=1) == exp1
    # On 2026-12-28 (Mon, 1 trading day before 2026-12-29), rolls to next expiry
    assert sel.get_target_expiry(current_date=date(2026, 12, 28), roll_if_today=True, roll_days_before=1) == exp2


def test_started_after_market_close_enters_standby_without_eod_spam(tmp_path, monkeypatch) -> None:
    s = _mock_stock_settings(tmp_path)
    s.enforce_market_hours = True
    kite = MagicMock()
    kite.positions.return_value = {"net": []}
    notifier = MagicMock()

    sm = StockSessionManager(
        settings=s,
        kite_client=kite,
        notifier=notifier,
        state_manager=MagicMock(**{"reconcile.return_value": {"status": "CLEAN"}}),
    )

    times = iter([
        datetime(2026, 12, 8, 15, 30, 10, tzinfo=IST),  # started after 15:30
        datetime(2026, 12, 8, 16, 0, 0, tzinfo=IST),    # stays in standby
        datetime(2026, 12, 9, 9, 30, 1, tzinfo=IST),    # next day 09:30 -> clean exit
    ])
    fake_dt = MagicMock(wraps=datetime)
    fake_dt.now.side_effect = lambda tz=None: next(times)
    monkeypatch.setattr("src.stock_session_manager.datetime", fake_dt)
    monkeypatch.setattr("src.stock_session_manager._time.sleep", lambda _: None)
    monkeypatch.setattr("src.stock_session_manager.is_market_holiday", lambda _: False)

    sm.start()

    notifier.morning_briefing.assert_not_called()
    notifier.eod_summary.assert_not_called()
    kite.instruments.assert_not_called()
    notifier.flush.assert_called_once()
    notifier.stop.assert_called_once()


def test_historical_data_retries_transient_kt_common_error(tmp_path, monkeypatch) -> None:
    from kiteconnect.exceptions import GeneralException

    s = _mock_stock_settings(tmp_path)
    s.stocks = ["DIVISLAB"]
    kite = MagicMock()
    kite.instruments.return_value = [
        {"instrument_type": "EQ", "tradingsymbol": "DIVISLAB", "instrument_token": 2800641},
    ]
    kite.positions.return_value = {"net": []}
    candles = _make_candles(8, breakout_last=False)
    kite.historical_data.side_effect = [
        GeneralException("Request failed (kt-common)."),
        candles,
    ]
    monkeypatch.setattr("src.stock_session_manager._time.sleep", lambda _: None)

    sm = StockSessionManager(
        settings=s,
        kite_client=kite,
        notifier=MagicMock(),
        state_manager=MagicMock(**{"reconcile.return_value": {"status": "CLEAN"}}),
    )
    now_after_close = candles[-1]["date"] + timedelta(minutes=61)
    sm.evaluate_all_stocks(now_ist=now_after_close)

    assert kite.historical_data.call_count == 2
    assert sm._per_stock["DIVISLAB"]["last_dt"] is not None


def test_historical_data_does_not_retry_token_exception(tmp_path, monkeypatch) -> None:
    from kiteconnect.exceptions import TokenException

    s = _mock_stock_settings(tmp_path)
    s.stocks = ["DIVISLAB"]
    kite = MagicMock()
    kite.instruments.return_value = [
        {"instrument_type": "EQ", "tradingsymbol": "DIVISLAB", "instrument_token": 2800641},
    ]
    kite.positions.return_value = {"net": []}
    kite.historical_data.side_effect = TokenException("Incorrect `api_key` or `access_token`.")
    monkeypatch.setattr("src.stock_session_manager._time.sleep", lambda _: None)

    sm = StockSessionManager(
        settings=s,
        kite_client=kite,
        notifier=MagicMock(),
        state_manager=MagicMock(**{"reconcile.return_value": {"status": "CLEAN"}}),
    )
    sm.evaluate_all_stocks(now_ist=datetime(2026, 12, 8, 15, 15, 8, tzinfo=IST))

    assert kite.historical_data.call_count == 1
    assert sm._per_stock["DIVISLAB"]["last_dt"] is None


def test_enter_position_does_not_reselect_strike_in_order_manager(tmp_path) -> None:
    s = _mock_stock_settings(tmp_path)
    s.stocks = ["HAL"]
    kite = MagicMock()
    kite.instruments.return_value = [
        {"instrument_type": "EQ", "tradingsymbol": "HAL", "instrument_token": 589569},
    ]
    kite.positions.return_value = {"net": []}

    sm = StockSessionManager(
        settings=s,
        kite_client=kite,
        notifier=MagicMock(),
        state_manager=MagicMock(**{"reconcile.return_value": {"status": "CLEAN"}}),
    )

    selector = MagicMock()
    selector.select.return_value = ("HAL27JAN5000CE", 145.0)
    selector.get_instrument.return_value = {
        "tradingsymbol": "HAL27JAN5000CE",
        "lot_size": 150,
        "strike": 5000,
        "expiry": date(2027, 1, 28),
    }
    selector.check_liquidity.return_value = (True, "OK")
    sm._per_stock["HAL"]["selector"] = selector

    candle_time = datetime(2026, 12, 30, 11, 15, tzinfo=IST)
    sm._enter_position(
        sym="HAL",
        option_type="CE",
        spot=4980.0,
        candle_time=candle_time,
        indicators={"rsi": 74.0, "upper_bb": 4950.0, "r1": 4960.0},
    )

    assert selector.select.call_count == 1
    assert sm._order_mgr.open_symbol == "HAL27JAN5000CE"
    assert sm._order_mgr.entry_price == 145.0


def test_shared_nfo_instrument_cache_fetched_once_across_stocks(tmp_path) -> None:
    s = _mock_stock_settings(tmp_path)
    s.stocks = ["DIVISLAB", "HAL", "APARINDS"]
    kite = MagicMock()
    nfo_master = [
        {"name": "DIVISLAB", "instrument_type": "CE", "tradingsymbol": "DIVISLAB26DEC6000CE", "strike": 6000, "lot_size": 100, "expiry": date(2026, 12, 31)},
        {"name": "HAL", "instrument_type": "CE", "tradingsymbol": "HAL26DEC5000CE", "strike": 5000, "lot_size": 150, "expiry": date(2026, 12, 31)},
        {"name": "APARINDS", "instrument_type": "PE", "tradingsymbol": "APARINDS26DEC9000PE", "strike": 9000, "lot_size": 100, "expiry": date(2026, 12, 31)},
    ]
    kite.instruments.return_value = nfo_master
    kite.positions.return_value = {"net": []}

    sm = StockSessionManager(
        settings=s,
        kite_client=kite,
        notifier=MagicMock(),
        state_manager=MagicMock(**{"reconcile.return_value": {"status": "CLEAN"}}),
    )

    divi_insts = sm._per_stock["DIVISLAB"]["selector"].get_instruments()
    hal_insts = sm._per_stock["HAL"]["selector"].get_instruments()
    apar_insts = sm._per_stock["APARINDS"]["selector"].get_instruments()

    assert len(divi_insts) == 1 and divi_insts[0]["tradingsymbol"] == "DIVISLAB26DEC6000CE"
    assert len(hal_insts) == 1 and hal_insts[0]["tradingsymbol"] == "HAL26DEC5000CE"
    assert len(apar_insts) == 1 and apar_insts[0]["tradingsymbol"] == "APARINDS26DEC9000PE"
    kite.instruments.assert_called_once_with("NFO")


def test_warmup_candles_controls_historical_fetch_window(tmp_path) -> None:
    s = _mock_stock_settings(tmp_path)
    s.stocks = ["HAL"]
    s.warmup_candles = 360
    s.candle_interval_minutes = 60
    kite = MagicMock()
    kite.instruments.return_value = [
        {"instrument_type": "EQ", "tradingsymbol": "HAL", "instrument_token": 589569},
    ]
    kite.positions.return_value = {"net": []}
    kite.historical_data.return_value = []

    sm = StockSessionManager(
        settings=s,
        kite_client=kite,
        notifier=MagicMock(),
        state_manager=MagicMock(**{"reconcile.return_value": {"status": "CLEAN"}}),
    )

    now_ist = datetime(2026, 12, 9, 10, 15, 5, tzinfo=IST)
    sm.evaluate_all_stocks(now_ist=now_ist)

    call_kwargs = kite.historical_data.call_args.kwargs
    lookback_days = (call_kwargs["to_date"] - call_kwargs["from_date"]).days
    # 360 bars / 6 bars_per_day = 60 trading days -> ceil(60 * 1.6) + 5 = 101 days
    assert lookback_days == 101


def test_startup_restored_position_sends_mtm_heartbeat(tmp_path) -> None:
    s = _mock_stock_settings(tmp_path)
    s.stocks = ["HAL"]
    kite = MagicMock()
    kite.instruments.return_value = [
        {"name": "HAL", "instrument_type": "CE", "tradingsymbol": "HAL26DEC5000CE", "strike": 5000, "lot_size": 150, "expiry": date(2026, 12, 31)},
    ]
    kite.ltp.return_value = {"NFO:HAL26DEC5000CE": {"last_price": 210.0}}

    state_mgr = MagicMock()
    def _mock_reconcile(kite, order_manager, signal_engine, live_mode, notifier=None, positional=None):
        order_manager.restore_state(
            symbol="HAL26DEC5000CE",
            entry_price=180.0,
            trade_id="SIM_HAL_1",
            qty=150,
            product="NRML",
        )
        return {"status": "recovered_simulation_position", "trade_today": 0, "symbol": "HAL26DEC5000CE"}
    state_mgr.reconcile.side_effect = _mock_reconcile

    notifier = MagicMock()
    sm = StockSessionManager(
        settings=s,
        kite_client=kite,
        notifier=notifier,
        state_manager=state_mgr,
    )

    notifier.mtm_update.assert_called_once()
    kw = notifier.mtm_update.call_args.kwargs
    assert kw["symbol"] == "HAL26DEC5000CE"
    assert kw["underlying"] == "HAL"
    assert kw["current_ltp"] == 210.0
    assert kw["unrealized_pnl"] == 4500.0
    assert kw["context"] == "Startup Restored"

    notifier.reset_mock()
    sm._send_open_position_mtm(context="EOD Carry-Forward")
    notifier.mtm_update.assert_called_once()
    assert notifier.mtm_update.call_args.kwargs["context"] == "EOD Carry-Forward"


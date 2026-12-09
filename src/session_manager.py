"""
src/session_manager.py
======================
Top-level orchestrator that ties together:
  - Kite WebSocket (live tick subscription)
  - CandleBuilder (3-min OHLCV aggregation)
  - Indicators (Supertrend, RSI, BB, Pivots)
  - SignalEngine (entry / exit evaluation)
  - OrderManager (order placement / simulation)
  - DiscordNotifier (alerts)

NIFTY 50 instrument token: 256265 (NSE)
This is the index token used for tick subscription.

Data flow
---------
  Kite WS tick
    └─► CandleBuilder.on_tick()
          └─► [candle closed] → update rolling DataFrame
                └─► apply_all(indicators)
                      └─► SignalEngine.evaluate()
                            └─► OrderManager.handle_*()
                                  └─► DiscordNotifier.*()
"""

from __future__ import annotations

import logging
import threading
import time as _time
from collections import deque
from datetime import datetime, time, timedelta, timezone

import pandas as pd

try:
    import zoneinfo
    IST = zoneinfo.ZoneInfo("Asia/Kolkata")
except Exception:
    import pytz
    IST = pytz.timezone("Asia/Kolkata")

from kiteconnect import KiteTicker

from config.settings import Settings
from src.candle_builder import Candle, CandleBuilder
from src.discord_notifier import DiscordNotifier
from src.firestore_service import FirestoreService
from src.indicators import apply_all
from src.kite_auth import build_authenticated_kite
from src.market_calendar import (
    get_holiday_name,
    get_next_trading_day,
    is_market_holiday,
    is_market_hours,
    is_trading_day,
    is_weekend,
    sync_nse_holidays,
)
from src.order_manager import OrderManager
from src.position_sizer import PositionSizer
from src.signal_engine import SignalEngine
from src.state_manager import StateManager

logger = logging.getLogger(__name__)
signals_logger = logging.getLogger("signals")
NIFTY_TOKEN = 256265           # Kite instrument token for NIFTY 50 index

# Minimum candles in the rolling buffer before signals are evaluated
# (needs at least BB_LENGTH=20 candles for valid indicators)
MIN_CANDLES = 25


class SessionManager:
    """
    Manages a full intraday trading session.

    Parameters
    ----------
    settings : Settings
        Loaded application settings.
    """

    def __init__(
        self,
        settings: Settings,
        kite_client: KiteConnect | None = None,
        notifier: DiscordNotifier | None = None,
        firestore: FirestoreService | None = None,
        state_manager: StateManager | None = None,
    ) -> None:
        self._s = settings
        self._custom_holidays = getattr(settings, "custom_holidays", None)

        # Latest known NIFTY spot price (from ticks)
        self._spot: float = 0.0

        # Tick tracking for heartbeat watchdog
        self._last_tick_time: float | None = None
        self._last_reconnect_attempt: float = 0.0
        self._consecutive_stale_reconnects: int = 0

        self._ticker: KiteTicker | None = None
        self._running: bool = False
        self._intentional_stop: bool = False
        self._recovering_ws: bool = False

        # Build Kite REST client (or use injected client)
        self._kite = (
            kite_client
            if kite_client is not None
            else build_authenticated_kite(
                settings.kite_api_key, settings.kite_access_token
            )
        )

        # Core components
        self._notifier = notifier or DiscordNotifier(
            webhook_url=settings.discord_webhook_url,
            live_order_placement=settings.live_order_placement,
        )
        self._firestore = firestore or FirestoreService(
            credentials_path=settings.firestore_credentials_path,
            collection_name=settings.firestore_collection,
        )
        # State Manager (Crash Recovery & Position Persistence)
        self._state_manager = state_manager or StateManager()

        self._engine = SignalEngine(
            entry_cutoff=time(*settings.entry_cutoff_hhmm),
            eod_exit=time(*settings.eod_exit_hhmm),
            state_manager=self._state_manager,
            skip_first_candle=getattr(settings, "skip_first_candle", False),
            positional=getattr(settings, "positional", False),
        )
        self._sizer = PositionSizer(
            initial_capital=settings.sizing_initial_capital,
            base_lots=settings.sizing_base_lots,
            max_lots=settings.sizing_max_lots,
            profit_step_per_lot=settings.sizing_profit_step_per_lot,
            min_trades_per_scale=settings.sizing_min_trades_per_scale,
            step_down_dd_pct=settings.sizing_step_down_dd_pct,
            units_per_lot=65,
            alloc_pct=settings.sizing_alloc_pct,
        )
        self._order_mgr = OrderManager(
            kite=self._kite,
            signal_engine=self._engine,
            notifier=self._notifier,
            lot_size=settings.lot_size,
            live_order_placement=settings.live_order_placement,
            strategy_name=settings.strategy_name,
            firestore_service=self._firestore,
            state_manager=self._state_manager,
            position_sizer=self._sizer,
            use_broker_balance=settings.sizing_use_broker_balance,
            sizing_mode=settings.sizing_mode,
            strike_selection_mode=settings.strike_selection_mode,
            target_delta=settings.target_delta,
            product=settings.product,
        )

        # Log initial position sizing & broker balance status
        try:
            init_sizing = self._order_mgr.evaluate_sizing_status()
            logger.info(
                "Sizing Engine Ready: Current=%d lot(s) | Rec=%d lot(s) | Equity=₹%,.2f | %s",
                init_sizing.current_lots, init_sizing.recommended_lots,
                init_sizing.current_equity, init_sizing.reason,
            )
        except Exception as exc:
            logger.debug("Initial sizing evaluation skipped: %s", exc)

        # Run startup reconciliation and recovery
        logger.info("Running startup state reconciliation...")
        reconcile_kwargs: dict[str, Any] = {
            "kite": self._kite,
            "order_manager": self._order_mgr,
            "signal_engine": self._engine,
            "live_mode": settings.live_order_placement,
            "notifier": self._notifier,
        }
        if getattr(settings, "positional", False):
            reconcile_kwargs["positional"] = True
        rec_result = self._state_manager.reconcile(**reconcile_kwargs)
        logger.info("Reconciliation complete: %s", rec_result.get("status"))

        # Safety Check: If position was restored on startup but current time is past EOD exit, force close immediately
        if self._order_mgr.open_symbol is not None and not getattr(settings, "positional", False):
            now_ist = datetime.now(tz=IST)
            eod_hh, eod_mm = settings.eod_exit_hhmm
            if now_ist.time() >= time(eod_hh, eod_mm):
                logger.warning(
                    "🚨 [STARTUP RECONCILIATION] Restored position %s at %s, which is >= EOD exit (%s)! Force-closing immediately.",
                    self._order_mgr.open_symbol,
                    now_ist.strftime("%H:%M:%S"),
                    settings.eod_exit_time,
                )
                self._order_mgr.handle_exit(
                    reason=f"EOD {settings.eod_exit_time} Startup Watchdog Exit",
                    exit_price=0.0,
                    candle_time=now_ist,
                    spot=self._spot or 0.0,
                )
        self._candle_builder = CandleBuilder(
            interval_minutes=settings.candle_interval_minutes,
            market_hours_only=settings.enforce_market_hours,
        )

        # Rolling OHLCV buffer (deque of dicts → converted to DataFrame on demand)
        self._candle_buffer: deque[dict] = deque(maxlen=300)

        # Cache official Daily Pivots (P, R1, S1) & pre-seed historical candles on startup
        # Skip during weekend, holiday, or post-market (>= 15:30) standby to avoid wasted API calls
        # and pre-login token errors; _start_active_session() warms them up before market open.
        self._daily_pivots: dict[str, float] | None = None
        now_init_ist = datetime.now(tz=IST)
        should_warmup_on_init = (
            not settings.enforce_market_hours
            or (
                is_trading_day(now_init_ist, self._custom_holidays)
                and now_init_ist.time() < time(15, 30)
            )
        )
        if should_warmup_on_init:
            self.fetch_daily_pivots()
            preseed_cnt = getattr(settings, "warmup_candles", 250)
            self.preseed_historical_candles(count=preseed_cnt)
        else:
            logger.info(
                "Skipping startup pivot/candle warmup during standby (%s IST).",
                now_init_ist.strftime("%Y-%m-%d %H:%M"),
            )

        # Daily metrics for EOD summary
        self._candles_evaluated_today: int = 0
        self._session_date: date = datetime.now(tz=IST).date()

    # ------------------------------------------------------------------
    # Public entry point & Market Hours Orchestration
    # ------------------------------------------------------------------

    def run(self) -> None:
        """Start the session. Enforces market hours and weekend bypass."""
        mode = "LIVE" if self._s.live_order_placement else "SIMULATION"
        logger.info("Starting Stocks Strike Engine in %s mode.", mode)
        self._running = True

        if not self._s.enforce_market_hours:
            logger.info("Market hours enforcement disabled. Connecting WebSocket directly.")
            self._start_active_session()
            return

        now_ist = datetime.now(tz=IST)

        # 1. Weekend Check (Saturday & Sunday)
        if is_weekend(now_ist):
            day_name = now_ist.strftime("%A")
            next_trade_date = get_next_trading_day(now_ist, self._custom_holidays)
            next_session_str = next_trade_date.strftime("%A (%d %b)")
            logger.info(
                "⏸️ Today is %s (Weekend). NSE market is closed. WebSocket connection bypassed.",
                day_name,
            )
            self._notifier.info(
                f"⏸️ **Stocks Strike Engine in Weekend Standby**\n"
                f"• Today is **{day_name}** — Indian markets (NSE) are closed.\n"
                f"• WebSocket connection bypassed.\n"
                f"• Engine is sleeping in standby mode, awaiting {next_session_str} 09:14 IST open."
            )
            self._standby_loop()
            return

        # 2. Market Holiday Check (NSE Official & Custom Holidays)
        if is_market_holiday(now_ist, self._custom_holidays):
            holiday_name = get_holiday_name(now_ist, self._custom_holidays) or "NSE Trading Holiday"
            day_name = now_ist.strftime("%A")
            date_str = now_ist.strftime("%Y-%m-%d")
            next_trade_date = get_next_trading_day(now_ist, self._custom_holidays)
            next_session_str = next_trade_date.strftime("%A, %d %b %Y")
            logger.info(
                "🏖️ Today is %s (%s) — %s. NSE market is closed. WebSocket connection bypassed.",
                date_str,
                day_name,
                holiday_name,
            )
            self._notifier.market_holiday(
                holiday_name=holiday_name,
                date_str=date_str,
                day_name=day_name,
                next_session=next_session_str,
            )
            self._standby_loop()
            return

        # 3. Weekday Outside Market Hours Check
        if not is_market_hours(now_ist, self._custom_holidays):
            t = now_ist.time()
            if t < time(9, 14):
                logger.info(
                    "⏸️ Pre-market standby (%s IST). Waiting for market open at 09:14 IST.",
                    now_ist.strftime("%H:%M"),
                )
                self._notifier.info(
                    f"⏳ **Stocks Strike Engine — Pre-Market Standby**\n"
                    f"• Time: **{now_ist.strftime('%H:%M:%S')} IST**\n"
                    f"• Historical Pre-seed: **{len(self._candle_buffer)} candles loaded** ✅\n"
                    f"• Status: Service online & waiting for 09:14 IST morning briefing."
                )
            else:
                logger.info(
                    "⏸️ Post-market standby (%s IST). Market closed for today.",
                    now_ist.strftime("%H:%M"),
                )
            self._standby_loop()
            return

        # 3. Active market session!
        self._start_active_session()

    def _start_active_session(self) -> None:
        """Starts WebSocket and watchdog for an active trading session."""
        if not self._daily_pivots:
            self.fetch_daily_pivots()
        if len(self._candle_buffer) < MIN_CANDLES:
            preseed_cnt = getattr(self._s, "warmup_candles", 250)
            self.preseed_historical_candles(count=preseed_cnt)
        self._intentional_stop = False
        self._recovering_ws = False
        self._consecutive_stale_reconnects = 0
        self._send_morning_briefing()
        threading.Thread(target=self._session_watchdog, name="SessionWatchdog", daemon=True).start()
        self._start_ticker()

    def fetch_daily_pivots(self) -> dict[str, float] | None:
        """
        Fetches the official previous trading day's bar (interval='day') from Kite
        and calculates Traditional Daily Pivot Points: P, R1, S1.
        Matches TradingView's ta.pivot_point_levels('Traditional', 'D') exactly.
        """
        if not self._kite:
            return self._daily_pivots

        try:
            today = datetime.now(tz=IST).date()
            from_dt = today - timedelta(days=6)
            records = self._kite.historical_data(
                instrument_token=NIFTY_TOKEN,
                from_date=from_dt,
                to_date=today,
                interval="day",
            )
            if records:
                prev_bar = records[-1]
                rec_date = prev_bar.get("date")
                if hasattr(rec_date, "date") and rec_date.date() == today and len(records) >= 2:
                    prev_bar = records[-2]

                ph = float(prev_bar["high"])
                pl = float(prev_bar["low"])
                pc = float(prev_bar["close"])

                p = (ph + pl + pc) / 3.0
                pivot = round(p, 2)
                r1 = round(2.0 * p - pl, 2)
                s1 = round(2.0 * p - ph, 2)

                self._daily_pivots = {
                    "pivot": pivot,
                    "r1": r1,
                    "s1": s1,
                    "prev_close": pc,
                    "prev_high": ph,
                    "prev_low": pl,
                }
                logger.info(
                    "Official Daily Pivots cached: P=%.2f, R1=%.2f, S1=%.2f (from prev bar H=%.2f, L=%.2f, C=%.2f)",
                    pivot, r1, s1, ph, pl, pc,
                )
                return self._daily_pivots
        except Exception as exc:
            logger.debug("Could not compute daily pivots from Kite daily data: %s", exc)

        return self._daily_pivots

    def preseed_historical_candles(self, count: int = 250) -> int:
        """
        Pre-seeds historical NIFTY 50 candles into `_candle_buffer`.

        Fetches the last `count` closed 5-minute candles from the Kite historical API.
        This warms up Supertrend, RSI, Bollinger Bands, and Traditional Pivots so
        the engine is ready to evaluate signals on the very first candle of the day
        without waiting 2 hours (25 candles) for buffer warm-up.

        Returns the number of candles loaded into the buffer.
        """
        if not self._kite:
            logger.debug("Kite client not initialized; skipping candle pre-seeding.")
            return 0

        try:
            now_ist = datetime.now(tz=IST)
            from_dt = now_ist.date() - timedelta(days=10)
            interval_str = (
                "minute"
                if self._s.candle_interval_minutes == 1
                else f"{self._s.candle_interval_minutes}minute"
            )

            records = self._kite.historical_data(
                instrument_token=NIFTY_TOKEN,
                from_date=from_dt,
                to_date=now_ist,
                interval=interval_str,
            )

            if not records:
                logger.warning("No historical candles returned for NIFTY 50 token %d.", NIFTY_TOKEN)
                return 0

            # Take the latest `count` closed bars
            recent_records = records[-count:] if len(records) > count else records

            self._candle_buffer.clear()
            for rec in recent_records:
                rec_dt = rec.get("date")
                if hasattr(rec_dt, "tzinfo") and rec_dt.tzinfo is not None:
                    ist_ts = rec_dt.astimezone(IST)
                elif hasattr(rec_dt, "replace"):
                    ist_ts = rec_dt.replace(tzinfo=IST)
                elif isinstance(rec_dt, str):
                    try:
                        parsed_dt = datetime.fromisoformat(rec_dt)
                        ist_ts = parsed_dt if parsed_dt.tzinfo else parsed_dt.replace(tzinfo=IST)
                    except Exception:
                        ist_ts = now_ist
                else:
                    ist_ts = now_ist

                self._candle_buffer.append({
                    "open": float(rec.get("open", 0.0)),
                    "high": float(rec.get("high", 0.0)),
                    "low": float(rec.get("low", 0.0)),
                    "close": float(rec.get("close", 0.0)),
                    "volume": float(rec.get("volume", 0.0)),
                    "timestamp": ist_ts,
                    "date": ist_ts.date(),
                })

            logger.info(
                "Pre-seeded %d historical %s candles into buffer (Buffer size: %d).",
                len(self._candle_buffer),
                interval_str,
                len(self._candle_buffer),
            )
            return len(self._candle_buffer)

        except Exception as exc:
            logger.warning("Could not pre-seed historical candles: %s", exc)
            return len(self._candle_buffer)

    def _send_morning_briefing(self) -> None:
        """Gathers account, token, and daily pivot data to dispatch the 09:14 AM morning briefing."""
        mode = "LIVE" if self._s.live_order_placement else "SIMULATION"
        user_id = "Zerodha User"
        available_cash: float | None = None
        prev_close: float | None = None
        pivot: float | None = None
        r1: float | None = None
        s1: float | None = None

        # 1. Fetch user profile / ID
        try:
            profile = self._kite.profile()
            user_id = profile.get("user_id", user_id)
        except Exception as exc:
            logger.debug("Could not fetch user profile: %s", exc)

        # 2. Fetch cash margin
        try:
            margins = self._kite.margins(segment="equity")
            avail = margins.get("available", {})
            available_cash = float(avail.get("live_balance") or avail.get("cash") or margins.get("net") or 0.0)
        except Exception as exc:
            logger.debug("Could not fetch margins: %s", exc)

        # 3. Fetch previous day High, Low, Close and compute Pivots
        if not self._daily_pivots:
            self.fetch_daily_pivots()

        if self._daily_pivots:
            pivot = self._daily_pivots.get("pivot")
            r1 = self._daily_pivots.get("r1")
            s1 = self._daily_pivots.get("s1")
            prev_close = self._daily_pivots.get("prev_close")

        # 4. Dispatch Discord briefing
        try:
            self._notifier.morning_briefing(
                user_id=user_id,
                mode=mode,
                lot_size=self._s.lot_size,
                timeframe=self._s.candle_interval_minutes,
                entry_cutoff=self._s.entry_cutoff_time,
                eod_exit=self._s.eod_exit_time,
                available_cash=available_cash,
                prev_close=prev_close,
                pivot=pivot,
                r1=r1,
                s1=s1,
            )
            logger.info(
                "Morning briefing dispatched to Discord: User=%s, Cash=%s, Pivots(P=%.2f, R1=%.2f, S1=%.2f)",
                user_id,
                f"₹{available_cash:,.2f}" if available_cash is not None else "N/A",
                pivot or 0.0,
                r1 or 0.0,
                s1 or 0.0,
            )
        except Exception as exc:
            logger.warning("Failed to send morning briefing: %s", exc)

    def _standby_loop(self) -> None:
        """Standby loop when market is closed, checking every 60s until market opens."""
        logger.info("Entering low-power standby loop. Checking market status every 60s...")
        last_notified_holiday_date: date | None = (
            datetime.now(tz=IST).date()
            if is_market_holiday(datetime.now(tz=IST), self._custom_holidays)
            else None
        )
        while self._running:
            now_ist = datetime.now(tz=IST)
            today_date = now_ist.date()

            # Date rollover holiday check (alerts once per holiday date in continuous standby)
            if is_market_holiday(now_ist, self._custom_holidays):
                if last_notified_holiday_date != today_date:
                    last_notified_holiday_date = today_date
                    holiday_name = get_holiday_name(now_ist, self._custom_holidays) or "NSE Trading Holiday"
                    day_name = now_ist.strftime("%A")
                    date_str = now_ist.strftime("%Y-%m-%d")
                    next_trade_date = get_next_trading_day(now_ist, self._custom_holidays)
                    next_session_str = next_trade_date.strftime("%A, %d %b %Y")
                    logger.info(
                        "🏖️ [Standby Loop] Today is %s (%s) — %s. NSE market is closed.",
                        date_str,
                        day_name,
                        holiday_name,
                    )
                    self._notifier.market_holiday(
                        holiday_name=holiday_name,
                        date_str=date_str,
                        day_name=day_name,
                        next_session=next_session_str,
                    )

            if is_market_hours(now_ist, self._custom_holidays):
                logger.info("Market session is now active (%s IST)! Launching WebSocket...", now_ist.strftime("%H:%M:%S"))
                self._start_active_session()
                break

            # Sleep in small increments so SIGINT/SIGTERM cleanly interrupt
            for _ in range(60):
                if not self._running:
                    break
                _time.sleep(1)

    def _market_close_watchdog(self) -> None:
        """Backward-compatible alias for _session_watchdog."""
        self._session_watchdog()

    def _session_watchdog(self) -> None:
        """
        Continuous background watchdog running during active market session:
          1. Hard EOD Exit Guard: Ensures open positions are force-closed at eod_exit_time
             (default 15:00 IST), completely independent of whether WebSocket ticks or candles arrive.
          2. WebSocket Health Guard: Detects stalled feeds (>60s without ticks during market hours)
             and triggers automatic connection reset.
          3. Market Close Guard: Dispatches EOD summary and shuts down session at 15:30 IST.
        """
        logger.info(
            "Session watchdog armed: Hard EOD exit guard at %s IST | Market close guard at 15:30 IST.",
            self._s.eod_exit_time,
        )
        eod_hh, eod_mm = self._s.eod_exit_hhmm
        eod_target = time(eod_hh, eod_mm)

        while self._running:
            try:
                now_ist = datetime.now(tz=IST)
                now_t = now_ist.time()

                # 1. Hard EOD Exit Guard (at or after 15:00 IST)
                if now_t >= eod_target and self._order_mgr.open_symbol is not None:
                    open_sym = self._order_mgr.open_symbol
                    logger.warning(
                        "🚨 [EOD WATCHDOG] Current time %s is at/past EOD cutoff %s with open position %s! "
                        "Triggering independent hard EOD exit.",
                        now_ist.strftime("%H:%M:%S"),
                        self._s.eod_exit_time,
                        open_sym,
                    )
                    exit_spot = self._spot
                    if (not exit_spot or exit_spot <= 0) and self._kite:
                        try:
                            resp = self._kite.ltp(["NSE:NIFTY 50"])
                            exit_spot = float(resp.get("NSE:NIFTY 50", {}).get("last_price", 0.0))
                        except Exception as exc:
                            logger.debug("Failed to fetch spot LTP during EOD watchdog exit: %s", exc)

                    self._order_mgr.handle_exit(
                        reason=f"EOD {self._s.eod_exit_time} Watchdog Exit",
                        exit_price=0.0,
                        candle_time=now_ist,
                        spot=exit_spot if exit_spot and exit_spot > 0 else 0.0,
                    )

                # 2. Market Close Guard (15:30 IST on a trading day)
                # Evaluated before is_market_hours() since is_market_hours() is False after 15:30:00.
                if is_trading_day(now_ist, self._custom_holidays) and now_t >= time(15, 30):
                    logger.info("Market close reached (15:30 IST). Dispatching EOD summary and stopping session...")
                    self._send_eod_summary(now_ist)
                    self.stop()
                    break

                # Holiday & Market Hours Guard: Exit watchdog if market is closed or today is a holiday
                if not is_market_hours(now_ist, self._custom_holidays):
                    logger.info("Session watchdog: Market is closed or today is a holiday. Shutting down active session...")
                    self.stop()
                    break

                # 3. WebSocket Health Guard (Tick Heartbeat)
                # Evaluated during active trading hours (09:15 to 15:30 IST)
                if time(9, 15) <= now_t < time(15, 30):
                    if self._ticker is not None and self._last_tick_time is not None:
                        stale_sec = _time.time() - self._last_tick_time
                        if stale_sec > 60.0:
                            now_epoch = _time.time()
                            cooldown = min(300.0, 60.0 * (2 ** min(self._consecutive_stale_reconnects, 3)))
                            if (now_epoch - self._last_reconnect_attempt) > cooldown:
                                self._last_reconnect_attempt = now_epoch
                                self._consecutive_stale_reconnects += 1
                                if self._consecutive_stale_reconnects >= 3:
                                    try:
                                        sync_nse_holidays(force=True)
                                        if is_market_holiday(now_ist, self._custom_holidays, auto_sync=False):
                                            holiday_name = get_holiday_name(now_ist, self._custom_holidays, auto_sync=False) or "NSE Trading Holiday"
                                            logger.info(
                                                "🏖️ [HEARTBEAT WATCHDOG] Unannounced holiday detected after %d stale checks: %s. Stopping session.",
                                                self._consecutive_stale_reconnects,
                                                holiday_name,
                                            )
                                            self._notifier.market_holiday(
                                                holiday_name=holiday_name,
                                                date_str=now_ist.strftime("%Y-%m-%d"),
                                                day_name=now_ist.strftime("%A"),
                                                next_session=get_next_trading_day(now_ist, self._custom_holidays).strftime("%A, %d %b %Y"),
                                            )
                                            self.stop()
                                            break
                                    except Exception as exc:
                                        logger.debug("Holiday re-check failed during stale WS watchdog: %s", exc)
                                logger.warning(
                                    "⚠️ [HEARTBEAT WATCHDOG] No ticks received for %ds (threshold 60s, attempt #%d). Recovering stale WebSocket...",
                                    int(stale_sec),
                                    self._consecutive_stale_reconnects,
                                )
                                self._recover_stale_websocket(int(stale_sec))

            except Exception as exc:
                logger.error("Unexpected error in session watchdog loop: %s", exc)

            _time.sleep(5)

    def _recover_stale_websocket(self, stale_seconds: int) -> None:
        """Forces recovery on a silent/stalled WebSocket connection."""
        try:
            self._notifier.info(
                f"⚠️ **WebSocket Feed Stalled**: No ticks received for {stale_seconds}s.\n"
                "• Triggering automated connection reset to restore live feed."
            )
        except Exception as exc:
            logger.debug("Failed to deliver stalled WebSocket alert to Discord: %s", exc)

        try:
            if self._ticker:
                ws_obj = getattr(self._ticker, "ws", None)
                if ws_obj and hasattr(ws_obj, "dropConnection"):
                    logger.info("Dropping stalled WebSocket connection via dropConnection(abort=True)...")
                    self._recovering_ws = True
                    ws_obj.dropConnection(abort=True)
                elif hasattr(self._ticker, "resubscribe"):
                    logger.info("Triggering ticker.resubscribe()...")
                    self._ticker.resubscribe()
        except Exception as exc:
            logger.error("Error while resetting stalled WebSocket: %s", exc)

    def _send_eod_summary(self, now_ist: datetime) -> None:
        """Dispatches the 15:30 IST EOD Session Summary embed to Discord."""
        date_str = now_ist.strftime("%Y-%m-%d")
        today = now_ist.date()

        # 1. Day Range of NIFTY
        day_high: float | None = None
        day_low: float | None = None

        # Inspect local candle buffer for today's bars
        today_candles = [c for c in self._candle_buffer if c.get("date") == today]
        if today_candles:
            day_high = max(c["high"] for c in today_candles)
            day_low = min(c["low"] for c in today_candles)

        # Fallback to Kite OHLC API if local buffer is empty or partial
        if (day_high is None or day_low is None) and self._kite:
            try:
                ohlc_resp = self._kite.ohlc(["NSE:NIFTY 50"])
                data = ohlc_resp.get("NSE:NIFTY 50", {}).get("ohlc", {})
                day_high = day_high or data.get("high")
                day_low = day_low or data.get("low")
            except Exception as exc:
                logger.debug("Could not fetch NIFTY OHLC for EOD summary: %s", exc)

        range_str = (
            f"₹{day_low:,.2f} – ₹{day_high:,.2f}"
            if (day_high and day_low and day_high > 0 and day_low > 0)
            else "N/A"
        )

        # 2. Trades taken summary
        trades_count = self._engine.trade_today
        if trades_count == 0:
            trades_str = "0 (No breakout met all 4 filter criteria)"
        else:
            trades_str = f"{trades_count} (Completed & Managed)"

        # 3. Next session label with holiday awareness
        next_trade_date = get_next_trading_day(now_ist, self._custom_holidays)
        tomorrow = now_ist.date() + timedelta(days=1)
        if is_market_holiday(tomorrow, self._custom_holidays):
            hol_name = get_holiday_name(tomorrow, self._custom_holidays) or "Holiday"
            next_session = f"{next_trade_date.strftime('%A, %d %b')} (Tomorrow: {hol_name} — Closed 🏖️)"
        elif is_weekend(tomorrow):
            next_session = f"{next_trade_date.strftime('%A, %d %b')} 08:50 AM IST (Weekend Standby ⏸️)"
        else:
            next_session = f"tomorrow ({next_trade_date.strftime('%A')}) 08:50 AM IST"

        # 4. Dispatch embed
        try:
            self._notifier.eod_summary(
                date_str=date_str,
                signals_evaluated=self._candles_evaluated_today,
                trades_taken_str=trades_str,
                day_range_str=range_str,
                next_session_str=next_session,
            )
            logger.info(
                "EOD Summary dispatched: Date=%s, Candles=%d, Trades=%d, Range=%s",
                date_str, self._candles_evaluated_today, trades_count, range_str,
            )
        except Exception as exc:
            logger.warning("Failed to dispatch EOD summary: %s", exc)

    def stop(self) -> None:
        """Gracefully stop the WebSocket and exit."""
        logger.info("Stopping session manager...")
        self._intentional_stop = True
        self._running = False
        if self._ticker:
            try:
                self._ticker.stop()
            except Exception as exc:
                logger.debug("Error stopping ticker: %s", exc)
        now_ist = datetime.now(tz=IST)
        if is_market_hours(now_ist):
            self._notifier.info("🛑 Stocks Strike Engine stopped during active market session.")
        else:
            self._notifier.info("⏸️ Stocks Strike Engine stopped (Pre-market restart / standby).")
        self._notifier.stop()

    # ------------------------------------------------------------------
    # Kite WebSocket callbacks
    # ------------------------------------------------------------------

    def _start_ticker(self) -> None:
        self._ticker = KiteTicker(
            api_key=self._s.kite_api_key,
            access_token=self._s.kite_access_token,
        )
        self._ticker.on_connect    = self._on_connect
        self._ticker.on_ticks      = self._on_ticks
        self._ticker.on_close      = self._on_close
        self._ticker.on_error      = self._on_error
        self._ticker.on_reconnect  = self._on_reconnect
        self._ticker.on_noreconnect = self._on_noreconnect

        # Blocking call — runs the event loop internally
        self._ticker.connect(threaded=False)

    def _on_connect(self, ws, response) -> None:  # noqa: ANN001
        self._recovering_ws = False
        logger.info("WebSocket connected. Subscribing to NIFTY 50 (token %d).", NIFTY_TOKEN)
        self._ticker.subscribe([NIFTY_TOKEN])
        self._ticker.set_mode(self._ticker.MODE_FULL, [NIFTY_TOKEN])

    def _on_ticks(self, ws, ticks: list[dict]) -> None:  # noqa: ANN001
        self._last_tick_time = _time.time()
        self._consecutive_stale_reconnects = 0
        for tick in ticks:
            if tick.get("instrument_token") != NIFTY_TOKEN:
                continue

            ltp: float   = tick.get("last_price", 0.0)
            vol: float   = tick.get("volume_traded", 0.0)
            ts: datetime = tick.get("timestamp") or datetime.now(tz=timezone.utc)

            if ltp <= 0:
                continue

            self._spot = ltp
            closed     = self._candle_builder.on_tick(ltp, vol, ts)

            if closed:
                candle = self._candle_builder.last_closed_candle
                # Run indicator + signal evaluation in a separate thread
                # so we don't block the WebSocket receive loop
                threading.Thread(
                    target=self._process_closed_candle,
                    args=(candle,),
                    daemon=True,
                ).start()

    def _on_close(self, ws, code, reason) -> None:  # noqa: ANN001
        if self._intentional_stop or self._recovering_ws:
            logger.info("WebSocket closed during %s (code=%s)", "shutdown" if self._intentional_stop else "recovery", code)
            return
        logger.warning("WebSocket closed: code=%s reason=%s", code, reason)

    def _on_error(self, ws, code, reason) -> None:  # noqa: ANN001
        if self._intentional_stop or self._recovering_ws:
            logger.debug("Suppressed expected WebSocket error during %s: code=%s reason=%s", "shutdown" if self._intentional_stop else "recovery", code, reason)
            return
        logger.error("WebSocket error: code=%s reason=%s", code, reason)
        now_ist = datetime.now(tz=IST)
        if is_market_hours(now_ist, self._custom_holidays):
            self._notifier.error(f"WebSocket error (code={code}): {reason}")
        else:
            logger.debug("Suppressed Discord error alert for code=%s outside active market hours.", code)

    def _on_reconnect(self, ws, attempts_count) -> None:  # noqa: ANN001
        logger.warning("WebSocket reconnecting (attempt %d)…", attempts_count)

    def _on_noreconnect(self, ws) -> None:  # noqa: ANN001
        logger.critical("WebSocket exhausted reconnect attempts. Shutting down.")
        self._notifier.error("WebSocket lost connection permanently. Bot is offline.")
        self._running = False

    # ------------------------------------------------------------------
    # Candle processing pipeline
    # ------------------------------------------------------------------

    def _process_closed_candle(self, candle: Candle) -> None:
        """
        Called (in a background thread) each time a 3-min candle closes.
        Updates indicator buffer, evaluates signals, dispatches orders.
        """
        try:
            ist_ts = candle.timestamp.astimezone(IST)

            # Track daily evaluation count
            c_date = ist_ts.date()
            if c_date != self._session_date:
                self._candles_evaluated_today = 0
                self._session_date = c_date
            self._candles_evaluated_today += 1

            # Append candle to rolling buffer
            self._candle_buffer.append({
                "open":    candle.open,
                "high":    candle.high,
                "low":     candle.low,
                "close":   candle.close,
                "volume":  candle.volume,
                "timestamp": ist_ts,
                "date":    ist_ts.date(),
            })

            if len(self._candle_buffer) < MIN_CANDLES:
                logger.debug(
                    "Buffer warming up: %d / %d candles",
                    len(self._candle_buffer), MIN_CANDLES,
                )
                return

            # Build DataFrame and compute indicators
            df = pd.DataFrame(list(self._candle_buffer))
            df = apply_all(
                df,
                st_atr_period=self._s.st_atr_period,
                st_factor=self._s.st_factor,
                st_buffer_points=self._s.st_buffer_points,
                rsi_length=self._s.rsi_length,
                bb_length=self._s.bb_length,
                bb_mult=self._s.bb_mult,
                daily_pivots=self._daily_pivots,
            )

            # Extract the latest row's indicator values
            last = df.iloc[-1]
            indicators = {
                "bull_trend": bool(last.get("bull_trend", False)),
                "bear_trend": bool(last.get("bear_trend", False)),
                "rsi":        float(last["rsi"])     if pd.notna(last.get("rsi"))      else None,
                "upper_bb":   float(last["bb_upper"]) if pd.notna(last.get("bb_upper")) else None,
                "lower_bb":   float(last["bb_lower"]) if pd.notna(last.get("bb_lower")) else None,
                "r1":         float(last["r1"])      if pd.notna(last.get("r1"))       else None,
                "s1":         float(last["s1"])      if pd.notna(last.get("s1"))       else None,
            }

            logger.debug(
                "Candle %s | C=%.2f bull=%s bear=%s RSI=%.1f",
                ist_ts.strftime("%H:%M"),
                candle.close,
                indicators["bull_trend"],
                indicators["bear_trend"],
                indicators.get("rsi") or 0,
            )

            # Evaluate signals
            result = self._engine.evaluate(candle, indicators)

            signals_logger.info(
                "[CANDLE EVAL] Time=%s | Close=%.2f | Bull=%s Bear=%s | RSI=%.1f | "
                "UpperBB=%.2f LowerBB=%.2f | R1=%.2f S1=%.2f | "
                "Signals: CE_Entry=%s PE_Entry=%s Exit_CE=%s Exit_PE=%s (Reason='%s')",
                ist_ts.strftime("%Y-%m-%d %H:%M:%S"),
                candle.close,
                indicators["bull_trend"],
                indicators["bear_trend"],
                indicators.get("rsi") or 0.0,
                indicators.get("upper_bb") or 0.0,
                indicators.get("lower_bb") or 0.0,
                indicators.get("r1") or 0.0,
                indicators.get("s1") or 0.0,
                result.ce_entry,
                result.pe_entry,
                result.exit_ce,
                result.exit_pe,
                result.exit_reason,
            )

            # Dispatch orders based on signals
            if result.exit_ce or result.exit_pe:
                self._order_mgr.handle_exit(
                    reason=result.exit_reason,
                    exit_price=0.0,
                    candle_time=candle.timestamp,
                    spot=self._spot,
                )

            elif result.ce_entry:
                self._order_mgr.handle_ce_entry(
                    spot=self._spot,
                    candle_time=candle.timestamp,
                    indicators=indicators,
                )

            elif result.pe_entry:
                self._order_mgr.handle_pe_entry(
                    spot=self._spot,
                    candle_time=candle.timestamp,
                    indicators=indicators,
                )

        except Exception as exc:
            logger.exception("Unhandled error in _process_closed_candle: %s", exc)
            self._notifier.error(f"Internal error processing candle: {exc}")


"""
src/stock_session_manager.py
============================
Lightweight HTTP-polling Session Manager for multi-stock 1-hour positional
options buying (no WebSocket required).

Runtime flow:
  1. Checks NSE market hours & holiday calendar (src/market_calendar.py).
  2. Resolves NSE equity instrument tokens for all stocks in settings.stocks.
  3. Reconciles any overnight open positional trade via StateManager / Kite.
  4. Polls kite.historical_data(..., interval="60minute") at each hourly bar
     close (10:15:05, 11:15:05, 12:15:05, 13:15:05, 14:15:05, 15:15:05 IST).
  5. Evaluates Supertrend(10,3), RSI(14), BB(20,2), and Traditional Pivots(R1/S1)
     independently per stock, enforcing max_open_positions globally across the
     portfolio and force-closing on contract expiry day at 15:15 IST.
"""

from __future__ import annotations

import logging
import math
import time as _time
from datetime import date, datetime, time, timedelta
from typing import Any

import pandas as pd
from kiteconnect import KiteConnect
from kiteconnect.exceptions import InputException, PermissionException, TokenException

try:
    import zoneinfo
    IST = zoneinfo.ZoneInfo("Asia/Kolkata")
except Exception:
    import pytz
    IST = pytz.timezone("Asia/Kolkata")

from config.settings import Settings
from src.candle_builder import Candle
from src.discord_notifier import DiscordErrorLogHandler, DiscordNotifier
from src.firestore_service import FirestoreService
from src.greeks import calculate_greeks
from src.indicators import apply_all
from src.kite_auth import build_authenticated_kite
from src.market_calendar import (
    get_holiday_name,
    get_next_trading_day,
    get_previous_trading_day,
    is_market_holiday,
    is_weekend,
)
from src.order_manager import OrderManager
from src.position_sizer import PositionSizer
from src.signal_engine import SignalEngine
from src.state_manager import StateManager
from src.strike_selector import StrikeSelector

logger = logging.getLogger(__name__)
signal_logger = logging.getLogger("signals")

# Hourly bar close poll targets (IST) + 15:15 expiry-day check
HOURLY_POLL_TIMES: tuple[time, ...] = (
    time(10, 15, 5),
    time(11, 15, 5),
    time(12, 15, 5),
    time(13, 15, 5),
    time(14, 15, 5),
    time(15, 15, 5),
)
MORNING_REFRESH_TIME: time = time(9, 30, 0)


class StockSessionManager:
    """
    Multi-stock 1-hour HTTP polling orchestrator for Stocks Strike Engine.
    """

    def __init__(
        self,
        settings: Settings,
        kite_client: KiteConnect | None = None,
        notifier: DiscordNotifier | None = None,
        state_manager: StateManager | None = None,
    ) -> None:
        self._s = settings
        self._kite = kite_client or build_authenticated_kite(
            settings.kite_api_key, settings.kite_access_token
        )
        self._notify = notifier or DiscordNotifier(
            webhook_url=settings.discord_webhook_url,
            live_order_placement=settings.live_order_placement,
        )
        root_logger = logging.getLogger()
        for existing in list(root_logger.handlers):
            if isinstance(existing, DiscordErrorLogHandler):
                root_logger.removeHandler(existing)
        self._error_log_handler = DiscordErrorLogHandler(self._notify)
        root_logger.addHandler(self._error_log_handler)
        self._stocks = [s.upper().strip() for s in (settings.stocks or []) if s.strip()]
        allowed_prefixes = tuple(self._stocks) if self._stocks else ("NIFTY",)
        self._state_manager = state_manager or StateManager(
            allowed_prefixes=allowed_prefixes,
            positional=getattr(settings, "positional", True),
        )
        self._firestore = FirestoreService(
            credentials_path=settings.firestore_credentials_path,
            collection_name=settings.firestore_collection,
        )

        # Shared OrderManager used for order placement / simulation & journaling
        self._dummy_engine = SignalEngine(
            entry_cutoff=time(*settings.entry_cutoff_hhmm),
            eod_exit=time(*settings.eod_exit_hhmm),
            state_manager=self._state_manager,
            skip_first_candle=settings.skip_first_candle,
            positional=getattr(settings, "positional", True),
        )
        self._sizer = PositionSizer(
            initial_capital=settings.sizing_initial_capital,
            base_lots=settings.sizing_base_lots,
            max_lots=settings.sizing_max_lots,
            profit_step_per_lot=settings.sizing_profit_step_per_lot,
            min_trades_per_scale=settings.sizing_min_trades_per_scale,
            step_down_dd_pct=settings.sizing_step_down_dd_pct,
            units_per_lot=max(1, settings.lot_size),
        )
        self._order_mgr = OrderManager(
            kite=self._kite,
            signal_engine=self._dummy_engine,
            notifier=self._notify,
            lot_size=max(1, settings.lot_size),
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
            allowed_prefixes=allowed_prefixes,
        )

        # Per-stock state (sharing a single daily NFO instrument cache)
        self._tokens: dict[str, int] = {}
        self._shared_nfo_cache: dict[str, Any] = {}
        self._per_stock: dict[str, dict[str, Any]] = {}
        for sym in self._stocks:
            self._per_stock[sym] = {
                "engine": SignalEngine(
                    entry_cutoff=time(*settings.entry_cutoff_hhmm),
                    eod_exit=time(*settings.eod_exit_hhmm),
                    skip_first_candle=settings.skip_first_candle,
                    positional=getattr(settings, "positional", True),
                ),
                "selector": StrikeSelector(
                    kite=self._kite,
                    underlying=sym,
                    shared_nfo_cache=self._shared_nfo_cache,
                ),
                "last_dt": None,
            }

        # Global open-position tracking (for max_open_positions gate)
        self._active_underlying: str | None = None
        self._active_expiry: date | None = None
        self._running = False
        self._cycles_evaluated = 0
        self._trades_today_log: list[str] = []

        # Reconcile any overnight / pre-existing position on startup
        self._reconcile_startup()

    def _reconcile_startup(self) -> None:
        """Restore any active positional trade from disk or broker."""
        rec = self._state_manager.reconcile(
            kite=self._kite,
            order_manager=self._order_mgr,
            signal_engine=self._dummy_engine,
            live_mode=self._s.live_order_placement,
            notifier=self._notify,
            positional=getattr(self._s, "positional", True),
        )
        open_sym = self._order_mgr.open_symbol
        if open_sym:
            matched = next((s for s in self._stocks if open_sym.startswith(s)), None)
            if matched:
                self._active_underlying = matched
                opt_type = "CE" if open_sym.endswith("CE") else "PE"
                self._per_stock[matched]["engine"].restore_state(
                    position=opt_type,
                    trade_today=int(rec.get("trade_today", 0)),
                    last_reset_date=datetime.now(tz=IST).date(),
                )
                inst = self._per_stock[matched]["selector"].get_instrument(open_sym)
                if inst and inst.get("expiry"):
                    self._active_expiry = inst["expiry"]
                logger.info(
                    "Startup restored positional trade: %s (%s) expiry=%s status=%s",
                    open_sym, matched, self._active_expiry, rec.get("status"),
                )
                self._send_open_position_mtm(context="Startup Restored")

    def _send_open_position_mtm(self, context: str = "EOD Carry-Forward") -> None:
        """Fetch current option LTP and send an unrealized MTM heartbeat to Discord."""
        open_sym = self._order_mgr.open_symbol
        if not open_sym:
            return
        entry_price = float(self._order_mgr.entry_price or 0.0)
        qty = int(getattr(self._order_mgr, "_qty", 0) or 0)
        opt_type = "CE" if open_sym.endswith("CE") else "PE"
        underlying = self._active_underlying or next(
            (s for s in self._stocks if open_sym.startswith(s)), open_sym
        )

        current_ltp: float | None = None
        try:
            resp = self._kite.ltp([f"NFO:{open_sym}"])
            if isinstance(resp, dict):
                val = float(resp.get(f"NFO:{open_sym}", {}).get("last_price", 0.0))
                if val > 0:
                    current_ltp = val
        except Exception as exc:
            logger.warning("Could not fetch MTM LTP for %s: %s", open_sym, exc)

        unrealized_pnl: float | None = None
        roi_pct: float | None = None
        if current_ltp is not None and entry_price > 0 and qty > 0:
            unrealized_pnl = round((current_ltp - entry_price) * qty, 2)
            roi_pct = (unrealized_pnl / (entry_price * qty)) * 100.0

        expiry_str = self._active_expiry.strftime("%d-%b-%Y") if self._active_expiry else None
        self._notify.mtm_update(
            symbol=open_sym,
            underlying=underlying,
            option_type=opt_type,
            qty=qty,
            entry_price=entry_price,
            current_ltp=current_ltp,
            unrealized_pnl=unrealized_pnl,
            roi_pct=roi_pct,
            context=context,
            expiry=expiry_str,
        )

    def resolve_stock_tokens(self) -> dict[str, int]:
        """Fetch NSE instrument master and map configured stocks to EQ tokens."""
        instruments = self._kite.instruments("NSE")
        token_map: dict[str, int] = {}
        wanted = set(self._stocks)
        for inst in instruments:
            if inst.get("instrument_type") == "EQ" and inst.get("tradingsymbol") in wanted:
                token_map[inst["tradingsymbol"]] = int(inst["instrument_token"])
        self._tokens = token_map
        missing = sorted(wanted - set(token_map.keys()))
        if missing:
            logger.warning("Missing NSE tokens for stocks: %s", missing)
        logger.info("Resolved NSE tokens for %d/%d stocks: %s", len(token_map), len(wanted), token_map)
        return token_map

    def _warmup_lookback_days(self) -> int:
        """Compute calendar-day lookback from warmup_candles and candle_interval_minutes."""
        raw_interval = getattr(self._s, "candle_interval_minutes", 60)
        interval_mins = max(1, int(raw_interval) if isinstance(raw_interval, (int, float)) else 60)
        raw_warmup = getattr(self._s, "warmup_candles", 250)
        warmup = max(1, int(raw_warmup) if isinstance(raw_warmup, (int, float)) else 250)
        bars_per_day = max(1, 375 // interval_mins)
        trading_days = math.ceil(warmup / bars_per_day)
        return max(10, math.ceil(trading_days * 1.6) + 5)

    def _fetch_closed_hourly_candles(self, sym: str, token: int, now_ist: datetime) -> pd.DataFrame:
        """Fetch recent 60-minute candles via HTTP with retries and filter to closed bars."""
        from_dt = now_ist - timedelta(days=self._warmup_lookback_days())
        retry_delays = (1.0, 2.0)
        records = None
        for attempt in range(1, len(retry_delays) + 2):
            try:
                records = self._kite.historical_data(
                    instrument_token=token,
                    from_date=from_dt,
                    to_date=now_ist,
                    interval="60minute",
                    continuous=False,
                    oi=False,
                )
                break
            except (TokenException, PermissionException, InputException):
                raise
            except Exception as exc:
                if attempt > len(retry_delays):
                    raise
                delay = retry_delays[attempt - 1]
                logger.warning(
                    "HTTP historical_data attempt %d/%d failed for %s: %s. Retrying in %.1fs...",
                    attempt, len(retry_delays) + 1, sym, exc, delay,
                )
                _time.sleep(delay)

        if not records:
            return pd.DataFrame()

        df = pd.DataFrame(records)
        df["datetime"] = pd.to_datetime(df["date"])
        if df["datetime"].dt.tz is None:
            df["datetime"] = df["datetime"].dt.tz_localize(IST)
        else:
            df["datetime"] = df["datetime"].dt.tz_convert(IST)

        # A 60-min bar starting at t closes at t + 60m (or 15:30 for the 15:15 bar)
        interval_mins = self._s.candle_interval_minutes
        bar_end = df["datetime"] + pd.to_timedelta(interval_mins, unit="m")
        closed_df = df[bar_end <= now_ist].copy().reset_index(drop=True)
        if closed_df.empty:
            return pd.DataFrame()

        closed_df["date"] = closed_df["datetime"].dt.date
        closed_df = apply_all(
            closed_df,
            st_atr_period=self._s.st_atr_period,
            st_factor=self._s.st_factor,
            st_buffer_points=self._s.st_buffer_points,
            rsi_length=self._s.rsi_length,
            bb_length=self._s.bb_length,
            bb_mult=self._s.bb_mult,
        )
        return closed_df

    def _enter_position(
        self,
        sym: str,
        option_type: str,
        spot: float,
        candle_time: datetime,
        indicators: dict[str, Any],
    ) -> None:
        """Select ATM/Delta strike for `sym` and place/simulate the buy order."""
        ctx = self._per_stock[sym]
        selector: StrikeSelector = ctx["selector"]
        days_before = max(0, int(getattr(self._s, "exit_days_before_expiry", 1)))
        opt_sym, opt_ltp = selector.select(
            spot=spot,
            option_type=option_type,
            mode=self._s.strike_selection_mode,
            target_delta=self._s.target_delta,
            current_date=candle_time.astimezone(IST).date(),
            now_dt=candle_time,
            roll_if_today=True,
            roll_days_before=days_before,
        )
        inst = selector.get_instrument(opt_sym)
        lot_size = int(inst["lot_size"]) if inst and inst.get("lot_size") else max(1, self._s.lot_size)
        expiry_dt = inst["expiry"] if inst and inst.get("expiry") else selector.last_selected_expiry

        # Live Bid-Ask Spread & Liquidity Guard
        is_liquid, liq_reason = selector.check_liquidity(
            opt_sym,
            max_spread_pct=float(getattr(self._s, "max_spread_pct", 2.0)),
            min_volume=int(getattr(self._s, "min_option_volume", 1)),
        )
        if not is_liquid:
            msg = f"⚠️ **Entry Skipped ({sym} {option_type}) — Illiquid Option**\n• Contract: `{opt_sym}`\n• Reason: {liq_reason}"
            logger.warning(msg)
            self._notify.info(msg)
            return

        # Bind this stock's StrikeSelector & lot size into OrderManager
        self._order_mgr._strike_selector = selector
        self._order_mgr._base_qty = lot_size
        self._order_mgr._qty = lot_size
        self._order_mgr._sizer.units_per_lot = lot_size
        self._dummy_engine.restore_state(position=None, trade_today=0)

        if option_type == "CE":
            self._order_mgr.handle_ce_entry(
                spot=spot,
                candle_time=candle_time,
                indicators=indicators,
                symbol=opt_sym,
                estimated_ltp=opt_ltp,
            )
        else:
            self._order_mgr.handle_pe_entry(
                spot=spot,
                candle_time=candle_time,
                indicators=indicators,
                symbol=opt_sym,
                estimated_ltp=opt_ltp,
            )

        if self._order_mgr.open_symbol:
            ctx["engine"].on_entry_filled(option_type)
            self._active_underlying = sym
            self._active_expiry = expiry_dt
            self._trades_today_log.append(f"{sym} {self._order_mgr.open_symbol} @ ₹{opt_ltp:.2f}")
            logger.info("Opened %s position: %s (qty=%d, expiry=%s)", sym, self._order_mgr.open_symbol, lot_size, expiry_dt)

    def _exit_position(self, sym: str, reason: str, spot: float, candle_time: datetime) -> None:
        """Close the active position for `sym`."""
        open_sym = self._order_mgr.open_symbol
        if not open_sym:
            return
        exit_ltp = 0.0
        try:
            resp = self._kite.ltp([f"NFO:{open_sym}"])
            exit_ltp = float(resp.get(f"NFO:{open_sym}", {}).get("last_price", 0.0))
        except Exception as exc:
            logger.warning("Failed to fetch exit LTP for %s: %s", open_sym, exc)

        self._order_mgr.handle_exit(
            reason=reason,
            exit_price=exit_ltp,
            candle_time=candle_time,
            spot=spot,
        )
        self._per_stock[sym]["engine"].on_exit_filled()
        self._active_underlying = None
        self._active_expiry = None
        self._trades_today_log.append(f"EXIT {open_sym} ({reason})")

    def evaluate_all_stocks(self, now_ist: datetime | None = None) -> None:
        """Run one hourly HTTP poll cycle across all configured stocks."""
        now_ist = now_ist or datetime.now(tz=IST)
        if not self._tokens:
            self.resolve_stock_tokens()

        self._cycles_evaluated += 1
        evaluated_count = 0
        max_open = int(getattr(self._s, "max_open_positions", 1))

        for sym in self._stocks:
            token = self._tokens.get(sym)
            if not token:
                continue
            try:
                df = self._fetch_closed_hourly_candles(sym, token, now_ist)
            except Exception as exc:
                logger.error("HTTP historical_data failed for %s: %s", sym, exc)
                continue

            if df.empty:
                continue

            latest = df.iloc[-1]
            latest_dt = latest["datetime"]
            ctx = self._per_stock[sym]

            # Positional safety: force-close N trading days before expiry at 15:15 IST
            if (
                self._active_underlying == sym
                and self._active_expiry is not None
                and now_ist.time() >= time(15, 15)
            ):
                days_before = max(0, int(getattr(self._s, "exit_days_before_expiry", 1)))
                force_exit_date = (
                    get_previous_trading_day(self._active_expiry, steps=days_before, auto_sync=False)
                    if days_before > 0
                    else self._active_expiry
                )
                if now_ist.date() >= force_exit_date:
                    reason = f"Expiry-{days_before} Day Exit" if days_before > 0 else "Expiry Day Exit"
                    self._exit_position(sym, reason, float(latest["close"]), now_ist)
                    ctx["last_dt"] = latest_dt
                    continue

            if ctx["last_dt"] is not None and latest_dt <= ctx["last_dt"]:
                continue
            ctx["last_dt"] = latest_dt

            candle = Candle(
                open=float(latest["open"]),
                high=float(latest["high"]),
                low=float(latest["low"]),
                close=float(latest["close"]),
                volume=int(latest["volume"]),
                timestamp=latest_dt.to_pydatetime(),
            )
            indicators = {
                "bull_trend": bool(latest["bull_trend"]),
                "bear_trend": bool(latest["bear_trend"]),
                "rsi": float(latest["rsi"]) if pd.notna(latest["rsi"]) else None,
                "upper_bb": float(latest["bb_upper"]) if pd.notna(latest["bb_upper"]) else None,
                "lower_bb": float(latest["bb_lower"]) if pd.notna(latest["bb_lower"]) else None,
                "r1": float(latest["r1"]) if pd.notna(latest["r1"]) else None,
                "s1": float(latest["s1"]) if pd.notna(latest["s1"]) else None,
            }
            signal = ctx["engine"].evaluate(candle, indicators)
            evaluated_count += 1

            trend_str = "BULL" if indicators["bull_trend"] else ("BEAR" if indicators["bear_trend"] else "FLAT")
            sig_str = (
                "CE_ENTRY" if signal.ce_entry else
                "PE_ENTRY" if signal.pe_entry else
                f"EXIT({signal.exit_reason})" if (signal.exit_ce or signal.exit_pe) else
                "NONE"
            )
            rsi_s = f"{indicators['rsi']:.2f}" if indicators["rsi"] is not None else "NA"
            r1_s = f"{indicators['r1']:.2f}" if indicators["r1"] is not None else "NA"
            s1_s = f"{indicators['s1']:.2f}" if indicators["s1"] is not None else "NA"
            ubb_s = f"{indicators['upper_bb']:.2f}" if indicators["upper_bb"] is not None else "NA"
            lbb_s = f"{indicators['lower_bb']:.2f}" if indicators["lower_bb"] is not None else "NA"
            signal_logger.info(
                "%s | bar=%s | close=%.2f | %s | RSI=%s | R1=%s S1=%s | BB=[%s,%s] | sig=%s",
                sym, latest_dt.strftime("%Y-%m-%d %H:%M"), candle.close,
                trend_str, rsi_s, r1_s, s1_s, lbb_s, ubb_s, sig_str,
            )

            if (signal.exit_ce or signal.exit_pe) and self._active_underlying == sym:
                self._exit_position(sym, signal.exit_reason, candle.close, candle.timestamp)
            elif signal.ce_entry or signal.pe_entry:
                open_count = 1 if self._active_underlying is not None else 0
                if open_count >= max_open:
                    logger.info(
                        "Skipping %s %s signal: max_open_positions=%d reached (holding %s).",
                        sym, "CE" if signal.ce_entry else "PE", max_open, self._active_underlying,
                    )
                    continue
                otype = "CE" if signal.ce_entry else "PE"
                self._enter_position(sym, otype, candle.close, candle.timestamp, indicators)

        logger.info(
            "Hourly poll cycle #%d completed (%d/%d stocks evaluated).",
            self._cycles_evaluated, evaluated_count, len(self._stocks),
        )

    def _should_morning_restart(self, now_ist: datetime, started_at: datetime, started_before_refresh: bool) -> bool:
        """Return True when the session has reached the 09:30 IST token-refresh boundary."""
        return (
            self._s.enforce_market_hours
            and (started_before_refresh or now_ist.date() > started_at.date())
            and now_ist.time() >= MORNING_REFRESH_TIME
        )

    def _standby_until_morning_refresh(self, started_at: datetime) -> None:
        """Sleep cleanly until the next 09:30 IST refresh boundary (avoids systemd restart loops)."""
        self._running = True
        while self._running:
            now_ist = datetime.now(tz=IST)
            if self._should_morning_restart(now_ist, started_at, started_before_refresh=False):
                logger.info(
                    "Reached %s IST morning token-refresh boundary (started at %s). "
                    "Exiting cleanly so systemd restarts with fresh credentials.",
                    MORNING_REFRESH_TIME.strftime("%H:%M"),
                    started_at.strftime("%Y-%m-%d %H:%M:%S"),
                )
                self.stop()
                return
            _time.sleep(30)

    def start(self) -> None:
        """Start the 1-hour HTTP polling trading session."""
        now_ist = datetime.now(tz=IST)
        started_at = now_ist
        if self._s.enforce_market_hours:
            if is_weekend(now_ist):
                nxt = get_next_trading_day(now_ist.date())
                msg = f"⏸️ **Stocks Strike Engine in Weekend Standby** — Next session: {nxt}"
                logger.info(msg)
                self._notify.info(msg)
                self._standby_until_morning_refresh(started_at)
                return
            if is_market_holiday(now_ist):
                hname = get_holiday_name(now_ist.date()) or "NSE Holiday"
                nxt = get_next_trading_day(now_ist.date())
                self._notify.market_holiday(hname, str(now_ist.date()), now_ist.strftime("%A"), str(nxt))
                self._standby_until_morning_refresh(started_at)
                return
            if now_ist.time() >= time(15, 30):
                logger.info(
                    "Market closed for today (started at %s >= 15:30 IST). "
                    "Entering standby until next %s IST refresh.",
                    started_at.strftime("%Y-%m-%d %H:%M:%S"),
                    MORNING_REFRESH_TIME.strftime("%H:%M"),
                )
                self._standby_until_morning_refresh(started_at)
                return

        self.resolve_stock_tokens()
        mode = "LIVE" if self._s.live_order_placement else "SIMULATION"
        logger.info("Starting Stocks Strike Engine (1H HTTP) in %s mode for %s.", mode, self._stocks)

        self._notify.morning_briefing(
            user_id=self._kite.profile().get("user_id", "UNKNOWN"),
            mode=mode,
            lot_size=max(1, self._s.lot_size),
            timeframe=self._s.candle_interval_minutes,
            entry_cutoff=self._s.entry_cutoff_time,
            eod_exit=self._s.eod_exit_time,
        )

        self._running = True
        fired_today: set[time] = set()
        started_before_refresh = started_at.time() < MORNING_REFRESH_TIME

        while self._running:
            now_ist = datetime.now(tz=IST)
            if self._should_morning_restart(now_ist, started_at, started_before_refresh):
                logger.info(
                    "Reached %s IST morning token-refresh boundary (started at %s). "
                    "Exiting cleanly so systemd restarts with fresh credentials.",
                    MORNING_REFRESH_TIME.strftime("%H:%M"),
                    started_at.strftime("%Y-%m-%d %H:%M:%S"),
                )
                self.stop()
                return

            if self._s.enforce_market_hours and now_ist.time() >= time(15, 30):
                self._send_open_position_mtm(context="EOD Carry-Forward")
                self._notify.eod_summary(
                    date_str=str(now_ist.date()),
                    signals_evaluated=self._cycles_evaluated,
                    trades_taken_str=", ".join(self._trades_today_log) or "0 trades today",
                    day_range_str="Multi-Stock Portfolio",
                )
                logger.info(
                    "Market closed (15:30 IST). Entering standby until next %s IST refresh.",
                    MORNING_REFRESH_TIME.strftime("%H:%M"),
                )
                self._standby_until_morning_refresh(started_at)
                return

            due_polls = [
                poll_t for poll_t in HOURLY_POLL_TIMES
                if poll_t not in fired_today and now_ist.time() >= poll_t
            ]
            if due_polls:
                fired_today.update(due_polls)
                self.evaluate_all_stocks(now_ist)

            _time.sleep(5)

    def run(self) -> None:
        """Alias for start() to match main.py lifecycle."""
        self.start()

    def stop(self) -> None:
        self._running = False
        logging.getLogger().removeHandler(self._error_log_handler)
        self._notify.flush(timeout=3.0)
        self._notify.stop(timeout=1.0)

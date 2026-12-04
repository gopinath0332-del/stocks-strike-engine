"""
scripts/run_stock_backtest.py
=============================
Backtests the exact NIFTY_OPTIONS_BUY_V9 strategy (5-minute candles, Supertrend(10,3),
RSI(14) >70/<30, BB(20,2), Traditional Pivots R1/S1, 1 trade/day, 14:45 cutoff,
15:20 EOD exit, 0.65-Delta strike selection) across liquid NSE F&O stocks.

Initial Capital: ₹100,000
Rates each stock on profitability, risk-adjusted return, win rate, trade frequency,
and 1-lot capital affordability for a ₹100,000 options-buying portfolio.
"""

from __future__ import annotations

import calendar
import os
import sys
from datetime import date, datetime, time, timedelta
from typing import Any

import numpy as np
import pandas as pd

try:
    import zoneinfo
    IST = zoneinfo.ZoneInfo("Asia/Kolkata")
except Exception:
    import pytz
    IST = pytz.timezone("Asia/Kolkata")

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from config.settings import get_settings
from src.greeks import DEFAULT_RISK_FREE_RATE, bs_delta, bs_price
from src.indicators import apply_all
from src.position_sizer import PositionSizer
from src.signal_engine import SignalEngine

DATA_DIR = os.path.join(os.path.dirname(__file__), "..", "data")
STOCKS_DIR = os.path.join(DATA_DIR, "stocks")


def last_tuesday_of_month(year: int, month: int) -> date:
    """Return the last Tuesday of (year, month) — NSE 2026 monthly F&O expiry."""
    _, num_days = calendar.monthrange(year, month)
    for d in range(num_days, 0, -1):
        dt = date(year, month, d)
        if dt.weekday() == 1:  # Tuesday
            return dt
    return date(year, month, num_days)


def get_monthly_expiry(d: date, roll_if_today: bool = True) -> date:
    """Nearest monthly F&O expiry; rolls to next month if d >= this month's expiry."""
    exp = last_tuesday_of_month(d.year, d.month)
    if d > exp or (d == exp and roll_if_today):
        ny, nm = (d.year + 1, 1) if d.month == 12 else (d.year, d.month + 1)
        exp = last_tuesday_of_month(ny, nm)
    return exp


def time_to_expiry_years(dt: datetime, expiry_d: date) -> float:
    """Time to expiry (15:30 IST on expiry_d) in years, floored at 1 minute."""
    expiry_dt = datetime.combine(expiry_d, time(15, 30))
    naive_dt = dt.replace(tzinfo=None)
    secs = max(60.0, (expiry_dt - naive_dt).total_seconds())
    return secs / (365.25 * 24.0 * 3600.0)


def estimate_annual_vol(df: pd.DataFrame) -> float:
    """Estimate annualized realized volatility from daily closes (floored at 18%)."""
    daily_close = df.groupby("date")["close"].last()
    rets = np.log(daily_close / daily_close.shift(1)).dropna()
    if len(rets) < 10:
        return 0.25
    vol = float(rets.std() * np.sqrt(252))
    return float(np.clip(vol, 0.18, 0.65))


def nearest_stock_strike(value: float, step: float) -> float:
    """Round value to nearest strike step."""
    if step <= 0:
        return round(value, 2)
    return round(round(value / step) * step, 2)


def select_stock_strike(
    spot: float,
    step: float,
    T: float,
    is_call: bool,
    iv: float,
    target_delta: float = 0.65,
) -> tuple[float, float, float]:
    """Select strike whose |bs_delta| is closest to target_delta."""
    atm = nearest_stock_strike(spot, step)
    num_steps = max(10, int((spot * 0.15) / max(step, 1.0)))
    candidates = [round(atm + i * step, 2) for i in range(-num_steps, num_steps + 1) if atm + i * step > 0]
    r = DEFAULT_RISK_FREE_RATE

    best_strike = atm
    best_diff = float("inf")
    best_prem = 0.0
    best_delta = 0.5

    for k in candidates:
        prem = bs_price(spot, k, T, r, iv, is_call)
        d = abs(bs_delta(spot, k, T, r, iv, is_call))
        diff = abs(d - target_delta)
        if diff < best_diff:
            best_diff = diff
            best_strike = k
            best_prem = prem
            best_delta = d

    return best_strike, max(0.05, best_prem), best_delta


def backtest_single_stock(
    symbol: str,
    lot_size: int,
    strike_step: float,
    csv_path: str,
    cfg: Any,
    initial_capital: float = 100000.0,
    alloc_pct: float = 0.35,
    max_lots: int = 10,
    start_date: date = date(2026, 1, 1),
) -> tuple[dict[str, Any], pd.DataFrame]:
    """Run full V9 strategy backtest on a single stock."""
    df = pd.read_csv(csv_path)
    df["datetime"] = pd.to_datetime(df["date"])
    df["date"] = df["datetime"].dt.date

    iv = estimate_annual_vol(df)

    df = apply_all(
        df,
        st_atr_period=cfg.st_atr_period,
        st_factor=cfg.st_factor,
        st_buffer_points=cfg.st_buffer_points,
        rsi_length=cfg.rsi_length,
        bb_length=cfg.bb_length,
        bb_mult=cfg.bb_mult,
    )

    eval_df = df[df["date"] >= start_date].copy().reset_index(drop=True)
    if eval_df.empty:
        return {}, pd.DataFrame()

    trading_dates = sorted(eval_df["date"].unique())
    days_before = max(0, int(getattr(cfg, "exit_days_before_expiry", 1)))

    def _force_exit_date(exp_d: date) -> date:
        if days_before <= 0:
            return exp_d
        prev_dates = [d for d in trading_dates if d < exp_d]
        if len(prev_dates) >= days_before:
            return prev_dates[-days_before]
        return exp_d - timedelta(days=days_before)

    def _pick_expiry(d: date) -> date:
        exp_d = get_monthly_expiry(d, roll_if_today=True)
        if days_before > 0 and d >= _force_exit_date(exp_d):
            exp_d = get_monthly_expiry(exp_d + timedelta(days=1), roll_if_today=True)
        return exp_d

    positional = getattr(cfg, "positional", True)
    engine = SignalEngine(
        entry_cutoff=time(*cfg.entry_cutoff_hhmm),
        eod_exit=time(*cfg.eod_exit_hhmm),
        skip_first_candle=getattr(cfg, "skip_first_candle", True),
        positional=positional,
    )

    class MockCandle:
        def __init__(self, row: pd.Series) -> None:
            self.open = row["open"]
            self.high = row["high"]
            self.low = row["low"]
            self.close = row["close"]
            self.volume = row["volume"]
            self.timestamp = row["datetime"].replace(tzinfo=IST)

    spot_trades: list[dict[str, Any]] = []
    current_trade: dict[str, Any] | None = None

    for idx, row in eval_df.iterrows():
        candle = MockCandle(row)
        candle_time = candle.timestamp.astimezone(IST).time()
        candle_date = candle.timestamp.astimezone(IST).date()

        # Positional safety: force-close N trading days before expiry at 15:15 IST
        if (
            positional
            and current_trade is not None
            and candle_date >= current_trade["force_exit_date"]
            and candle_time >= time(15, 15)
        ):
            current_trade["exit_time"] = row["datetime"]
            current_trade["exit_date"] = candle_date
            current_trade["exit_spot"] = float(row["close"])
            current_trade["exit_reason"] = f"Expiry-{days_before} Day Exit" if days_before > 0 else "Expiry Day Exit"
            current_trade["holding_bars"] = idx - current_trade["entry_bar_idx"]
            current_trade["nights_held"] = (candle_date - current_trade["date"]).days
            spot_trades.append(current_trade)
            engine.on_exit_filled()
            current_trade = None
            continue

        indicators = {
            "bull_trend": bool(row["bull_trend"]),
            "bear_trend": bool(row["bear_trend"]),
            "rsi": float(row["rsi"]) if pd.notna(row["rsi"]) else None,
            "upper_bb": float(row["bb_upper"]) if pd.notna(row["bb_upper"]) else None,
            "lower_bb": float(row["bb_lower"]) if pd.notna(row["bb_lower"]) else None,
            "r1": float(row["r1"]) if pd.notna(row["r1"]) else None,
            "s1": float(row["s1"]) if pd.notna(row["s1"]) else None,
        }
        signal = engine.evaluate(candle, indicators)

        if (signal.exit_ce or signal.exit_pe) and current_trade is not None:
            current_trade["exit_time"] = row["datetime"]
            current_trade["exit_date"] = candle_date
            current_trade["exit_spot"] = float(row["close"])
            current_trade["exit_reason"] = signal.exit_reason
            current_trade["holding_bars"] = idx - current_trade["entry_bar_idx"]
            current_trade["nights_held"] = (candle_date - current_trade["date"]).days
            spot_trades.append(current_trade)
            engine.on_exit_filled()
            current_trade = None

        elif signal.ce_entry and current_trade is None:
            exp_d = _pick_expiry(candle_date)
            current_trade = {
                "symbol": symbol,
                "date": candle_date,
                "expiry": exp_d,
                "force_exit_date": _force_exit_date(exp_d),
                "option_type": "CE",
                "entry_time": row["datetime"],
                "entry_spot": float(row["close"]),
                "entry_bar_idx": idx,
                "rsi": round(float(row["rsi"]), 1) if pd.notna(row["rsi"]) else 0.0,
            }
            engine.on_entry_filled("CE")

        elif signal.pe_entry and current_trade is None:
            exp_d = _pick_expiry(candle_date)
            current_trade = {
                "symbol": symbol,
                "date": candle_date,
                "expiry": exp_d,
                "force_exit_date": _force_exit_date(exp_d),
                "option_type": "PE",
                "entry_time": row["datetime"],
                "entry_spot": float(row["close"]),
                "entry_bar_idx": idx,
                "rsi": round(float(row["rsi"]), 1) if pd.notna(row["rsi"]) else 0.0,
            }
            engine.on_entry_filled("PE")

    if not spot_trades:
        return {
            "symbol": symbol,
            "lot_size": lot_size,
            "strike_step": strike_step,
            "iv_pct": round(iv * 100, 1),
            "total_trades": 0,
        }, pd.DataFrame()

    sizer = PositionSizer(units_per_lot=lot_size)
    r = DEFAULT_RISK_FREE_RATE

    fixed_equity = initial_capital
    peak_fixed = initial_capital
    max_fixed_dd_inr = 0.0

    dyn_equity = initial_capital
    peak_dyn = initial_capital
    max_dyn_dd_inr = 0.0

    records: list[dict[str, Any]] = []
    for tr in spot_trades:
        is_call = tr["option_type"] == "CE"
        entry_dt = tr["entry_time"]
        exit_dt = tr["exit_time"]
        entry_spot = tr["entry_spot"]
        exit_spot = tr["exit_spot"]
        exp_d = tr.get("expiry") or get_monthly_expiry(tr["date"], roll_if_today=True)

        T_entry = time_to_expiry_years(entry_dt, exp_d)
        T_exit = time_to_expiry_years(exit_dt, exp_d)

        strike, entry_prem, entry_delta = select_stock_strike(
            entry_spot, strike_step, T_entry, is_call, iv, target_delta=cfg.target_delta
        )
        exit_prem = max(0.05, bs_price(exit_spot, strike, T_exit, r, iv, is_call))
        opt_pts = exit_prem - entry_prem

        # Realistic round-trip slippage: 0.5% of entry premium (min ₹0.20/share)
        slip_per_share = max(0.20, entry_prem * 0.005)
        lot_cost = entry_prem * lot_size

        # Fixed 1-lot
        f_gross = opt_pts * lot_size
        f_chg = sizer.calculate_options_charges(entry_prem * lot_size, exit_prem * lot_size)["total"]
        f_slip = slip_per_share * lot_size
        f_net = round(f_gross - f_chg - f_slip, 2)

        fixed_equity += f_net
        peak_fixed = max(peak_fixed, fixed_equity)
        max_fixed_dd_inr = max(max_fixed_dd_inr, peak_fixed - fixed_equity)

        # Dynamic compounding (min 1 lot, capped by max_lots)
        lots = int((dyn_equity * alloc_pct) // lot_cost) if lot_cost > 0 else 1
        lots = max(1, min(max_lots, lots))
        qty = lots * lot_size

        d_gross = opt_pts * qty
        d_chg = sizer.calculate_options_charges(entry_prem * qty, exit_prem * qty)["total"]
        d_slip = slip_per_share * qty
        d_net = round(d_gross - d_chg - d_slip, 2)

        dyn_equity += d_net
        peak_dyn = max(peak_dyn, dyn_equity)
        max_dyn_dd_inr = max(max_dyn_dd_inr, peak_dyn - dyn_equity)

        records.append({
            "symbol": symbol,
            "date": str(tr["date"]),
            "option_type": tr["option_type"],
            "strike": strike,
            "expiry": str(exp_d),
            "entry_time": tr["entry_time"],
            "exit_time": exit_dt,
            "entry_spot": round(entry_spot, 2),
            "exit_spot": round(exit_spot, 2),
            "entry_prem": round(entry_prem, 2),
            "exit_prem": round(exit_prem, 2),
            "opt_points": round(opt_pts, 2),
            "entry_delta": round(entry_delta, 3),
            "lot_size": lot_size,
            "lot_cost": round(lot_cost, 2),
            "fixed_pnl": f_net,
            "pnl": f_net,
            "dyn_lots": lots,
            "dyn_pnl": d_net,
            "dyn_equity": round(dyn_equity, 2),
            "holding_bars": int(tr.get("holding_bars", 1)),
            "nights_held": tr.get("nights_held", 0),
            "rsi": tr.get("rsi", 0.0),
            "exit_reason": tr["exit_reason"],
        })

    tdf = pd.DataFrame(records)
    total_trades = len(tdf)
    ce_trades = int((tdf["option_type"] == "CE").sum())
    pe_trades = int((tdf["option_type"] == "PE").sum())
    wins = int((tdf["fixed_pnl"] > 0).sum())
    win_rate = (wins / total_trades) * 100.0

    fixed_net_pnl = float(tdf["fixed_pnl"].sum())
    dyn_net_pnl = float(tdf["dyn_pnl"].sum())
    gross_profit = float(tdf[tdf["fixed_pnl"] > 0]["fixed_pnl"].sum())
    gross_loss = float(abs(tdf[tdf["fixed_pnl"] < 0]["fixed_pnl"].sum()))
    profit_factor = round(gross_profit / gross_loss, 2) if gross_loss > 0 else (9.99 if gross_profit > 0 else 0.0)

    avg_lot_cost = float(tdf["lot_cost"].mean())
    fixed_roi_pct = (fixed_net_pnl / initial_capital) * 100.0
    dyn_roi_pct = (dyn_net_pnl / initial_capital) * 100.0
    max_fixed_dd_pct = (max_fixed_dd_inr / initial_capital) * 100.0
    calmar = round(fixed_net_pnl / max_fixed_dd_inr, 2) if max_fixed_dd_inr > 0 else (9.99 if fixed_net_pnl > 0 else 0.0)

    # Monthly consistency
    tdf["month"] = pd.to_datetime(tdf["date"]).dt.to_period("M")
    m_pnl = tdf.groupby("month")["fixed_pnl"].sum()
    pos_months_pct = float((m_pnl > 0).mean() * 100.0) if len(m_pnl) > 0 else 0.0

    # Composite Suitability Score (0 - 100) for ₹100,000 Options Buying Portfolio
    # 1. Profit Factor (25 pts): PF 1.0 -> 0, PF >= 2.5 -> 25
    s_pf = float(np.clip((profit_factor - 1.0) / 1.5, 0.0, 1.0) * 25.0)
    # 2. Risk-Adjusted Return / Calmar (25 pts): Calmar 0 -> 0, Calmar >= 3.0 -> 25
    s_calmar = float(np.clip(calmar / 3.0, 0.0, 1.0) * 25.0)
    # 3. Net ROI % on ₹1L (20 pts): 0% -> 0, >= 60% -> 20
    s_roi = float(np.clip(fixed_roi_pct / 60.0, 0.0, 1.0) * 20.0)
    # 4. Consistency: Win Rate + Positive Months (15 pts)
    s_wr = float(np.clip((win_rate - 30.0) / 30.0, 0.0, 1.0) * 7.5)
    s_mo = float(np.clip(pos_months_pct / 100.0, 0.0, 1.0) * 7.5)
    # 5. Trade Sample & ₹1L Portfolio Affordability (15 pts)
    s_trades = float(np.clip(total_trades / 35.0, 0.0, 1.0) * 7.5)
    # Ideal 1-lot cost <= ₹25,000 for 5-stock ₹1L portfolio; penalize if > ₹50,000
    if avg_lot_cost <= 25000:
        s_afford = 7.5
    elif avg_lot_cost <= 50000:
        s_afford = 7.5 * (1.0 - (avg_lot_cost - 25000) / 25000)
    else:
        s_afford = 0.0

    score = round(s_pf + s_calmar + s_roi + s_wr + s_mo + s_trades + s_afford, 1)
    if fixed_net_pnl <= 0:
        score = round(min(score, 29.9), 1)

    if score >= 75:
        rating = "A+"
    elif score >= 60:
        rating = "A"
    elif score >= 45:
        rating = "B"
    elif score >= 30:
        rating = "C"
    else:
        rating = "D"

    summary = {
        "symbol": symbol,
        "rating": rating,
        "score": score,
        "lot_size": lot_size,
        "strike_step": strike_step,
        "iv_pct": round(iv * 100, 1),
        "avg_1lot_cost": round(avg_lot_cost, 0),
        "affordable_100k": avg_lot_cost <= 35000,
        "total_trades": total_trades,
        "ce_trades": ce_trades,
        "pe_trades": pe_trades,
        "win_rate_pct": round(win_rate, 1),
        "profit_factor": profit_factor,
        "fixed_net_pnl": round(fixed_net_pnl, 2),
        "fixed_roi_pct": round(fixed_roi_pct, 1),
        "dyn_net_pnl": round(dyn_net_pnl, 2),
        "dyn_roi_pct": round(dyn_roi_pct, 1),
        "max_dd_inr": round(max_fixed_dd_inr, 2),
        "max_dd_pct": round(max_fixed_dd_pct, 1),
        "calmar": calmar,
        "pos_months_pct": round(pos_months_pct, 1),
        "avg_nights": round(float(tdf["nights_held"].mean()), 1),
    }
    return summary, tdf


def main() -> None:
    cfg = get_settings()
    univ_path = os.path.join(DATA_DIR, "fo_stocks_universe.csv")
    if not os.path.exists(univ_path):
        print("Universe file missing. Run scripts/fetch_stock_universe.py first.")
        return

    univ = pd.read_csv(univ_path)
    summaries: list[dict[str, Any]] = []
    all_trades: list[pd.DataFrame] = []

    interval_str = f"{cfg.candle_interval_minutes}minute"
    mode_label = "POSITIONAL" if getattr(cfg, "positional", True) else "INTRADAY"

    for _, row in univ.iterrows():
        sym = row["symbol"]
        csv_path = os.path.join(STOCKS_DIR, f"{sym}_{interval_str}.csv")
        if not os.path.exists(csv_path):
            continue
        summary, tdf = backtest_single_stock(
            symbol=sym,
            lot_size=int(row["lot_size"]),
            strike_step=float(row["strike_step"]),
            csv_path=csv_path,
            cfg=cfg,
            initial_capital=cfg.sizing_initial_capital,
            alloc_pct=cfg.sizing_alloc_pct,
            max_lots=cfg.sizing_max_lots,
        )
        if summary:
            summaries.append(summary)
        if not tdf.empty:
            all_trades.append(tdf)

    res_df = pd.DataFrame(summaries).sort_values(["score", "fixed_net_pnl"], ascending=[False, False]).reset_index(drop=True)
    res_df.insert(0, "rank", range(1, len(res_df) + 1))

    out_ratings = os.path.join(DATA_DIR, "stock_backtest_ratings.csv")
    res_df.to_csv(out_ratings, index=False)

    if all_trades:
        trades_df = pd.concat(all_trades, ignore_index=True)
        trades_csv = os.path.join(DATA_DIR, "stock_backtest_trades.csv")
        trades_df.to_csv(trades_csv, index=False)
        from scripts.generate_html_report import generate_report
        out_html = os.path.join(DATA_DIR, "stock_backtest_report.html")
        generate_report(
            csv_path=trades_csv,
            html_path=out_html,
            timeframe_label=f"{interval_str} ({mode_label})",
        )
        print(f"Saved HTML report to: {out_html}")

    print("\n" + "=" * 126)
    print(f"  STOCK OPTIONS BUYING BACKTEST RATINGS ({cfg.strategy_name} | {mode_label} {interval_str} | Initial Capital: ₹{cfg.sizing_initial_capital:,.0f})")
    print("=" * 126)
    cols = [
        "rank", "symbol", "rating", "score", "lot_size", "avg_1lot_cost", "total_trades",
        "avg_nights", "win_rate_pct", "profit_factor", "fixed_net_pnl", "fixed_roi_pct", "max_dd_inr", "calmar", "pos_months_pct"
    ]
    print(res_df[cols].to_string(index=False))
    print("=" * 126)
    print(f"\nSaved full ratings to: {out_ratings}")


if __name__ == "__main__":
    main()

"""
scripts/compare_strike_modes.py
===============================
Compares DELTA (0.65) vs PREMIUM (1% of underlying spot) strike selection
on the configured 5-stock 1-hour Positional portfolio (MaxPos=2, SL=None, ₹100,000).
"""

from __future__ import annotations

import os
import sys
from datetime import time
from typing import Any

import pandas as pd

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from config.settings import get_settings
from scripts.compare_positional_timeframes import resample_intraday
from scripts.run_stock_backtest import (
    DATA_DIR,
    STOCKS_DIR,
    estimate_annual_vol,
    get_monthly_expiry,
    nearest_stock_strike,
    select_stock_strike,
    time_to_expiry_years,
)
from src.greeks import DEFAULT_RISK_FREE_RATE, bs_delta, bs_price
from src.indicators import apply_all
from src.position_sizer import PositionSizer
from src.signal_engine import SignalEngine


def select_strike_by_1pct_prem(
    spot: float,
    step: float,
    T: float,
    is_call: bool,
    iv: float,
) -> tuple[float, float, float]:
    """Select strike whose BS premium is closest to 1% of underlying spot."""
    atm = nearest_stock_strike(spot, step)
    num_steps = max(12, int((spot * 0.25) / max(step, 1.0)))
    candidates = [round(atm + i * step, 2) for i in range(-num_steps, num_steps + 1) if atm + i * step > 0]
    r = DEFAULT_RISK_FREE_RATE
    target_prem = spot * 0.01

    best_strike = atm
    best_diff = float("inf")
    best_prem = 0.0
    best_delta = 0.5

    for k in candidates:
        prem = bs_price(spot, k, T, r, iv, is_call)
        diff = abs(prem - target_prem)
        if diff < best_diff:
            best_diff = diff
            best_strike = k
            best_prem = prem
            best_delta = abs(bs_delta(spot, k, T, r, iv, is_call))

    return best_strike, max(0.05, best_prem), best_delta


def simulate_portfolio(mode: str, cfg: Any, univ_map: dict[str, Any]) -> tuple[dict[str, Any], pd.DataFrame]:
    """Run 5-stock 1H positional portfolio with given strike selection mode."""
    all_trades: list[dict[str, Any]] = []
    r = DEFAULT_RISK_FREE_RATE

    for sym in cfg.stocks:
        meta = univ_map[sym]
        lot_size = int(meta["lot_size"])
        step = float(meta["strike_step"])

        df = resample_intraday(os.path.join(STOCKS_DIR, f"{sym}_15minute.csv"), cfg.candle_interval_minutes)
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
        eval_df = df[df["date"] >= pd.Timestamp("2026-01-01").date()].copy().reset_index(drop=True)

        engine = SignalEngine(
            entry_cutoff=time(*cfg.entry_cutoff_hhmm),
            eod_exit=time(*cfg.eod_exit_hhmm),
            skip_first_candle=cfg.skip_first_candle,
            positional=cfg.positional,
        )
        sizer = PositionSizer(units_per_lot=lot_size)
        cur = None

        class MC:
            def __init__(self, row: pd.Series) -> None:
                self.open, self.high, self.low, self.close, self.volume = (
                    row["open"], row["high"], row["low"], row["close"], row["volume"]
                )
                self.timestamp = (
                    row["datetime"].tz_localize("Asia/Kolkata")
                    if row["datetime"].tzinfo is None
                    else row["datetime"]
                )

        for idx, row in eval_df.iterrows():
            c = MC(row)
            ct = c.timestamp.time()
            cd = c.timestamp.date()

            if cur is not None and cd >= cur["expiry"] and ct >= time(15, 15):
                T_exit = time_to_expiry_years(row["datetime"], cur["expiry"])
                exit_prem = max(0.05, bs_price(float(row["close"]), cur["strike"], T_exit, r, iv, cur["option_type"] == "CE"))
                gross = (exit_prem - cur["entry_prem"]) * lot_size
                chg = sizer.calculate_options_charges(cur["entry_prem"] * lot_size, exit_prem * lot_size)["total"]
                slip = max(0.20, cur["entry_prem"] * 0.005) * lot_size
                cur["exit_time"] = row["datetime"]
                cur["exit_prem"] = exit_prem
                cur["fixed_pnl"] = round(gross - chg - slip, 2)
                cur["nights_held"] = (cd - cur["date"]).days
                all_trades.append(cur)
                engine.on_exit_filled()
                cur = None
                continue

            ind = {
                "bull_trend": bool(row["bull_trend"]),
                "bear_trend": bool(row["bear_trend"]),
                "rsi": float(row["rsi"]) if pd.notna(row["rsi"]) else None,
                "upper_bb": float(row["bb_upper"]) if pd.notna(row["bb_upper"]) else None,
                "lower_bb": float(row["bb_lower"]) if pd.notna(row["bb_lower"]) else None,
                "r1": float(row["r1"]) if pd.notna(row["r1"]) else None,
                "s1": float(row["s1"]) if pd.notna(row["s1"]) else None,
            }
            sig = engine.evaluate(c, ind)

            if (sig.exit_ce or sig.exit_pe) and cur is not None:
                T_exit = time_to_expiry_years(row["datetime"], cur["expiry"])
                exit_prem = max(0.05, bs_price(float(row["close"]), cur["strike"], T_exit, r, iv, cur["option_type"] == "CE"))
                gross = (exit_prem - cur["entry_prem"]) * lot_size
                chg = sizer.calculate_options_charges(cur["entry_prem"] * lot_size, exit_prem * lot_size)["total"]
                slip = max(0.20, cur["entry_prem"] * 0.005) * lot_size
                cur["exit_time"] = row["datetime"]
                cur["exit_prem"] = exit_prem
                cur["fixed_pnl"] = round(gross - chg - slip, 2)
                cur["nights_held"] = (cd - cur["date"]).days
                all_trades.append(cur)
                engine.on_exit_filled()
                cur = None
            elif (sig.ce_entry or sig.pe_entry) and cur is None:
                otype = "CE" if sig.ce_entry else "PE"
                exp_d = get_monthly_expiry(cd, True)
                T_e = time_to_expiry_years(row["datetime"], exp_d)
                spot = float(row["close"])
                if mode == "PREMIUM":
                    k, ep, d = select_strike_by_1pct_prem(spot, step, T_e, otype == "CE", iv)
                else:
                    k, ep, d = select_stock_strike(spot, step, T_e, otype == "CE", iv, cfg.target_delta)
                cur = {
                    "symbol": sym,
                    "date": cd,
                    "option_type": otype,
                    "strike": k,
                    "expiry": exp_d,
                    "entry_time": row["datetime"],
                    "entry_spot": spot,
                    "entry_prem": ep,
                    "entry_delta": d,
                    "lot_size": lot_size,
                    "lot_cost": ep * lot_size,
                }
                engine.on_entry_filled(otype)

    cdf = pd.DataFrame(all_trades).sort_values("entry_time").reset_index(drop=True)
    initial_capital = float(cfg.sizing_initial_capital)
    max_open = int(getattr(cfg, "max_open_positions", 2))
    cash = initial_capital
    open_t: list[pd.Series] = []
    taken: list[pd.Series] = []

    for _, row in cdf.iterrows():
        still = []
        for ot in open_t:
            if ot["exit_time"] <= row["entry_time"]:
                cash += float(ot["lot_cost"]) + float(ot["fixed_pnl"])
            else:
                still.append(ot)
        open_t = still
        if len(open_t) < max_open and cash >= float(row["lot_cost"]):
            cash -= float(row["lot_cost"])
            open_t.append(row)
            taken.append(row)

    tdf = pd.DataFrame(taken).reset_index(drop=True)
    eq = initial_capital + tdf["fixed_pnl"].cumsum()
    pk = eq.cummax()
    dd_series = eq - pk
    dd_inr = float(abs(dd_series.min()))
    dd_pct = float(abs((dd_series / pk * 100.0).min()))
    net = float(tdf["fixed_pnl"].sum())
    gp = float(tdf[tdf["fixed_pnl"] > 0]["fixed_pnl"].sum())
    gl = float(abs(tdf[tdf["fixed_pnl"] < 0]["fixed_pnl"].sum()))
    pf = round(gp / gl, 2) if gl > 0 else 9.99

    summary = {
        "mode": mode,
        "trades_taken": len(tdf),
        "total_signals": len(cdf),
        "avg_delta": round(float(tdf["entry_delta"].mean()), 2),
        "avg_1lot_cost": round(float(tdf["lot_cost"].mean()), 0),
        "win_rate_pct": round(float((tdf["fixed_pnl"] > 0).mean() * 100), 1),
        "profit_factor": pf,
        "net_pnl": round(net, 2),
        "final_equity": round(initial_capital + net, 2),
        "roi_pct": round((net / initial_capital) * 100, 1),
        "max_dd_inr": round(dd_inr, 2),
        "max_dd_pct": round(dd_pct, 1),
        "calmar": round(net / dd_inr, 2) if dd_inr > 0 else 9.99,
    }
    return summary, tdf


def main() -> None:
    cfg = get_settings()
    univ_map = pd.read_csv(os.path.join(DATA_DIR, "fo_stocks_universe.csv")).set_index("symbol").to_dict("index")

    rows = []
    per_stock_frames = []
    for mode in ("DELTA", "PREMIUM"):
        s, tdf = simulate_portfolio(mode, cfg, univ_map)
        rows.append(s)
        ps = tdf.groupby("symbol").agg(
            trades=("fixed_pnl", "count"),
            avg_delta=("entry_delta", "mean"),
            avg_cost=("lot_cost", "mean"),
            win_rate=("fixed_pnl", lambda x: round((x > 0).mean() * 100, 1)),
            net_pnl=("fixed_pnl", "sum"),
        ).reset_index()
        ps.insert(0, "mode", mode)
        per_stock_frames.append(ps)

    print("\n" + "=" * 115)
    print("  STRIKE SELECTION COMPARISON: DELTA (0.65) vs 1% PREMIUM (LT, DIVISLAB, MARUTI, RELIANCE, ICICIBANK | 1H Positional | MaxPos=2)")
    print("=" * 115)
    print(pd.DataFrame(rows).to_string(index=False))
    print("\n" + "=" * 115)
    print("  PER-STOCK BREAKDOWN BY STRIKE MODE")
    print("=" * 115)
    print(pd.concat(per_stock_frames, ignore_index=True).to_string(index=False))


if __name__ == "__main__":
    main()

"""
scripts/run_5yr_stock_backtest.py
==================================
Downloads 5 years (2021-12-01 to 2026-12-03) of 60-minute candles for the
top 40 liquid NSE F&O stocks and runs the Positional 1H V9 backtest
(Delta = 0.50, SL = None, Initial Capital = ₹100,000) from 2022-01-01 onwards.
"""

from __future__ import annotations

import logging
import os
import sys
import time
from datetime import date, datetime, timedelta
from typing import Any

import pandas as pd
from dotenv import dotenv_values

try:
    import zoneinfo
    IST = zoneinfo.ZoneInfo("Asia/Kolkata")
except Exception:
    import pytz
    IST = pytz.timezone("Asia/Kolkata")

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from config.settings import get_settings, resolve_env_file
from scripts.run_stock_backtest import DATA_DIR, backtest_single_stock
from src.kite_auth import build_authenticated_kite

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s]: %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger("run_5yr_stock_backtest")

STOCKS_5YR_DIR = os.path.join(DATA_DIR, "stocks_5yr")


def fetch_5yr_60m(kite: Any, symbol: str, token: int, start_date: date, end_date: date) -> str:
    """Download 5 years of 60-minute candles in 180-day chunks if not cached."""
    os.makedirs(STOCKS_5YR_DIR, exist_ok=True)
    out_file = os.path.join(STOCKS_5YR_DIR, f"{symbol}_60minute.csv")
    if os.path.exists(out_file):
        df = pd.read_csv(out_file)
        if len(df) > 2000:
            return out_file

    all_records = []
    cur = start_date
    while cur <= end_date:
        chunk_end = min(cur + timedelta(days=180), end_date)
        dt_from = datetime.combine(cur, datetime.min.time().replace(hour=9, minute=15), tzinfo=IST)
        dt_to = datetime.combine(chunk_end, datetime.min.time().replace(hour=15, minute=30), tzinfo=IST)
        try:
            recs = kite.historical_data(
                instrument_token=token,
                from_date=dt_from,
                to_date=dt_to,
                interval="60minute",
                continuous=False,
                oi=False,
            )
            if recs:
                all_records.extend(recs)
            time.sleep(0.35)
        except Exception as exc:
            logger.warning("Error fetching %s (%s to %s): %s", symbol, cur, chunk_end, exc)
            time.sleep(0.5)
        cur = chunk_end + timedelta(days=1)

    if not all_records:
        return ""

    df = pd.DataFrame(all_records)
    df["date"] = pd.to_datetime(df["date"])
    df = df.drop_duplicates(subset=["date"]).sort_values("date").reset_index(drop=True)
    df.to_csv(out_file, index=False)
    return out_file


def main() -> None:
    cfg = get_settings()
    env_vals = dotenv_values(resolve_env_file())
    kite = build_authenticated_kite(env_vals["KITE_API_KEY"], env_vals["KITE_ACCESS_TOKEN"])

    univ = pd.read_csv(os.path.join(DATA_DIR, "fo_stocks_universe.csv")).head(40)
    s_date = date(2021, 12, 1)
    e_date = datetime.now(tz=IST).date()

    logger.info("Fetching 5-year 60-minute data for top %d stocks (%s to %s)...", len(univ), s_date, e_date)
    summaries: list[dict[str, Any]] = []
    all_trades: list[pd.DataFrame] = []

    for idx, row in univ.iterrows():
        sym = row["symbol"]
        tok = int(row["nse_token"])
        csv_path = fetch_5yr_60m(kite, sym, tok, s_date, e_date)
        if not csv_path:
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
            start_date=date(2022, 1, 1),
        )
        if summary and summary.get("total_trades", 0) > 0:
            # Add positive years count
            tdf["year"] = pd.to_datetime(tdf["date"]).dt.year
            yr_pnl = tdf.groupby("year")["fixed_pnl"].sum()
            summary["pos_years"] = f"{int((yr_pnl > 0).sum())}/{len(yr_pnl)}"
            summaries.append(summary)
            all_trades.append(tdf)
            logger.info(
                "[%02d/%02d] %-12s | Trades=%3d | WR=%4.1f%% | PF=%4.2f | 5Y P&L=₹%+10,.0f | PosYrs=%s",
                idx + 1, len(univ), sym, summary["total_trades"], summary["win_rate_pct"],
                summary["profit_factor"], summary["fixed_net_pnl"], summary["pos_years"],
            )

    res_df = pd.DataFrame(summaries).sort_values(["score", "fixed_net_pnl"], ascending=[False, False]).reset_index(drop=True)
    res_df.insert(0, "rank", range(1, len(res_df) + 1))

    out_ratings = os.path.join(DATA_DIR, "stock_backtest_ratings_5yr.csv")
    res_df.to_csv(out_ratings, index=False)
    if all_trades:
        trades_5yr_csv = os.path.join(DATA_DIR, "stock_backtest_trades_5yr.csv")
        pd.concat(all_trades, ignore_index=True).to_csv(trades_5yr_csv, index=False)
        from scripts.generate_html_report import generate_report
        out_html = os.path.join(DATA_DIR, "stock_backtest_5yr_report.html")
        generate_report(
            csv_path=trades_5yr_csv,
            html_path=out_html,
            timeframe_label="60minute (5Y POSITIONAL)",
        )
        print(f"Saved HTML report to: {out_html}")

    print("\n" + "=" * 130)
    print(f"  5-YEAR STOCK OPTIONS BACKTEST RATINGS (2022-2026 | POSITIONAL 60min | Delta {cfg.target_delta:.2f} | Capital: ₹{cfg.sizing_initial_capital:,.0f})")
    print("=" * 130)
    cols = [
        "rank", "symbol", "rating", "score", "lot_size", "avg_1lot_cost", "total_trades",
        "avg_nights", "win_rate_pct", "profit_factor", "fixed_net_pnl", "fixed_roi_pct",
        "max_dd_inr", "calmar", "pos_years"
    ]
    print(res_df[cols].to_string(index=False))
    print("=" * 130)
    print(f"\nSaved 5-year ratings to: {out_ratings}")


if __name__ == "__main__":
    main()

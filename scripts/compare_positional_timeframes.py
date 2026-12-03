"""
scripts/compare_positional_timeframes.py
========================================
Compares Positional V9 across 15minute, 30minute, and 60minute timeframes
for all 40 liquid NSE F&O stocks (Initial Capital: ₹100,000).
Resamples 15-minute exchange candles cleanly per trading day starting at 09:15 IST.
"""

from __future__ import annotations

import os
import sys
from datetime import date
from typing import Any

import pandas as pd

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from config.settings import get_settings
from scripts.run_stock_backtest import (
    DATA_DIR,
    STOCKS_DIR,
    backtest_single_stock,
)


def resample_intraday(csv_15m: str, minutes: int) -> pd.DataFrame:
    """Resample 15-minute candles per trading day anchored at 09:15 IST."""
    df = pd.read_csv(csv_15m)
    df["datetime"] = pd.to_datetime(df["date"])
    df = df.sort_values("datetime").drop_duplicates(subset=["datetime"]).reset_index(drop=True)
    df["day"] = df["datetime"].dt.date

    chunks: list[pd.DataFrame] = []
    rule = f"{minutes}min"
    for _, grp in df.groupby("day", sort=True):
        g = grp.set_index("datetime")
        res = (
            g.resample(rule, origin="start")
            .agg({
                "open": "first",
                "high": "max",
                "low": "min",
                "close": "last",
                "volume": "sum",
            })
            .dropna(subset=["open", "close"])
            .reset_index()
        )
        res.rename(columns={"datetime": "date"}, inplace=True)
        chunks.append(res)

    if not chunks:
        return pd.DataFrame()
    return pd.concat(chunks, ignore_index=True)


def run_for_timeframe(univ: pd.DataFrame, cfg: Any, minutes: int) -> pd.DataFrame:
    """Run positional backtest for all stocks at the given timeframe."""
    summaries: list[dict[str, Any]] = []
    tmp_dir = os.path.join(STOCKS_DIR, f"_tmp_{minutes}m")
    if minutes != 15:
        os.makedirs(tmp_dir, exist_ok=True)

    for _, row in univ.iterrows():
        sym = row["symbol"]
        csv_15m = os.path.join(STOCKS_DIR, f"{sym}_15minute.csv")
        if not os.path.exists(csv_15m):
            continue

        if minutes == 15:
            target_csv = csv_15m
        else:
            rdf = resample_intraday(csv_15m, minutes)
            if rdf.empty:
                continue
            target_csv = os.path.join(tmp_dir, f"{sym}_{minutes}minute.csv")
            rdf.to_csv(target_csv, index=False)

        summary, _ = backtest_single_stock(
            symbol=sym,
            lot_size=int(row["lot_size"]),
            strike_step=float(row["strike_step"]),
            csv_path=target_csv,
            cfg=cfg,
            initial_capital=cfg.sizing_initial_capital,
            alloc_pct=cfg.sizing_alloc_pct,
            max_lots=cfg.sizing_max_lots,
        )
        if summary and summary.get("total_trades", 0) > 0:
            summary["timeframe"] = f"{minutes}min"
            summaries.append(summary)

    # Cleanup temp resampled files
    if minutes != 15 and os.path.isdir(tmp_dir):
        for f in os.listdir(tmp_dir):
            os.remove(os.path.join(tmp_dir, f))
        os.rmdir(tmp_dir)

    if not summaries:
        return pd.DataFrame()

    df = pd.DataFrame(summaries).sort_values(["score", "fixed_net_pnl"], ascending=[False, False]).reset_index(drop=True)
    df.insert(0, "rank", range(1, len(df) + 1))
    return df


def main() -> None:
    cfg = get_settings()
    univ_path = os.path.join(DATA_DIR, "fo_stocks_universe.csv")
    univ = pd.read_csv(univ_path)

    all_frames: list[pd.DataFrame] = []
    agg_rows: list[dict[str, Any]] = []

    for tf in (15, 30, 60):
        df_tf = run_for_timeframe(univ, cfg, tf)
        if df_tf.empty:
            continue
        all_frames.append(df_tf)
        prof = df_tf[df_tf["fixed_net_pnl"] > 0]
        agg_rows.append({
            "timeframe": f"{tf}min",
            "stocks_tested": len(df_tf),
            "profitable_stocks": len(prof),
            "a_or_aplus": int(df_tf["rating"].isin(["A+", "A"]).sum()),
            "avg_trades": round(df_tf["total_trades"].mean(), 1),
            "avg_nights": round(df_tf["avg_nights"].mean(), 1),
            "avg_win_rate": round(df_tf["win_rate_pct"].mean(), 1),
            "median_pf": round(df_tf["profit_factor"].median(), 2),
            "avg_net_pnl": round(df_tf["fixed_net_pnl"].mean(), 0),
            "top_stock": df_tf.iloc[0]["symbol"],
            "top_score": df_tf.iloc[0]["score"],
            "top_pnl": round(df_tf.iloc[0]["fixed_net_pnl"], 0),
        })

    print("\n" + "=" * 115)
    print("  POSITIONAL TIMEFRAME SUMMARY (Across Top 40 Liquid F&O Stocks | Capital: ₹100,000)")
    print("=" * 115)
    print(pd.DataFrame(agg_rows).to_string(index=False))

    cols = [
        "rank", "symbol", "rating", "score", "lot_size", "avg_1lot_cost", "total_trades",
        "avg_nights", "win_rate_pct", "profit_factor", "fixed_net_pnl", "fixed_roi_pct", "max_dd_inr", "calmar"
    ]
    for df_tf in all_frames:
        tf_name = df_tf["timeframe"].iloc[0]
        if tf_name == "15min":
            continue
        print("\n" + "=" * 115)
        print(f"  TOP 15 STOCKS — POSITIONAL {tf_name.upper()}")
        print("=" * 115)
        print(df_tf.head(15)[cols].to_string(index=False))

    combined = pd.concat(all_frames, ignore_index=True)
    out_path = os.path.join(DATA_DIR, "positional_timeframe_comparison.csv")
    combined.to_csv(out_path, index=False)
    print(f"\nSaved full comparison to: {out_path}")


if __name__ == "__main__":
    main()

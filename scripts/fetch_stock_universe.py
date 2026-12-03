"""
scripts/fetch_stock_universe.py
===============================
Discovers all NSE F&O stocks from Kite Connect, ranks them by equity liquidity
(turnover), resolves lot sizes & strike steps from NFO, and downloads 5-minute
historical candles for the top N liquid F&O stocks for backtesting.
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

from config.settings import resolve_env_file
from src.kite_auth import build_authenticated_kite

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s]: %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger("fetch_stock_universe")

INDICES = {"NIFTY", "BANKNIFTY", "FINNIFTY", "MIDCPNIFTY", "NIFTYNXT50", "SENSEX", "BANKEX"}
DATA_DIR = os.path.join(os.path.dirname(__file__), "..", "data")
STOCKS_DIR = os.path.join(DATA_DIR, "stocks")


def build_universe(kite: Any) -> pd.DataFrame:
    """Fetch NFO & NSE instruments and compute liquidity + lot metadata for all F&O stocks."""
    logger.info("Fetching NFO and NSE instrument masters...")
    nfo = pd.DataFrame(kite.instruments("NFO"))
    nse = pd.DataFrame(kite.instruments("NSE"))

    opts = nfo[nfo["instrument_type"].isin(["CE", "PE"])].copy()
    stock_opts = opts[~opts["name"].isin(INDICES)].copy()

    earliest_exp = sorted(stock_opts["expiry"].unique())[0]
    near_opts = stock_opts[stock_opts["expiry"] == earliest_exp]

    nse_eq = nse[nse["instrument_type"] == "EQ"][["tradingsymbol", "instrument_token"]].drop_duplicates("tradingsymbol")
    nse_token_map = dict(zip(nse_eq["tradingsymbol"], nse_eq["instrument_token"]))

    rows: list[dict[str, Any]] = []
    for sym, grp in near_opts.groupby("name"):
        if sym not in nse_token_map:
            continue
        strikes = sorted(grp["strike"].unique())
        if len(strikes) < 3:
            continue
        diffs = [round(float(strikes[i + 1] - strikes[i]), 2) for i in range(len(strikes) - 1) if strikes[i + 1] > strikes[i]]
        # Most common step around ATM
        strike_step = float(pd.Series(diffs).mode().iloc[0]) if diffs else 10.0
        rows.append({
            "symbol": sym,
            "nse_token": int(nse_token_map[sym]),
            "lot_size": int(grp["lot_size"].iloc[0]),
            "strike_step": strike_step,
            "num_strikes": len(strikes),
        })

    univ = pd.DataFrame(rows)
    logger.info("Found %d F&O stocks with NSE EQ tokens.", len(univ))

    # Fetch NSE quotes in batches of 200 to get LTP and daily volume/turnover
    nse_keys = [f"NSE:{s}" for s in univ["symbol"]]
    quotes: dict[str, Any] = {}
    for i in range(0, len(nse_keys), 200):
        batch = nse_keys[i:i + 200]
        quotes.update(kite.quote(batch))
        time.sleep(0.35)

    ltps, vols, turns = [], [], []
    for sym in univ["symbol"]:
        q = quotes.get(f"NSE:{sym}", {})
        ltp = float(q.get("last_price", 0.0) or 0.0)
        vol = float(q.get("volume", 0.0) or 0.0)
        ltps.append(ltp)
        vols.append(vol)
        turns.append(ltp * vol)

    univ["spot"] = ltps
    univ["volume"] = vols
    univ["turnover"] = turns
    univ["contract_value"] = univ["spot"] * univ["lot_size"]
    univ = univ[univ["spot"] > 0].sort_values("turnover", ascending=False).reset_index(drop=True)

    os.makedirs(DATA_DIR, exist_ok=True)
    univ_path = os.path.join(DATA_DIR, "fo_stocks_universe.csv")
    univ.to_csv(univ_path, index=False)
    logger.info("Saved F&O universe (%d stocks) to %s", len(univ), univ_path)
    return univ


def fetch_stock_candles(
    kite: Any,
    symbol: str,
    token: int,
    start_date: date,
    end_date: date,
    interval: str = "5minute",
    chunk_days: int = 60,
) -> pd.DataFrame:
    """Download 5-minute candles for a single stock if not already cached."""
    os.makedirs(STOCKS_DIR, exist_ok=True)
    out_file = os.path.join(STOCKS_DIR, f"{symbol}_{interval}.csv")
    if os.path.exists(out_file):
        df = pd.read_csv(out_file)
        if len(df) > 500:
            return df

    all_records = []
    current_start = start_date
    while current_start <= end_date:
        current_end = min(current_start + timedelta(days=chunk_days), end_date)
        dt_from = datetime.combine(current_start, datetime.min.time().replace(hour=9, minute=15), tzinfo=IST)
        dt_to = datetime.combine(current_end, datetime.min.time().replace(hour=15, minute=30), tzinfo=IST)
        try:
            records = kite.historical_data(
                instrument_token=token,
                from_date=dt_from,
                to_date=dt_to,
                interval=interval,
                continuous=False,
                oi=False,
            )
            if records:
                all_records.extend(records)
            time.sleep(0.35)
        except Exception as exc:
            logger.warning("Error fetching %s (%s to %s): %s", symbol, current_start, current_end, exc)
            time.sleep(0.5)
        current_start = current_end + timedelta(days=1)

    if not all_records:
        return pd.DataFrame()

    df = pd.DataFrame(all_records)
    df["date"] = pd.to_datetime(df["date"])
    df = df.drop_duplicates(subset=["date"]).sort_values("date").reset_index(drop=True)
    df.to_csv(out_file, index=False)
    return df


def main() -> None:
    import argparse
    parser = argparse.ArgumentParser()
    parser.add_argument("--top-n", type=int, default=40, help="Number of top liquid F&O stocks to fetch")
    parser.add_argument("--start-date", default="2025-12-15")
    parser.add_argument("--end-date", default=None)
    parser.add_argument("--interval", default="5minute")
    args = parser.parse_args()

    cfg = dotenv_values(resolve_env_file())
    kite = build_authenticated_kite(cfg["KITE_API_KEY"], cfg["KITE_ACCESS_TOKEN"])

    univ = build_universe(kite)
    top_df = univ.head(args.top_n)

    s_date = datetime.strptime(args.start_date, "%Y-%m-%d").date()
    e_date = datetime.strptime(args.end_date, "%Y-%m-%d").date() if args.end_date else datetime.now(tz=IST).date()

    logger.info("Fetching %s candles for top %d liquid F&O stocks (%s to %s)...", args.interval, len(top_df), s_date, e_date)
    for idx, row in top_df.iterrows():
        sym = row["symbol"]
        tok = int(row["nse_token"])
        df = fetch_stock_candles(kite, sym, tok, s_date, e_date, interval=args.interval)
        logger.info("[%02d/%02d] %-12s | lot=%4d | spot=%8.2f | candles=%d", idx + 1, len(top_df), sym, row["lot_size"], row["spot"], len(df))


if __name__ == "__main__":
    main()

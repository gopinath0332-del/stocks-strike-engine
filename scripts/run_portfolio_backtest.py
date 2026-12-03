"""
scripts/run_portfolio_backtest.py
=================================
Runs a shared-capital portfolio backtest for the stocks configured in
config/settings.yml (at the configured candle_interval_minutes & positional mode)
and generates a self-contained HTML report at data/portfolio_backtest_report.html.
"""

from __future__ import annotations

import html
import os
import sys
from typing import Any

import numpy as np
import pandas as pd

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from config.settings import get_settings
from scripts.compare_positional_timeframes import resample_intraday
from scripts.generate_html_report import generate_report
from scripts.run_stock_backtest import (
    DATA_DIR,
    STOCKS_DIR,
    backtest_single_stock,
)


def build_svg_equity_chart(equities: list[float], initial_capital: float) -> str:
    """Generate a crisp inline SVG equity curve chart."""
    if len(equities) < 2:
        return "<p>Insufficient trades for chart.</p>"

    w, h = 920, 260
    pad_l, pad_r, pad_t, pad_b = 70, 20, 20, 30
    plot_w = w - pad_l - pad_r
    plot_h = h - pad_t - pad_b

    vals = [initial_capital] + equities
    ymin = min(vals) * 0.97
    ymax = max(vals) * 1.03
    if ymax <= ymin:
        ymax = ymin + 1000.0

    pts = []
    n = len(vals)
    for i, v in enumerate(vals):
        x = pad_l + (i / (n - 1)) * plot_w
        y = pad_t + (1.0 - (v - ymin) / (ymax - ymin)) * plot_h
        pts.append(f"{x:.1f},{y:.1f}")

    polyline = " ".join(pts)
    base_y = pad_t + (1.0 - (initial_capital - ymin) / (ymax - ymin)) * plot_h
    area_pts = f"{pad_l:.1f},{pad_t + plot_h:.1f} {polyline} {pad_l + plot_w:.1f},{pad_t + plot_h:.1f}"

    y_ticks = []
    for frac in (0.0, 0.25, 0.5, 0.75, 1.0):
        val = ymin + frac * (ymax - ymin)
        yy = pad_t + (1.0 - frac) * plot_h
        y_ticks.append(
            f'<line x1="{pad_l}" y1="{yy:.1f}" x2="{w - pad_r}" y2="{yy:.1f}" stroke="#e2e8f0" stroke-dasharray="3,3"/>'
            f'<text x="{pad_l - 8}" y="{yy + 4:.1f}" text-anchor="end" font-size="11" fill="#64748b">₹{val:,.0f}</text>'
        )

    return f"""
    <svg viewBox="0 0 {w} {h}" style="width:100%;height:auto;background:#ffffff;border-radius:8px;border:1px solid #e2e8f0;">
      {''.join(y_ticks)}
      <line x1="{pad_l}" y1="{base_y:.1f}" x2="{w - pad_r}" y2="{base_y:.1f}" stroke="#94a3b8" stroke-width="1.2" stroke-dasharray="5,4"/>
      <polygon points="{area_pts}" fill="rgba(16,185,129,0.12)"/>
      <polyline points="{polyline}" fill="none" stroke="#059669" stroke-width="2.4" stroke-linejoin="round"/>
      <text x="{pad_l}" y="{h - 8}" font-size="11" fill="#64748b">Start (₹{initial_capital:,.0f})</text>
      <text x="{w - pad_r}" y="{h - 8}" text-anchor="end" font-size="11" fill="#64748b">Trade #{len(equities)} (₹{equities[-1]:,.0f})</text>
    </svg>
    """


def generate_portfolio_html(
    res: pd.DataFrame,
    skipped: pd.DataFrame,
    metrics: dict[str, Any],
    out_html: str,
) -> None:
    """Render standalone HTML portfolio backtest report."""
    chart_svg = build_svg_equity_chart(res["portfolio_equity"].tolist(), metrics["initial_capital"])

    # Per-stock summary
    stock_rows_html = []
    for sym, grp in res.groupby("symbol"):
        cnt = len(grp)
        wins = int((grp["fixed_pnl"] > 0).sum())
        wr = (wins / cnt) * 100.0
        pnl = grp["fixed_pnl"].sum()
        gp = grp[grp["fixed_pnl"] > 0]["fixed_pnl"].sum()
        gl = abs(grp[grp["fixed_pnl"] < 0]["fixed_pnl"].sum())
        pf = round(gp / gl, 2) if gl > 0 else 9.99
        avg_cost = grp["lot_cost"].mean()
        avg_nights = grp["nights_held"].mean()
        pnl_cls = "pos" if pnl >= 0 else "neg"
        stock_rows_html.append(
            f"<tr><td><b>{html.escape(sym)}</b></td><td>{cnt}</td><td>{wins}</td><td>{wr:.1f}%</td>"
            f"<td>{pf:.2f}</td><td>₹{avg_cost:,.0f}</td><td>{avg_nights:.1f}</td>"
            f"<td class='{pnl_cls}'>₹{pnl:+,.2f}</td></tr>"
        )

    # Monthly summary
    res["month"] = pd.to_datetime(res["date"]).dt.strftime("%Y-%m")
    month_rows_html = []
    for m, grp in res.groupby("month"):
        cnt = len(grp)
        wins = int((grp["fixed_pnl"] > 0).sum())
        wr = (wins / cnt) * 100.0
        pnl = grp["fixed_pnl"].sum()
        pnl_cls = "pos" if pnl >= 0 else "neg"
        month_rows_html.append(
            f"<tr><td>{m}</td><td>{cnt}</td><td>{wins}</td><td>{wr:.1f}%</td>"
            f"<td class='{pnl_cls}'>₹{pnl:+,.2f}</td></tr>"
        )

    # Trade ledger
    trade_rows_html = []
    for i, r in res.iterrows():
        pnl_cls = "pos" if r["fixed_pnl"] >= 0 else "neg"
        trade_rows_html.append(
            f"<tr><td>{i + 1}</td><td><b>{html.escape(str(r['symbol']))}</b></td>"
            f"<td>{r['option_type']}</td><td>{r['strike']:.0f}</td>"
            f"<td>{str(r['entry_time'])[:16]}</td><td>{str(r['exit_time'])[:16]}</td>"
            f"<td>{int(r['nights_held'])}</td>"
            f"<td>₹{r['entry_spot']:,.1f}</td><td>₹{r['exit_spot']:,.1f}</td>"
            f"<td>₹{r['entry_prem']:,.1f}</td><td>₹{r['exit_prem']:,.1f}</td>"
            f"<td>{int(r['lot_size'])}</td><td>₹{r['lot_cost']:,.0f}</td>"
            f"<td class='{pnl_cls}'>₹{r['fixed_pnl']:+,.2f}</td>"
            f"<td>₹{r['portfolio_equity']:,.2f}</td><td>{html.escape(str(r['exit_reason']))}</td></tr>"
        )

    roi_cls = "pos" if metrics["net_pnl"] >= 0 else "neg"
    html_doc = f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8"/>
<title>Portfolio Backtest Report — {html.escape(metrics['strategy_name'])}</title>
<style>
  body {{ font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; background:#f8fafc; color:#0f172a; margin:0; padding:24px; }}
  .container {{ max-width:1280px; margin:0 auto; }}
  h1 {{ margin:0 0 6px; font-size:24px; }}
  .sub {{ color:#475569; margin-bottom:20px; font-size:14px; }}
  .grid {{ display:grid; grid-template-columns:repeat(auto-fit, minmax(185px, 1fr)); gap:12px; margin-bottom:22px; }}
  .card {{ background:#fff; border:1px solid #e2e8f0; border-radius:10px; padding:14px 16px; }}
  .card .lbl {{ font-size:12px; color:#64748b; text-transform:uppercase; letter-spacing:.03em; }}
  .card .val {{ font-size:20px; font-weight:700; margin-top:4px; }}
  .pos {{ color:#059669; font-weight:600; }}
  .neg {{ color:#dc2626; font-weight:600; }}
  .section {{ background:#fff; border:1px solid #e2e8f0; border-radius:10px; padding:18px; margin-bottom:20px; }}
  .section h2 {{ margin:0 0 12px; font-size:17px; }}
  table {{ width:100%; border-collapse:collapse; font-size:13px; }}
  th, td {{ padding:8px 10px; border-bottom:1px solid #e2e8f0; text-align:left; white-space:nowrap; }}
  th {{ background:#f1f5f9; font-weight:600; color:#334155; }}
  tr:hover {{ background:#f8fafc; }}
  .scroll {{ overflow-x:auto; }}
</style>
</head>
<body>
<div class="container">
  <h1>Stocks Strike Engine — Portfolio Backtest Report</h1>
  <div class="sub">
    Strategy: <b>{html.escape(metrics['strategy_name'])}</b> |
    Mode: <b>{html.escape(metrics['mode'])}</b> |
    Timeframe: <b>{metrics['timeframe']}</b> |
    Portfolio: <b>{html.escape(', '.join(metrics['stocks']))}</b> |
    Period: <b>{metrics['period']}</b>
  </div>

  <div class="grid">
    <div class="card"><div class="lbl">Initial Capital</div><div class="val">₹{metrics['initial_capital']:,.0f}</div></div>
    <div class="card"><div class="lbl">Final Equity</div><div class="val {roi_cls}">₹{metrics['final_equity']:,.2f}</div></div>
    <div class="card"><div class="lbl">Net P&amp;L (ROI)</div><div class="val {roi_cls}">₹{metrics['net_pnl']:+,.2f} ({metrics['roi_pct']:+.1f}%)</div></div>
    <div class="card"><div class="lbl">Trades Taken</div><div class="val">{metrics['trades_taken']} / {metrics['total_signals']}</div></div>
    <div class="card"><div class="lbl">Win Rate</div><div class="val">{metrics['win_rate_pct']:.1f}%</div></div>
    <div class="card"><div class="lbl">Profit Factor</div><div class="val">{metrics['profit_factor']:.2f}</div></div>
    <div class="card"><div class="lbl">Max Drawdown</div><div class="val neg">₹{metrics['max_dd_inr']:,.2f} ({metrics['max_dd_pct']:.1f}%)</div></div>
    <div class="card"><div class="lbl">Calmar / Avg Nights</div><div class="val">{metrics['calmar']:.2f} / {metrics['avg_nights']:.1f}d</div></div>
  </div>

  <div class="section">
    <h2>Portfolio Equity Curve (Shared ₹{metrics['initial_capital']:,.0f} Capital)</h2>
    {chart_svg}
  </div>

  <div class="section">
    <h2>Per-Stock Performance Breakdown</h2>
    <div class="scroll">
      <table>
        <thead><tr><th>Symbol</th><th>Trades</th><th>Wins</th><th>Win Rate</th><th>Profit Factor</th><th>Avg 1-Lot Cost</th><th>Avg Nights</th><th>Net P&amp;L</th></tr></thead>
        <tbody>{''.join(stock_rows_html)}</tbody>
      </table>
    </div>
  </div>

  <div class="section">
    <h2>Monthly Performance Breakdown</h2>
    <div class="scroll">
      <table>
        <thead><tr><th>Month</th><th>Trades</th><th>Wins</th><th>Win Rate</th><th>Net P&amp;L</th></tr></thead>
        <tbody>{''.join(month_rows_html)}</tbody>
      </table>
    </div>
  </div>

  <div class="section">
    <h2>Trade-by-Trade Ledger ({len(res)} Executed Trades{f", {len(skipped)} Skipped for Capital" if len(skipped) else ""})</h2>
    <div class="scroll">
      <table>
        <thead><tr><th>#</th><th>Symbol</th><th>Type</th><th>Strike</th><th>Entry Time</th><th>Exit Time</th><th>Nights</th><th>Entry Spot</th><th>Exit Spot</th><th>Entry Prem</th><th>Exit Prem</th><th>Lot</th><th>1-Lot Cost</th><th>Net P&amp;L</th><th>Equity</th><th>Exit Reason</th></tr></thead>
        <tbody>{''.join(trade_rows_html)}</tbody>
      </table>
    </div>
  </div>
</div>
</body>
</html>
"""
    os.makedirs(os.path.dirname(os.path.abspath(out_html)), exist_ok=True)
    with open(out_html, "w", encoding="utf-8") as fh:
        fh.write(html_doc)


def main() -> None:
    cfg = get_settings()
    if not cfg.stocks:
        print("No stocks configured in config/settings.yml.")
        return

    univ = pd.read_csv(os.path.join(DATA_DIR, "fo_stocks_universe.csv"))
    univ_map = univ.set_index("symbol").to_dict("index")

    tf_min = cfg.candle_interval_minutes
    tmp_dir = os.path.join(STOCKS_DIR, f"_tmp_port_{tf_min}m")
    if tf_min != 15:
        os.makedirs(tmp_dir, exist_ok=True)

    from datetime import date
    stocks_5yr_dir = os.path.join(DATA_DIR, "stocks_5yr")
    all_trades: list[pd.DataFrame] = []
    for sym in cfg.stocks:
        meta = univ_map.get(sym)
        if not meta:
            print(f"Warning: {sym} not found in fo_stocks_universe.csv")
            continue
        csv_5yr = os.path.join(stocks_5yr_dir, f"{sym}_{tf_min}minute.csv")
        if os.path.exists(csv_5yr):
            target_csv = csv_5yr
            eval_start = date(2022, 1, 1)
        else:
            csv_15m = os.path.join(STOCKS_DIR, f"{sym}_15minute.csv")
            eval_start = date(2026, 1, 1)
            if tf_min == 15:
                target_csv = csv_15m
            else:
                rdf = resample_intraday(csv_15m, tf_min)
                target_csv = os.path.join(tmp_dir, f"{sym}_{tf_min}minute.csv")
                rdf.to_csv(target_csv, index=False)

        _, tdf = backtest_single_stock(
            symbol=sym,
            lot_size=int(meta["lot_size"]),
            strike_step=float(meta["strike_step"]),
            csv_path=target_csv,
            cfg=cfg,
            initial_capital=cfg.sizing_initial_capital,
            alloc_pct=cfg.sizing_alloc_pct,
            max_lots=cfg.sizing_max_lots,
            start_date=eval_start,
        )
        if not tdf.empty:
            all_trades.append(tdf)

    if tf_min != 15 and os.path.isdir(tmp_dir):
        for f in os.listdir(tmp_dir):
            os.remove(os.path.join(tmp_dir, f))
        os.rmdir(tmp_dir)

    combined = pd.concat(all_trades, ignore_index=True)
    combined["entry_time"] = pd.to_datetime(combined["entry_time"])
    combined["exit_time"] = pd.to_datetime(combined["exit_time"])
    combined = combined.sort_values("entry_time").reset_index(drop=True)

    # Shared capital simulation (with max_open_positions guard)
    initial_capital = float(cfg.sizing_initial_capital)
    max_open = int(getattr(cfg, "max_open_positions", 2))
    cash = initial_capital
    open_trades: list[pd.Series] = []
    taken_rows: list[pd.Series] = []
    skipped_rows: list[pd.Series] = []

    for _, row in combined.iterrows():
        still_open = []
        for ot in open_trades:
            if ot["exit_time"] <= row["entry_time"]:
                cash += float(ot["lot_cost"]) + float(ot["fixed_pnl"])
            else:
                still_open.append(ot)
        open_trades = still_open

        if len(open_trades) < max_open and cash >= float(row["lot_cost"]):
            cash -= float(row["lot_cost"])
            open_trades.append(row)
            taken_rows.append(row)
        else:
            skipped_rows.append(row)

    res = pd.DataFrame(taken_rows).reset_index(drop=True)
    skipped = pd.DataFrame(skipped_rows).reset_index(drop=True)

    res["portfolio_equity"] = initial_capital + res["fixed_pnl"].cumsum()
    peak = res["portfolio_equity"].cummax()
    dd_series = res["portfolio_equity"] - peak
    dd_inr = float(abs(dd_series.min()))
    dd_pct = float(abs((dd_series / peak * 100.0).min()))

    net_pnl = float(res["fixed_pnl"].sum())
    gp = float(res[res["fixed_pnl"] > 0]["fixed_pnl"].sum())
    gl = float(abs(res[res["fixed_pnl"] < 0]["fixed_pnl"].sum()))
    pf = round(gp / gl, 2) if gl > 0 else 9.99
    wins = int((res["fixed_pnl"] > 0).sum())
    wr = (wins / len(res)) * 100.0
    calmar = round(net_pnl / dd_inr, 2) if dd_inr > 0 else 9.99

    metrics = {
        "strategy_name": cfg.strategy_name,
        "mode": "POSITIONAL" if cfg.positional else "INTRADAY",
        "timeframe": f"{tf_min}min",
        "stocks": cfg.stocks,
        "period": f"{res['date'].min()} to {res['date'].max()}",
        "initial_capital": initial_capital,
        "final_equity": initial_capital + net_pnl,
        "net_pnl": net_pnl,
        "roi_pct": (net_pnl / initial_capital) * 100.0,
        "trades_taken": len(res),
        "total_signals": len(combined),
        "win_rate_pct": wr,
        "profit_factor": pf,
        "max_dd_inr": dd_inr,
        "max_dd_pct": dd_pct,
        "calmar": calmar,
        "avg_nights": float(res["nights_held"].mean()),
    }

    # For nifty-strike-engine-style interactive Chart.js HTML report:
    # format contract symbol cleanly (e.g., "ICICIBANK 1640 CE") and ensure dynamic columns are not
    # accidentally mixed with per-stock equity curves
    report_df = res.copy()
    if "strike" in report_df.columns:
        report_df["symbol"] = report_df.apply(
            lambda r: f"{r['symbol']} {int(round(r['strike']))} {r['option_type']}", axis=1
        )
    report_df["dynamic_lots"] = 1
    report_df["dynamic_qty"] = report_df["lot_size"]
    report_df["dynamic_pnl"] = report_df["fixed_pnl"]
    report_df["dynamic_equity"] = report_df["portfolio_equity"]
    report_df["capital_before"] = (report_df["portfolio_equity"] - report_df["fixed_pnl"]).round(2)
    report_df["dynamic_margin"] = report_df["lot_cost"]
    report_df["dynamic_charges"] = 0.0
    report_df["dynamic_slippage"] = 0.0
    report_df["dynamic_gross_pnl"] = report_df["fixed_pnl"]
    report_df["dynamic_action"] = "MAINTAIN"

    out_csv = os.path.join(DATA_DIR, "portfolio_backtest_trades.csv")
    out_html = os.path.join(DATA_DIR, "portfolio_backtest_report.html")
    report_df.to_csv(out_csv, index=False)

    tf_label = f"{tf_min}-min {'Positional' if cfg.positional else 'Intraday'}"
    generate_report(
        csv_path=out_csv,
        html_path=out_html,
        timeframe_label=tf_label,
        symbol_label=", ".join(cfg.stocks),
    )

    print("\n" + "=" * 85)
    print(f"  PORTFOLIO BACKTEST: {', '.join(cfg.stocks)} ({metrics['mode']} {metrics['timeframe']})")
    print("=" * 85)
    print(f"Initial Capital  : ₹{initial_capital:,.2f}")
    print(f"Final Equity     : ₹{metrics['final_equity']:,.2f}")
    print(f"Net P&L (ROI)    : ₹{net_pnl:+,.2f} ({metrics['roi_pct']:+.1f}%)")
    print(f"Trades Taken     : {len(res)} / {len(combined)} signals (Skipped: {len(skipped)})")
    print(f"Win Rate / PF    : {wr:.1f}% / {pf:.2f}")
    print(f"Max Drawdown     : ₹{dd_inr:,.2f} ({dd_pct:.1f}%) | Calmar: {calmar:.2f}")
    print(f"Avg Nights Held  : {metrics['avg_nights']:.1f} days")
    print("=" * 85)
    print(res.groupby("symbol").agg(
        trades=("fixed_pnl", "count"),
        win_rate=("fixed_pnl", lambda x: f"{(x > 0).mean() * 100:.1f}%"),
        net_pnl=("fixed_pnl", "sum"),
        avg_cost=("lot_cost", "mean"),
    ).to_string())
    print(f"\nHTML Report saved to: {out_html}")


if __name__ == "__main__":
    main()

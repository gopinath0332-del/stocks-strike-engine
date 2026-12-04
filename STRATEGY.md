# Trading Strategy & Strike Selection (`STOCK_OPTIONS_BUY_V9`)

This document details the signal generation, indicator calculations, strike selection, liquidity guards, and position lifecycle implemented in **Stocks Strike Engine**.

---

## 1. Strategy Overview

| Parameter | Value (`config/settings.yml`) | Description |
| :--- | :--- | :--- |
| **Strategy Name** | `STOCK_OPTIONS_BUY_V9` | Momentum breakout option buying |
| **Universe** | `DIVISLAB`, `ANGELONE`, `HAL`, `APARINDS`, `BSE` | Top 5 F&O stocks (5-year backtest validated) |
| **Candle Timeframe** | `60` minutes (1-hour) | Evaluated at fixed NSE bar closes (`:15:05` IST) |
| **Execution Style** | Positional (`positional: true`, `product: NRML`) | Multi-day holding until Supertrend flip or 1 trading day before expiry |
| **Portfolio Concurrency** | `max_open_positions: 1` | At most 1 open option position across all stocks |
| **Daily Limit** | `max_trades_per_day: 1` | At most 1 entry (CE or PE) per stock per day |
| **Entry Cutoff** | `15:15` IST | No new entries at or after `15:15` IST |
| **Opening Filter** | `skip_first_candle: true` | Skips `<= 09:15` opening candle to avoid gap traps |
| **Warmup Candles** | `250` | Historical 1H candles fetched for indicator convergence |

### Hourly Evaluation Schedule (`src/stock_session_manager.py`)
`StockSessionManager` polls `kite.historical_data(..., interval="60minute")` at fixed NSE hourly bar-close targets in IST:
- `10:15:05`, `11:15:05`, `12:15:05`, `13:15:05`, `14:15:05`, `15:15:05`
- Only **closed** 1-hour candles are evaluated (any still-forming bar is excluded).
- Each stock is evaluated independently in configured order (`DIVISLAB`, `ANGELONE`, `HAL`, `APARINDS`, `BSE`). If a position is opened on an earlier stock and `max_open_positions == 1` is reached, remaining stocks are skipped for new entries until that position closes.

---

## 2. Indicators (`src/indicators.py`)

All indicators are computed on the closed 1-hour OHLCV DataFrame:

1. **Supertrend (`atr_period=10`, `factor=3.0`, `buffer_points=0.0`)**
   - Uses Wilder's ATR smoothing (`ta.atr` equivalent).
   - Upper/lower bands ratchet based on prior close.
   - `st_direction == -1` $\rightarrow$ **`bull_trend = True`** (green / bullish).
   - `st_direction == +1` $\rightarrow$ **`bear_trend = True`** (red / bearish).

2. **Relative Strength Index — RSI (`length=14`)**
   - Standard 14-period RSI on candle `close`.

3. **Bollinger Bands (`length=20`, `multiplier=2.0`)**
   - Middle band: 20-period SMA of `close`.
   - `bb_upper` = $\text{SMA}_{20} + 2.0 \times \sigma_{20}$, `bb_lower` = $\text{SMA}_{20} - 2.0 \times \sigma_{20}$.

4. **Traditional Daily Pivots (`R1`, `S1`)**
   - Computed from the previous trading day's High ($H$), Low ($L$), and Close ($C$):
     $$P = \frac{H + L + C}{3}, \quad R1 = 2P - L, \quad S1 = 2P - H$$

---

## 3. Entry & Exit Rules (`src/signal_engine.py`, `src/stock_session_manager.py`)

### Call (CE) Entry
Triggered when **all** of the following hold on a closed 1-hour candle:
- `bull_trend == True` (Supertrend is bullish)
- `rsi > 70`
- `close > R1` (above daily Traditional Resistance 1)
- `close > upper_bb` (breakout above upper Bollinger Band)
- `candle_time < 15:15` IST, `candle_time > 09:15` IST (due to `skip_first_candle=true`)
- No active position (`open_count < max_open_positions`) and `trade_today == 0`

### Put (PE) Entry
Triggered when **all** of the following hold on a closed 1-hour candle:
- `bear_trend == True` (Supertrend is bearish)
- `rsi < 30`
- `close < S1` (below daily Traditional Support 1)
- `close < lower_bb` (breakdown below lower Bollinger Band)
- Same time, concurrency, and `trade_today == 0` gates as CE

### Exit Conditions
1. **Supertrend Flip Exit (`ST Flip Exit`)**:
   - Holding **CE** and `bear_trend == True` $\rightarrow$ exit CE.
   - Holding **PE** and `bull_trend == True` $\rightarrow$ exit PE.
2. **Expiry-1 Day Force-Exit (`Expiry-1 Day Exit`)**:
   - Controlled by `exit_days_before_expiry: 1` in `config/settings.yml`.
   - In `StockSessionManager.evaluate_all_stocks()`, if `now_ist.date() >= prev_trading_day(active_expiry)` and `now_ist.time() >= 15:15` IST, the active positional option is force-closed **1 trading day before expiry** to avoid Zerodha's expiry-day physical delivery margin spikes, RMS square-off charges, and thin expiry-day liquidity.
3. *(Intraday EOD exit at `eod_exit_time` is bypassed when `positional: true`.)*

---

## 4. Strike Selection (`src/strike_selector.py`, `src/greeks.py`)

When an entry signal fires for an underlying stock (e.g., `HAL`), `StrikeSelector` selects the exact NFO option contract (`tradingsymbol`) and resolves its `lot_size` and `expiry`.

### Step 1: Target Expiry Resolution (`get_target_expiry`)
- Fetches `NFO` instruments from Kite (cached per day) filtered to `name == underlying` and `instrument_type in ("CE", "PE")`.
- Finds sorted valid expiries $\ge \text{today}$.
- **Expiry-1 Day Roll (`roll_if_today=True`, `roll_days_before=1`)**: If `today >= prev_trading_day(earliest)` (1 trading day before expiry or on expiry day) and a later expiry exists, it automatically rolls to the **next** month's expiry contract so new entries aren't immediately force-closed.

### Step 2: Candidate Strike Filtering (`_fetch_candidate_ltps`)
- Filters contracts matching `target_expiry` and `option_type` (`CE` or `PE`) within a strike window around spot:
  $$\text{effective\_range} = \max(\text{spot} \times 0.15,\; 50.0)$$
- Batch-fetches live `last_price` (`LTP`) for all candidate strikes via `kite.ltp(...)`.

### Step 3: Contract Selection Mode (`strike_selection.mode`)

#### A. `DELTA` Mode (Default — `target_delta: 0.50`)
- For each candidate strike with `LTP > 0`, `calculate_greeks()` (`src/greeks.py`) computes:
  - **Time to expiry ($T$)** in years up to expiry day `15:30` IST.
  - **Implied Volatility (IV)** via Newton-Raphson (with bounded bisection fallback) against Black-Scholes-Merton using `DEFAULT_RISK_FREE_RATE = 0.065` (6.5%).
  - **Option Delta ($\Delta$)** using Black-Scholes: $\Phi(d_1)$ for Calls, $\Phi(d_1) - 1$ for Puts.
- Selects the contract minimizing:
  $$\left|\;|\Delta| - \text{target\_delta}\;\right|$$
- With `target_delta: 0.50`, this targets the **ATM** option contract (tightest spreads on stock options).

#### B. `PREMIUM` Mode (Alternative)
- Computes `target_premium = spot * 0.01` (1% of underlying spot price).
- Selects the candidate contract whose live `LTP` is closest to `target_premium`.

#### C. Offline / Fallback Mode
- If live `ltp_data` or instruments are unavailable, falls back to analytical Black-Scholes delta (`select_strike_by_delta_fallback`) or `ATM ± 1%` (`select_strike_fallback`).

---

## 5. Liquidity & Spread Guard (`check_liquidity`)

Before placing or simulating an order, `StockSessionManager._enter_position()` runs `StrikeSelector.check_liquidity()` using `kite.quote([f"NFO:{symbol}"])`:

1. **Minimum Volume Check (`min_option_volume: 1`)**:
   - Aborts entry if `volume < min_option_volume` (prevents entering zero-volume/illiquid stock option strikes).
2. **Order Book Presence**:
   - Checks `depth.buy[0].price` (`best_bid`) and `depth.sell[0].price` (`best_ask`); aborts if either is `<= 0`.
3. **Bid-Ask Spread Check (`max_spread_pct: 2.0`)**:
   - Computes:
     $$\text{spread\_pct} = \frac{\text{best\_ask} - \text{best\_bid}}{\text{best\_ask}} \times 100$$
   - If `spread_pct > 2.0%`, entry is aborted and a warning notification is sent to Discord.

---

## 6. Lot Size & Position Sizing (`src/position_sizer.py`, `src/order_manager.py`)

- **Per-Stock Lot Size**: Resolved dynamically from the selected NFO instrument's `lot_size` field (not a fixed Nifty lot size).
- **Sizing Mode (`sizing.mode`)**:
  - `FIXED` (default): Trades `base_lots` (`1` lot $\times$ stock's `lot_size`).
  - `DYNAMIC`: Scales lots between `base_lots` (`1`) and `max_lots` (`10`) using `alloc_pct` (`0.35`), `profit_step_per_lot` (`40000`), `min_trades_per_scale` (`40`), and `step_down_dd_pct` (`12.0%` drawdown step-down).

---

## 7. Backtest Comparison: Expiry Day vs. 1 Trading Day Before Expiry

5-year portfolio backtest (`2022-01-04` to `2026-11-26`, `DIVISLAB`, `ANGELONE`, `HAL`, `APARINDS`, `BSE`, `₹1,00,000` initial capital, `max_open_positions=1`, Black-Scholes option pricing with `0.5%` slippage + brokerage/STT):

| Metric | Expiry Day (`15:15`) | 1 Trading Day Before Expiry (`15:15`) |
| :--- | :---: | :---: |
| **Trades Taken** | `196` | `187` |
| **Win Rate** | `35.71%` | **`39.57%`** |
| **Profit Factor** | `1.50` | **`1.69`** |
| **Net P&L** | `₹4,37,797` | **`₹5,51,248`** |
| **ROI** | `437.80%` | **`551.25%`** |
| **Max Drawdown (%)** | `24.68%` | **`19.91%`** |
| **Calmar Ratio** | `3.52` | **`3.84`** |

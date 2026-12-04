# Stocks Strike Engine

A multi-stock positional options buying engine for Zerodha Kite Connect, built to run on a Raspberry Pi (`systemd`) with Discord alerting, simulation/live execution modes, and automated morning token-refresh restarts.

> For full details on the trading rules, indicators, and option strike selection, see **[STRATEGY.md](STRATEGY.md)**.

---

## 1. Features

- **Multi-Stock 1H HTTP Polling**: Polls NSE 60-minute candles at fixed hourly bar closes (`10:15:05` – `15:15:05` IST) without requiring a WebSocket connection.
- **Simulation & Live Modes**: Controlled via `LIVE_ORDER_PLACEMENT` (`false` = paper simulation with full Discord alerts and trade journaling; `true` = live NFO orders).
- **Shared Kite Token Support**: Reuses `KITE_ACCESS_TOKEN` from `nifty-strike-engine/.env` via `KITE_ENV_PATH` (or uses standalone credentials).
- **Automated `09:30` IST Token Refresh Restart**: Automatically exits cleanly at `09:30` IST if started earlier in the day so `systemd` (`Restart=always`) restarts the service with the newly refreshed morning Kite token.
- **Discord Notifications & Error Alerting**: Sends morning briefings, trade entries/exits, EOD summaries, holiday notices, and forwards all `ERROR`/`CRITICAL` logs to Discord via `DiscordErrorLogHandler`.
- **NSE Holiday Calendar**: Built-in NSE holiday calendar (`2024–2027`) synced with the NSE API.

---

## 2. Project Structure

```text
stocks-strike-engine/
├── main.py                          # Entry point: validates settings, initializes logging, runs StockSessionManager
├── config/
│   ├── settings.py                  # Loads .env, KITE_ENV_PATH, and config/settings.yml
│   └── settings.yml                 # Portfolio stocks, indicator params, timing, strike & sizing config
├── src/
│   ├── stock_session_manager.py     # 1H HTTP polling orchestrator, 09:30 IST restart, expiry exit
│   ├── session_manager.py           # Legacy/WebSocket session manager
│   ├── signal_engine.py             # Stateful CE/PE entry & exit signal evaluator
│   ├── indicators.py                # Supertrend, RSI, Bollinger Bands, Traditional Pivots
│   ├── strike_selector.py           # NFO option chain lookup, Delta/Premium selection, liquidity guard
│   ├── greeks.py                    # Black-Scholes IV & Delta calculator
│   ├── order_manager.py             # Order placement (LIVE / SIMULATION) & trade journaling
│   ├── position_sizer.py            # Fixed & dynamic capital-compounding lot sizing
│   ├── state_manager.py             # Persistent active position & broker reconciliation
│   ├── market_calendar.py           # NSE holiday & weekend detection
│   ├── kite_auth.py                 # Kite Connect auth & .env token helpers
│   ├── discord_notifier.py          # Async Discord webhook worker + DiscordErrorLogHandler
│   ├── firestore_service.py         # Optional Firestore trade sync (disabled if key absent)
│   └── logger.py                    # Console + rotating logs/engine.log & logs/signals.log
├── scripts/                         # Backtesting, token refresh, universe & holiday utilities
├── deploy/
│   ├── setup_pi.sh                  # Raspberry Pi provisioning & systemd setup
│   └── stocks-strike-engine.service # systemd unit (Restart=always, RestartSec=10)
├── tests/                           # Pytest unit test suite
├── STRATEGY.md                      # Detailed trading strategy & strike selection documentation
├── restart.sh                       # Restart systemd service & print status/logs
└── stop.sh                          # Stop systemd service
```

---

## 3. Configuration

### Environment Variables (`.env`)
Copy `.env.example` to `.env`:

| Variable | Description |
| :--- | :--- |
| `KITE_ENV_PATH` | Path to shared `.env` (e.g. `/home/pi/nifty-strike-engine/.env`) to reuse `KITE_API_KEY`, `KITE_API_SECRET`, and `KITE_ACCESS_TOKEN` |
| `KITE_API_KEY` / `KITE_API_SECRET` / `KITE_ACCESS_TOKEN` | Standalone Kite Connect credentials (used when `KITE_ENV_PATH` is not set) |
| `DISCORD_WEBHOOK_URL` | Discord webhook URL for briefings, trade alerts, and error notifications |
| `LIVE_ORDER_PLACEMENT` | `false` (default `SIMULATION`) or `true` (`LIVE` order execution) |

### Strategy & System Config (`config/settings.yml`)
- `stocks`: List of NSE symbols to trade.
- `trade`: `max_trades_per_day`, `max_open_positions`, `product` (`NRML` / `MIS`).
- `strike_selection`: `mode` (`DELTA` / `PREMIUM`), `target_delta`, `max_spread_pct`, `min_option_volume`.
- `indicators`: `supertrend`, `rsi`, `bollinger_bands`.
- `timing`: `candle_interval_minutes`, `positional`, `entry_cutoff_time`, `enforce_market_hours`, `skip_first_candle`, `warmup_candles`.
- `sizing`: `mode` (`FIXED` / `DYNAMIC`), capital, and scaling thresholds.

Optional Firestore syncing reads `config/serviceAccountKey.json`; if missing, syncing is skipped without affecting the engine.

---

## 4. Raspberry Pi Deployment & Operations

### Initial Setup
```bash
chmod +x deploy/setup_pi.sh restart.sh stop.sh
./deploy/setup_pi.sh
```

### Service Management
```bash
./restart.sh                              # Restart service & display status + recent logs
./stop.sh                                 # Stop service
sudo systemctl status stocks-strike-engine --no-pager
sudo journalctl -u stocks-strike-engine -f
```

### Daily `09:30` IST Restart Lifecycle
- Because `KITE_ACCESS_TOKEN` is loaded at process startup, `StockSessionManager.start()` checks if the process started before `09:30` IST (or on a previous day).
- Once the clock reaches `09:30:00` IST (`MORNING_REFRESH_TIME`), it flushes notifications and exits cleanly (`sys.exit(0)`).
- `systemd` (`Restart=always`, `RestartSec=10`) restarts the service at ~`09:30:10` IST so it picks up the fresh morning `KITE_ACCESS_TOKEN`.

### Logging & Alerts
- **`logs/engine.log`**: Application logs (midnight-rotating, 30-day retention).
- **`logs/signals.log`**: Dedicated signal & indicator audit log.
- **Discord**: All `ERROR` and `CRITICAL` logs are automatically forwarded to Discord via `DiscordErrorLogHandler` (excluding `src.discord_notifier`, `urllib3`, and `requests` to prevent recursion).

---

## 5. Testing

Run the full unit test suite:
```bash
python -m pytest -q
```

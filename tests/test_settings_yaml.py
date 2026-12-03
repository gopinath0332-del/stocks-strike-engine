"""
tests/test_settings_yaml.py
===========================
Tests for settings.yaml parsing and validation.
"""

from __future__ import annotations

import os
from config.settings import _load_yaml_settings, Settings


def test_yaml_settings_parsing() -> None:
    data = _load_yaml_settings("config/settings.yml")
    assert data["lot_size"] == 1
    assert data["max_trades_per_day"] == 1
    assert data["product"] == "NRML"
    assert data["strike_selection_mode"] == "DELTA"
    assert data["target_delta"] == 0.50
    assert data["strategy_name"] == "STOCK_OPTIONS_BUY_V9"
    assert data["firestore_collection"] == "stocks"
    assert data["log_level"] == "INFO"
    assert data["st_atr_period"] == 10
    assert data["st_factor"] == 3.0
    assert data["rsi_length"] == 14
    assert data["bb_length"] == 20
    assert data["bb_mult"] == 2.0
    assert data["candle_interval_minutes"] == 60
    assert data["positional"] is True
    assert data["entry_cutoff_time"] == "15:15"
    assert data["eod_exit_time"] == "23:59"
    assert data["skip_first_candle"] is True
    assert data["warmup_candles"] == 250


def test_settings_load_with_mock_env(monkeypatch) -> None:
    monkeypatch.setenv("KITE_API_KEY", "real_key_123")
    monkeypatch.setenv("KITE_API_SECRET", "real_secret_456")
    monkeypatch.setenv("KITE_ACCESS_TOKEN", "real_token_789")
    monkeypatch.setenv("DISCORD_WEBHOOK_URL", "https://discord.com/api/webhooks/test")
    monkeypatch.setenv("LIVE_ORDER_PLACEMENT", "false")

    s = Settings.load("config/settings.yaml")
    assert s.kite_api_key == "real_key_123"
    assert s.lot_size == 1
    assert s.st_atr_period == 10
    assert s.positional is True
    assert s.entry_cutoff_hhmm == (15, 15)
    assert s.eod_exit_hhmm == (23, 59)


def test_settings_custom_holidays_parsing(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("KITE_API_KEY", "real_key_123")
    monkeypatch.setenv("KITE_API_SECRET", "real_secret_456")
    monkeypatch.setenv("KITE_ACCESS_TOKEN", "real_token_789")
    monkeypatch.setenv("DISCORD_WEBHOOK_URL", "https://discord.com/api/webhooks/test")

    custom_yaml = tmp_path / "test_settings.yml"
    custom_yaml.write_text("""
trade:
  lot_size: 65
  max_trades_per_day: 1
strategy:
  name: "NIFTY_OPTIONS_BUY_V9"
  firestore_credentials_path: "config/serviceAccountKey.json"
  firestore_collection: "nifty"
logging:
  level: "INFO"
indicators:
  supertrend:
    atr_period: 10
    factor: 3.0
    buffer_points: 0.0
  rsi:
    length: 14
  bollinger_bands:
    length: 20
    multiplier: 2.0
timing:
  candle_interval_minutes: 5
  entry_cutoff_time: "14:45"
  eod_exit_time: "15:00"
  custom_holidays:
    - date: "2026-11-24"
      name: "Guru Nanak Jayanti"
""")

    s = Settings.load(str(custom_yaml))
    assert s.custom_holidays is not None
    assert len(s.custom_holidays) == 1
    assert s.custom_holidays[0]["date"] == "2026-11-24"
    assert s.custom_holidays[0]["name"] == "Guru Nanak Jayanti"


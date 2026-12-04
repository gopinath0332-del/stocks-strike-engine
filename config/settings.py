"""
config/settings.py
==================
Application Settings Loader.

Architecture:
  - Secrets & Credentials (API keys, secrets, tokens, webhook) -> .env
  - All Strategy, Trade, Timing, and Indicator settings -> config/settings.yml
    (SINGLE SOURCE OF TRUTH)
"""

from __future__ import annotations

import os
import re
from typing import Any
import yaml
from dotenv import dotenv_values
from pydantic import field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

SETTINGS_YML_PATH = os.path.join(os.path.dirname(__file__), "settings.yml")
SETTINGS_YAML_PATH = os.path.join(os.path.dirname(__file__), "settings.yaml")
PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
LOCAL_ENV_PATH = os.path.join(PROJECT_ROOT, ".env")


def resolve_env_file() -> str:
    """
    Resolve the Kite credentials .env file path.
    Checks KITE_ENV_PATH in OS env or local .env (supporting relative or absolute paths),
    falling back to local .env.
    """
    local_vals = dotenv_values(LOCAL_ENV_PATH) if os.path.exists(LOCAL_ENV_PATH) else {}
    kite_env_raw = (os.environ.get("KITE_ENV_PATH") or local_vals.get("KITE_ENV_PATH") or "").strip()
    if kite_env_raw:
        candidate = kite_env_raw if os.path.isabs(kite_env_raw) else os.path.abspath(os.path.join(PROJECT_ROOT, kite_env_raw))
        if os.path.exists(candidate):
            return candidate
    return LOCAL_ENV_PATH


def _resolve_yaml_path(custom_path: str | None = None) -> str:
    """Resolves path to settings.yml (primary single source of truth)."""
    if custom_path and os.path.exists(custom_path):
        return custom_path
    if os.path.exists(SETTINGS_YML_PATH):
        return SETTINGS_YML_PATH
    if os.path.exists(SETTINGS_YAML_PATH):
        return SETTINGS_YAML_PATH
    return SETTINGS_YML_PATH


def _load_yaml_settings(yaml_path: str | None = None) -> dict:
    """
    Parses settings.yml into a dictionary.
    settings.yml is the single source of truth for all strategy parameters.
    """
    target_path = _resolve_yaml_path(yaml_path)
    if not os.path.exists(target_path):
        raise FileNotFoundError(
            f"Configuration file not found: {target_path}. "
            "config/settings.yml is required as the single source of truth."
        )

    with open(target_path, "r", encoding="utf-8") as f:
        doc = yaml.safe_load(f) or {}

    parsed = {}

    # Trade settings
    trade = doc.get("trade", {})
    if "lot_size" in trade:
        parsed["lot_size"] = int(trade["lot_size"])
    if "max_trades_per_day" in trade:
        parsed["max_trades_per_day"] = int(trade["max_trades_per_day"])
    if "max_open_positions" in trade:
        parsed["max_open_positions"] = int(trade["max_open_positions"])
    if "product" in trade:
        parsed["product"] = str(trade["product"]).strip().upper()

    # Portfolio stocks
    if "stocks" in doc and isinstance(doc["stocks"], list):
        parsed["stocks"] = [str(s).strip().upper() for s in doc["stocks"] if str(s).strip()]

    # Strike selection
    ss = doc.get("strike_selection", {})
    if "mode" in ss:
        parsed["strike_selection_mode"] = str(ss["mode"]).strip().upper()
    if "target_delta" in ss:
        parsed["target_delta"] = float(ss["target_delta"])
    if "max_spread_pct" in ss:
        parsed["max_spread_pct"] = float(ss["max_spread_pct"])
    if "min_option_volume" in ss:
        parsed["min_option_volume"] = int(ss["min_option_volume"])

    # Strategy & Database
    strat = doc.get("strategy", {})
    if "name" in strat:
        parsed["strategy_name"] = str(strat["name"]).strip()
    if "firestore_credentials_path" in strat:
        parsed["firestore_credentials_path"] = str(strat["firestore_credentials_path"]).strip()
    if "firestore_collection" in strat:
        parsed["firestore_collection"] = str(strat["firestore_collection"]).strip()

    # Logging
    logging_elem = doc.get("logging", {})
    if "level" in logging_elem:
        parsed["log_level"] = str(logging_elem["level"]).strip().upper()

    # Notifications (optional override over shared .env DISCORD_WEBHOOK_URL)
    notif = doc.get("notifications", {})
    if "discord_webhook_url" in notif and str(notif["discord_webhook_url"]).strip():
        parsed["discord_webhook_url"] = str(notif["discord_webhook_url"]).strip()

    # Indicators
    ind = doc.get("indicators", {})
    st = ind.get("supertrend", {})
    if "atr_period" in st:
        parsed["st_atr_period"] = int(st["atr_period"])
    if "factor" in st:
        parsed["st_factor"] = float(st["factor"])
    if "buffer_points" in st:
        parsed["st_buffer_points"] = float(st["buffer_points"])

    rsi_elem = ind.get("rsi", {})
    if "length" in rsi_elem:
        parsed["rsi_length"] = int(rsi_elem["length"])

    bb = ind.get("bollinger_bands", {})
    if "length" in bb:
        parsed["bb_length"] = int(bb["length"])
    if "multiplier" in bb:
        parsed["bb_mult"] = float(bb["multiplier"])

    # Timing
    timing = doc.get("timing", {})
    if "candle_interval_minutes" in timing:
        parsed["candle_interval_minutes"] = int(timing["candle_interval_minutes"])
    if "positional" in timing:
        parsed["positional"] = bool(timing["positional"])
    if "exit_days_before_expiry" in timing:
        parsed["exit_days_before_expiry"] = int(timing["exit_days_before_expiry"])
    if "entry_cutoff_time" in timing:
        parsed["entry_cutoff_time"] = str(timing["entry_cutoff_time"]).strip()
    if "eod_exit_time" in timing:
        parsed["eod_exit_time"] = str(timing["eod_exit_time"]).strip()
    if "enforce_market_hours" in timing:
        parsed["enforce_market_hours"] = bool(timing["enforce_market_hours"])
    if "skip_first_candle" in timing:
        parsed["skip_first_candle"] = bool(timing["skip_first_candle"])
    if "warmup_candles" in timing:
        parsed["warmup_candles"] = int(timing["warmup_candles"])
    custom_holidays = timing.get("custom_holidays") or doc.get("custom_holidays")
    if custom_holidays is not None:
        parsed["custom_holidays"] = custom_holidays

    # Sizing settings
    sz = doc.get("sizing", {})
    if "mode" in sz:
        parsed["sizing_mode"] = str(sz["mode"]).strip().upper()
    if "use_broker_balance" in sz:
        parsed["sizing_use_broker_balance"] = bool(sz["use_broker_balance"])
    if "initial_capital" in sz:
        parsed["sizing_initial_capital"] = float(sz["initial_capital"])
    if "alloc_pct" in sz:
        parsed["sizing_alloc_pct"] = float(sz["alloc_pct"])
    if "base_lots" in sz:
        parsed["sizing_base_lots"] = int(sz["base_lots"])
    if "max_lots" in sz:
        parsed["sizing_max_lots"] = int(sz["max_lots"])
    if "profit_step_per_lot" in sz:
        parsed["sizing_profit_step_per_lot"] = float(sz["profit_step_per_lot"])
    if "min_trades_per_scale" in sz:
        parsed["sizing_min_trades_per_scale"] = int(sz["min_trades_per_scale"])
    if "step_down_dd_pct" in sz:
        parsed["sizing_step_down_dd_pct"] = float(sz["step_down_dd_pct"])

    return parsed


class Settings(BaseSettings):
    """
    Application Settings:
      - Secrets & credentials validated from .env
      - Strategy, indicators, timing, and trading parameters loaded from config/settings.yml
    """
    model_config = SettingsConfigDict(
        env_file=LOCAL_ENV_PATH,
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    # ---- Secrets & Credentials (Loaded from .env) -------------
    kite_api_key: str
    kite_api_secret: str
    kite_access_token: str
    discord_webhook_url: str

    # ---- Live Trading Gate (from .env) -----------------------
    live_order_placement: bool = False

    # ---- Strategy & Application Parameters (from settings.yml) -
    strategy_name: str
    firestore_credentials_path: str
    firestore_collection: str

    # Trade settings
    lot_size: int
    max_trades_per_day: int
    max_open_positions: int = 2
    product: str = "NRML"
    stocks: list[str] = []

    # Strike selection
    strike_selection_mode: str = "DELTA"
    target_delta: float = 0.65
    max_spread_pct: float = 2.0
    min_option_volume: int = 1

    # Indicators
    st_atr_period: int
    st_factor: float
    st_buffer_points: float
    rsi_length: int
    bb_length: int
    bb_mult: float

    # Logging
    log_level: str

    # Timing
    candle_interval_minutes: int
    positional: bool = True
    exit_days_before_expiry: int = 1
    entry_cutoff_time: str
    eod_exit_time: str
    enforce_market_hours: bool = True
    skip_first_candle: bool = False
    warmup_candles: int = 250
    custom_holidays: list[dict[str, Any]] | dict[str, str] | None = None

    # Sizing settings
    sizing_mode: str = "DYNAMIC"
    sizing_use_broker_balance: bool = True
    sizing_initial_capital: float = 100000.0
    sizing_alloc_pct: float = 0.35
    sizing_base_lots: int = 1
    sizing_max_lots: int = 10
    sizing_profit_step_per_lot: float = 40000.0
    sizing_min_trades_per_scale: int = 40
    sizing_step_down_dd_pct: float = 12.0

    @classmethod
    def load(cls, yaml_path: str = SETTINGS_YML_PATH) -> "Settings":
        """
        Loads application settings merging local .env, optional KITE_ENV_PATH
        shared credentials, and config/settings.yml.
        """
        yaml_settings = _load_yaml_settings(yaml_path)
        shared_env_path = resolve_env_file()
        if shared_env_path != LOCAL_ENV_PATH and os.path.exists(shared_env_path):
            shared_vals = dotenv_values(shared_env_path)
            for env_key, field_name in (
                ("KITE_API_KEY", "kite_api_key"),
                ("KITE_API_SECRET", "kite_api_secret"),
                ("KITE_ACCESS_TOKEN", "kite_access_token"),
            ):
                if env_key not in os.environ and shared_vals.get(env_key):
                    yaml_settings.setdefault(field_name, shared_vals[env_key])
        return cls(**yaml_settings)

    @field_validator("kite_api_key", "kite_api_secret", "kite_access_token", "discord_webhook_url")
    @classmethod
    def must_not_be_placeholder(cls, v: str, info) -> str:
        placeholders = {"your_api_key_here", "your_api_secret_here", "your_access_token_here"}
        if v.strip() in placeholders or v.strip() == "":
            raise ValueError(
                f"Field '{info.field_name}' has a placeholder/empty value. "
                "Please fill in your .env file."
            )
        return v.strip()

    @model_validator(mode="after")
    def validate_time_formats(self) -> "Settings":
        pattern = re.compile(r"^\d{2}:\d{2}$")
        for field_name in ("entry_cutoff_time", "eod_exit_time"):
            val = getattr(self, field_name)
            if not pattern.match(val):
                raise ValueError(f"{field_name} must be in HH:MM format, got '{val}'")
        if self.product not in ("MIS", "NRML"):
            raise ValueError(
                f"product must be 'MIS' or 'NRML', got '{self.product}'"
            )
        if self.strike_selection_mode not in ("DELTA", "PREMIUM"):
            raise ValueError(
                f"strike_selection_mode must be 'DELTA' or 'PREMIUM', got '{self.strike_selection_mode}'"
            )
        if not (0.05 <= self.target_delta <= 0.95):
            raise ValueError(
                f"target_delta must be between 0.05 and 0.95, got {self.target_delta}"
            )
        return self

    @property
    def entry_cutoff_hhmm(self) -> tuple[int, int]:
        h, m = self.entry_cutoff_time.split(":")
        return int(h), int(m)

    @property
    def eod_exit_hhmm(self) -> tuple[int, int]:
        h, m = self.eod_exit_time.split(":")
        return int(h), int(m)


# Singleton getter — imported or instantiated when needed
def get_settings(yaml_path: str = SETTINGS_YML_PATH) -> Settings:
    return Settings.load(yaml_path=yaml_path)

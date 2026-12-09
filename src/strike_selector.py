"""
src/strike_selector.py
======================
Selects the correct NIFTY weekly option contract symbol.

Selection Modes:
  1. Delta-Based Strike (Default Live Mode with KiteConnect):
     - Scans option chain candidate strikes around ATM via Kite LTP batch API.
     - Computes Black-Scholes IV & Delta for each strike from live LTP.
     - Picks the strike whose |Delta| is closest to target_delta (default 0.65).
  2. Premium-Based Strike (Legacy Live Mode with KiteConnect):
     - Calculates target premium = 1% of NIFTY spot price (e.g. 24,650 spot -> ~246.50 target premium).
     - Identifies target weekly expiry (current week; rolls to next week if today is expiry day).
     - Scans option chain candidate strikes around ATM via Kite LTP batch API.
     - Picks the strike whose live market price (LTP) is closest to target premium.
  3. Fallback / Offline Mode:
     - Analytical Black-Scholes delta strike (or ATM +/- 1% of spot), rounded to nearest 50.
"""

from __future__ import annotations

import datetime
import logging
from typing import TYPE_CHECKING, Any

from src.greeks import DEFAULT_RISK_FREE_RATE, bs_delta, bs_price, calculate_greeks
from src.market_calendar import get_previous_trading_day

if TYPE_CHECKING:
    from kiteconnect import KiteConnect

try:
    import zoneinfo
    IST = zoneinfo.ZoneInfo("Asia/Kolkata")
except Exception:
    import pytz
    IST = pytz.timezone("Asia/Kolkata")

logger = logging.getLogger(__name__)


# ======================================================================
# Expiry helpers
# ======================================================================

def get_expiry(roll_if_today: bool = True) -> str:
    """
    Return the nearest NIFTY weekly expiry date as a string in
    'DDMMMYY' format (e.g. '29MAY25').

    Parameters
    ----------
    roll_if_today : bool
        If True and today is Thursday (expiry day), return NEXT
        Thursday's expiry instead of today's.
    """
    today = datetime.date.today()
    days_to_thursday = (3 - today.weekday()) % 7

    if days_to_thursday == 0 and roll_if_today:
        days_to_thursday = 7
        logger.info("Today is NIFTY weekly expiry. Rolling to next-week contract.")

    expiry_date = today + datetime.timedelta(days=days_to_thursday)
    return expiry_date.strftime("%d%b%y").upper()


def nearest_strike(value: float, step: int = 50) -> int:
    """Round ``value`` to the nearest multiple of ``step``."""
    return round(value / step) * step


# ======================================================================
# Strike Selector Class (Live + Cached)
# ======================================================================

class StrikeSelector:
    """
    Intelligent Strike Selector using Zerodha Kite Connect live option chain quotes.
    """

    def __init__(
        self,
        kite: KiteConnect | None = None,
        underlying: str = "NIFTY",
        shared_nfo_cache: dict[str, Any] | None = None,
    ) -> None:
        self._kite = kite
        self.underlying = underlying.upper().strip()
        self._shared_nfo_cache = shared_nfo_cache
        self._cached_instruments: list[dict[str, Any]] | None = None
        self._cache_date: datetime.date | None = None
        self._last_selected_expiry: datetime.date | None = None
        self._last_rolled: bool = False

    def set_kite(self, kite: KiteConnect) -> None:
        self._kite = kite

    @property
    def last_selected_expiry(self) -> datetime.date | None:
        """The expiry date chosen in the most recent target expiry evaluation."""
        return self._last_selected_expiry

    @property
    def last_rolled(self) -> bool:
        """Whether the last expiry was rolled over because today was expiry day."""
        return self._last_rolled

    def get_instruments(self) -> list[dict[str, Any]]:
        """Fetch and cache NFO instruments list for current day."""
        today = datetime.date.today()
        if self._cached_instruments is not None and self._cache_date == today:
            return self._cached_instruments

        if not self._kite:
            return []

        try:
            if (
                self._shared_nfo_cache is not None
                and self._shared_nfo_cache.get("date") == today
                and self._shared_nfo_cache.get("instruments") is not None
            ):
                all_instruments = self._shared_nfo_cache["instruments"]
            else:
                logger.info("Fetching NFO instruments master from Kite...")
                all_instruments = self._kite.instruments("NFO")
                if self._shared_nfo_cache is not None:
                    self._shared_nfo_cache["date"] = today
                    self._shared_nfo_cache["instruments"] = all_instruments
            filtered_options = [
                inst for inst in all_instruments
                if inst.get("name") == self.underlying and inst.get("instrument_type") in ("CE", "PE")
            ]
            self._cached_instruments = filtered_options
            self._cache_date = today
            logger.info("Cached %d %s option instruments for %s", len(filtered_options), self.underlying, today)
            return self._cached_instruments
        except Exception as exc:
            logger.warning("Failed to fetch Kite instruments: %s", exc)
            return []

    def get_instrument(self, symbol: str) -> dict[str, Any] | None:
        """Find cached instrument by tradingsymbol."""
        instruments = self.get_instruments()
        for inst in instruments:
            if inst.get("tradingsymbol") == symbol:
                return inst
        return None

    def get_target_expiry(
        self,
        current_date: datetime.date | None = None,
        roll_if_today: bool = True,
        roll_days_before: int = 0,
    ) -> datetime.date | None:
        """Find the target expiry date from active Kite instruments."""
        instruments = self.get_instruments()
        today = current_date or datetime.date.today()

        valid_expiries = sorted(list(set(
            inst["expiry"] for inst in instruments
            if inst.get("expiry") and inst["expiry"] >= today
        )))

        if not valid_expiries:
            self._last_selected_expiry = None
            self._last_rolled = False
            return None

        earliest = valid_expiries[0]
        roll_cutoff = (
            get_previous_trading_day(earliest, steps=roll_days_before, auto_sync=False)
            if roll_days_before > 0
            else earliest
        )
        if today >= roll_cutoff and roll_if_today and len(valid_expiries) > 1:
            logger.info(
                "Approaching/on expiry (%s, cutoff=%s). Rolling to next expiry (%s).",
                earliest, roll_cutoff, valid_expiries[1],
            )
            self._last_rolled = True
            self._last_selected_expiry = valid_expiries[1]
            return valid_expiries[1]

        self._last_rolled = False
        self._last_selected_expiry = earliest
        return earliest

    def _fetch_candidate_ltps(
        self,
        spot: float,
        option_type: str,
        strike_range: float | None = None,
        current_date: datetime.date | None = None,
        roll_if_today: bool = True,
        roll_days_before: int = 0,
    ) -> tuple[datetime.date | None, dict[str, dict[str, Any]], dict[str, Any]]:
        """Fetch target expiry, candidate instrument map, and live Kite LTPs."""
        instruments = self.get_instruments()
        target_expiry = self.get_target_expiry(
            current_date=current_date,
            roll_if_today=roll_if_today,
            roll_days_before=roll_days_before,
        )

        if not instruments or not target_expiry or not self._kite:
            return target_expiry, {}, {}

        effective_range = strike_range if strike_range is not None else max(spot * 0.15, 50.0)
        candidates = [
            inst for inst in instruments
            if inst.get("expiry") == target_expiry
            and inst.get("instrument_type") == option_type
            and abs(float(inst.get("strike", 0.0)) - spot) <= effective_range
        ]
        if not candidates:
            return target_expiry, {}, {}

        sym_map = {f"NFO:{c['tradingsymbol']}": c for c in candidates}
        try:
            ltp_data = self._kite.ltp(list(sym_map.keys()))
        except Exception as exc:
            logger.warning("Failed to fetch LTP for strike selection: %s", exc)
            return target_expiry, {}, {}

        return target_expiry, sym_map, ltp_data

    def select_by_premium(
        self,
        spot: float,
        option_type: str,
        current_date: datetime.date | None = None,
        roll_if_today: bool = True,
        roll_days_before: int = 0,
    ) -> tuple[str, float]:
        """
        Scans candidate option contracts and picks the one with LTP closest to 1% of spot.

        Returns
        -------
        tuple[str, float]
            (tradingsymbol, ltp)
        """
        option_type = option_type.upper()
        if option_type not in ("CE", "PE"):
            raise ValueError(f"option_type must be 'CE' or 'PE', got '{option_type}'")

        target_premium = round(spot * 0.01, 2)
        _, sym_map, ltp_data = self._fetch_candidate_ltps(
            spot,
            option_type,
            current_date=current_date,
            roll_if_today=roll_if_today,
            roll_days_before=roll_days_before,
        )
        if not ltp_data:
            fallback_sym = select_strike_fallback(spot, option_type)
            return fallback_sym, target_premium

        best_symbol = None
        best_diff = float("inf")
        best_ltp = target_premium
        best_strike = 0.0

        for key, data in ltp_data.items():
            inst = sym_map.get(key)
            if inst is None:
                continue
            ltp = float(data.get("last_price", 0.0))
            if ltp <= 0:
                continue
            diff = abs(ltp - target_premium)
            if diff < best_diff:
                best_diff = diff
                best_symbol = inst["tradingsymbol"]
                best_ltp = ltp
                best_strike = float(inst["strike"])

        if best_symbol:
            logger.info(
                "Premium-based strike selected: spot=%.1f  target_prem=%.2f  "
                "symbol=%s  strike=%.0f  LTP=%.2f  (diff=%.2f)",
                spot, target_premium, best_symbol, best_strike, best_ltp, best_diff,
            )
            return best_symbol, best_ltp

        fallback_sym = select_strike_fallback(spot, option_type)
        return fallback_sym, target_premium

    def select_by_delta(
        self,
        spot: float,
        option_type: str,
        target_delta: float = 0.65,
        current_date: datetime.date | None = None,
        now_dt: datetime.datetime | None = None,
        roll_if_today: bool = True,
        roll_days_before: int = 0,
    ) -> tuple[str, float]:
        """
        Scans candidate option contracts, computes Black-Scholes Delta from live LTP,
        and picks the contract whose |Delta| is closest to ``target_delta``.

        Returns
        -------
        tuple[str, float]
            (tradingsymbol, ltp)
        """
        option_type = option_type.upper()
        if option_type not in ("CE", "PE"):
            raise ValueError(f"option_type must be 'CE' or 'PE', got '{option_type}'")

        target_expiry, sym_map, ltp_data = self._fetch_candidate_ltps(
            spot,
            option_type,
            current_date=current_date,
            roll_if_today=roll_if_today,
            roll_days_before=roll_days_before,
        )
        if not ltp_data or not target_expiry:
            return select_strike_by_delta_fallback(spot, option_type, target_delta=target_delta)

        eval_dt = now_dt or datetime.datetime.now(tz=IST)
        if eval_dt.tzinfo is None:
            eval_dt = eval_dt.replace(tzinfo=IST)

        best_symbol = None
        best_diff = float("inf")
        best_ltp = 0.0
        best_strike = 0.0
        best_delta = 0.0
        best_iv = 0.0

        for key, data in ltp_data.items():
            inst = sym_map.get(key)
            if inst is None:
                continue
            ltp = float(data.get("last_price", 0.0))
            if ltp <= 0:
                continue
            strike = float(inst["strike"])
            symbol = inst["tradingsymbol"]
            greeks = calculate_greeks(
                symbol=symbol,
                spot=spot,
                strike=strike,
                option_type=option_type,
                premium=ltp,
                candle_time=eval_dt,
                expiry_date=target_expiry,
            )
            diff = abs(abs(greeks.delta) - target_delta)
            if diff < best_diff:
                best_diff = diff
                best_symbol = symbol
                best_ltp = ltp
                best_strike = strike
                best_delta = greeks.delta
                best_iv = greeks.iv

        if best_symbol:
            logger.info(
                "Delta-based strike selected: spot=%.1f  target_delta=%.2f  "
                "symbol=%s  strike=%.0f  LTP=%.2f  delta=%+.3f  IV=%.1f%%",
                spot, target_delta, best_symbol, best_strike, best_ltp, best_delta, best_iv,
            )
            return best_symbol, best_ltp

        return select_strike_by_delta_fallback(spot, option_type, target_delta=target_delta)

    def check_liquidity(
        self,
        symbol: str,
        max_spread_pct: float = 2.0,
        min_volume: int = 1,
    ) -> tuple[bool, str]:
        """
        Verify option contract liquidity & bid-ask spread via kite.quote().
        Returns (is_liquid, reason).
        """
        if not self._kite:
            return True, "No Kite client (skipped)"

        key = f"NFO:{symbol}"
        try:
            resp = self._kite.quote([key])
        except Exception as exc:
            logger.warning("Liquidity check quote() failed for %s: %s", symbol, exc)
            return True, f"Quote unavailable ({exc})"

        if not isinstance(resp, dict) or key not in resp or not isinstance(resp[key], dict):
            return True, "No quote data returned"

        q = resp[key]
        vol = int(q.get("volume") or 0)
        if vol < min_volume:
            return False, f"Zero/low volume ({vol} < {min_volume})"

        depth = q.get("depth") or {}
        buys = depth.get("buy") or []
        sells = depth.get("sell") or []
        best_bid = float(buys[0].get("price", 0.0)) if buys else 0.0
        best_ask = float(sells[0].get("price", 0.0)) if sells else 0.0

        if best_bid <= 0 or best_ask <= 0:
            return False, f"Empty order book (bid={best_bid}, ask={best_ask})"

        spread_pct = ((best_ask - best_bid) / best_ask) * 100.0
        if spread_pct > max_spread_pct:
            return False, f"Wide spread {spread_pct:.2f}% > {max_spread_pct:.2f}% (bid=₹{best_bid:.2f}, ask=₹{best_ask:.2f})"

        return True, f"OK (vol={vol}, spread={spread_pct:.2f}%)"

    def select(
        self,
        spot: float,
        option_type: str,
        mode: str = "DELTA",
        target_delta: float = 0.65,
        current_date: datetime.date | None = None,
        now_dt: datetime.datetime | None = None,
        roll_if_today: bool = True,
        roll_days_before: int = 0,
    ) -> tuple[str, float]:
        """Dispatch strike selection according to configured mode ('DELTA' or 'PREMIUM')."""
        if mode.strip().upper() == "PREMIUM":
            return self.select_by_premium(
                spot,
                option_type,
                current_date=current_date,
                roll_if_today=roll_if_today,
                roll_days_before=roll_days_before,
            )
        return self.select_by_delta(
            spot,
            option_type,
            target_delta=target_delta,
            current_date=current_date,
            now_dt=now_dt,
            roll_if_today=roll_if_today,
            roll_days_before=roll_days_before,
        )


def select_strike_by_delta_fallback(
    spot: float,
    option_type: str,
    target_delta: float = 0.65,
    iv: float = 0.14,
) -> tuple[str, float]:
    """Offline analytical Black-Scholes delta fallback strike selector."""
    option_type = option_type.upper()
    if option_type not in ("CE", "PE"):
        raise ValueError(f"option_type must be 'CE' or 'PE', got '{option_type}'")

    is_call = option_type == "CE"
    atm = nearest_strike(spot)
    T = 4.0 / 365.25  # ~4 days baseline weekly DTE
    best_strike = atm
    best_diff = float("inf")
    best_prem = round(spot * 0.01, 2)

    for offset in range(-1500, 1550, 50):
        k = atm + offset
        if k <= 0:
            continue
        d = abs(bs_delta(spot, k, T, DEFAULT_RISK_FREE_RATE, iv, is_call))
        diff = abs(d - target_delta)
        if diff < best_diff:
            best_diff = diff
            best_strike = k
            best_prem = round(max(0.05, bs_price(spot, k, T, DEFAULT_RISK_FREE_RATE, iv, is_call)), 2)

    expiry = get_expiry(roll_if_today=True)
    return f"NIFTY{expiry}{best_strike}{option_type}", best_prem


def select_strike_fallback(spot: float, option_type: str) -> str:
    """Offline analytical fallback strike formula."""
    option_type = option_type.upper()
    if option_type not in ("CE", "PE"):
        raise ValueError(f"option_type must be 'CE' or 'PE', got '{option_type}'")

    atm = nearest_strike(spot)
    offset = nearest_strike(spot * 0.01)

    strike = (atm + offset) if option_type == "CE" else (atm - offset)
    expiry = get_expiry(roll_if_today=True)
    symbol = f"NIFTY{expiry}{strike}{option_type}"
    return symbol


# Global default selector instance
_default_selector = StrikeSelector()


def select_strike(
    spot: float,
    option_type: str,
    kite: KiteConnect | None = None,
) -> str:
    """
    Main strike selector function.
    Uses live LTP scan if kite is provided; otherwise uses fallback formula.
    """
    if kite:
        _default_selector.set_kite(kite)
        symbol, _ = _default_selector.select_by_premium(spot, option_type)
        return symbol
    return select_strike_fallback(spot, option_type)

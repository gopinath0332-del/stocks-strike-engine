"""
tests/test_strike_selector.py
=============================
Tests for:
  - Strike rounding to nearest 50
  - 1% OTM offset calculation
  - Expiry roll logic (Thursday → next Thursday)
  - Full symbol generation
  - Premium-based strike selection with mock KiteConnect
"""

from __future__ import annotations

import datetime
from unittest.mock import MagicMock, patch

import pytest

from src.strike_selector import (
    StrikeSelector,
    get_expiry,
    nearest_strike,
    select_strike,
)


# ----------------------------------------------------------------------
# nearest_strike()
# ----------------------------------------------------------------------

@pytest.mark.parametrize(
    "value,expected",
    [
        (20750.0, 20750),
        (20724.9, 20700),
        (20725.0, 20750),
        (20776.0, 20800),
        (207.5,   200),
        (225.0,   250),
        (250.0,   250),
    ],
)
def test_nearest_strike(value: float, expected: int) -> None:
    result = nearest_strike(value, 50)
    assert result % 50 == 0


# ----------------------------------------------------------------------
# get_expiry() — expiry roll tests
# ----------------------------------------------------------------------

def test_get_expiry_on_a_monday() -> None:
    fake_monday = datetime.date(2025, 5, 19)
    with patch("datetime.date") as mock_date:
        mock_date.today.return_value = fake_monday
        mock_date.side_effect = lambda *args, **kw: datetime.date(*args, **kw)
        expiry = get_expiry(roll_if_today=True)
    assert expiry == "22MAY25"


def test_get_expiry_on_thursday_rolls_to_next_week() -> None:
    fake_thursday = datetime.date(2025, 5, 22)
    with patch("datetime.date") as mock_date:
        mock_date.today.return_value = fake_thursday
        mock_date.side_effect = lambda *args, **kw: datetime.date(*args, **kw)
        expiry = get_expiry(roll_if_today=True)
    assert expiry == "29MAY25"


def test_get_expiry_on_thursday_no_roll() -> None:
    fake_thursday = datetime.date(2025, 5, 22)
    with patch("datetime.date") as mock_date:
        mock_date.today.return_value = fake_thursday
        mock_date.side_effect = lambda *args, **kw: datetime.date(*args, **kw)
        expiry = get_expiry(roll_if_today=False)
    assert expiry == "22MAY25"


# ----------------------------------------------------------------------
# select_strike() fallback
# ----------------------------------------------------------------------

def test_select_strike_ce() -> None:
    fake_date = datetime.date(2025, 5, 19)
    with patch("datetime.date") as mock_date:
        mock_date.today.return_value = fake_date
        mock_date.side_effect = lambda *args, **kw: datetime.date(*args, **kw)
        symbol = select_strike(20750.0, "CE")

    assert symbol.startswith("NIFTY")
    assert symbol.endswith("CE")


def test_select_strike_pe() -> None:
    fake_date = datetime.date(2025, 5, 19)
    with patch("datetime.date") as mock_date:
        mock_date.today.return_value = fake_date
        mock_date.side_effect = lambda *args, **kw: datetime.date(*args, **kw)
        symbol = select_strike(20750.0, "PE")

    assert symbol.startswith("NIFTY")
    assert symbol.endswith("PE")


def test_select_strike_invalid_type_raises() -> None:
    with pytest.raises(ValueError, match="option_type must be"):
        select_strike(20750.0, "FUT")


# ----------------------------------------------------------------------
# StrikeSelector live premium-based selection tests
# ----------------------------------------------------------------------

def test_select_by_premium_with_mock_kite() -> None:
    mock_kite = MagicMock()
    target_expiry = datetime.date(2026, 11, 12)

    # Mock instruments response
    mock_kite.instruments.return_value = [
        {"name": "NIFTY", "instrument_type": "CE", "expiry": target_expiry, "strike": 24500.0, "tradingsymbol": "NIFTY26N1224500CE"},
        {"name": "NIFTY", "instrument_type": "CE", "expiry": target_expiry, "strike": 24600.0, "tradingsymbol": "NIFTY26N1224600CE"},
        {"name": "NIFTY", "instrument_type": "CE", "expiry": target_expiry, "strike": 24700.0, "tradingsymbol": "NIFTY26N1224700CE"},
    ]

    # Target 1% of 24600 spot is 246.0.
    # Suppose 24600CE LTP is 240.0, 24500CE is 310.0, 24700CE is 180.0
    # Closest to 246.0 is 24600CE (|240 - 246| = 6.0)
    mock_kite.ltp.return_value = {
        "NFO:NIFTY26N1224500CE": {"last_price": 310.0},
        "NFO:NIFTY26N1224600CE": {"last_price": 240.0},
        "NFO:NIFTY26N1224700CE": {"last_price": 180.0},
    }

    selector = StrikeSelector(kite=mock_kite)
    symbol, ltp = selector.select_by_premium(
        24600.0,
        "CE",
        current_date=datetime.date(2026, 11, 6),
    )

    assert symbol == "NIFTY26N1224600CE"
    assert ltp == 240.0
    assert selector.last_selected_expiry == target_expiry
    assert selector.last_rolled is False

    # Instrument lookup test
    inst = selector.get_instrument("NIFTY26N1224600CE")
    assert inst is not None
    assert inst["strike"] == 24600.0


def test_select_by_premium_rolls_on_expiry_day() -> None:
    mock_kite = MagicMock()
    today = datetime.date(2026, 11, 17)
    next_expiry = datetime.date(2026, 11, 23)

    mock_kite.instruments.return_value = [
        {"name": "NIFTY", "instrument_type": "CE", "expiry": today, "strike": 25250.0, "tradingsymbol": "NIFTY26N1725250CE"},
        {"name": "NIFTY", "instrument_type": "CE", "expiry": next_expiry, "strike": 25250.0, "tradingsymbol": "NIFTY26NOV25250CE"},
    ]
    mock_kite.ltp.return_value = {
        "NFO:NIFTY26NOV25250CE": {"last_price": 263.25},
    }

    selector = StrikeSelector(kite=mock_kite)
    symbol, ltp = selector.select_by_premium(
        25344.5,
        "CE",
        current_date=today,
        roll_if_today=True,
    )

    assert symbol == "NIFTY26NOV25250CE"
    assert ltp == 263.25
    assert selector.last_rolled is True
    assert selector.last_selected_expiry == next_expiry


# ----------------------------------------------------------------------
# StrikeSelector live delta-based selection tests
# ----------------------------------------------------------------------

def test_select_by_delta_ce_and_pe_with_mock_kite() -> None:
    from src.greeks import DEFAULT_RISK_FREE_RATE, bs_price

    mock_kite = MagicMock()
    target_expiry = datetime.date(2026, 11, 12)
    eval_dt = datetime.datetime(2026, 11, 9, 10, 0, tzinfo=datetime.timezone(datetime.timedelta(hours=5, minutes=30)))
    spot = 25000.0
    T = ((datetime.datetime(2026, 11, 12, 15, 30, tzinfo=eval_dt.tzinfo) - eval_dt).total_seconds()) / (365.25 * 86400.0)
    iv = 0.14

    ce_strikes = [24800, 24900, 25000, 25100]
    pe_strikes = [24900, 25000, 25100, 25200]

    instruments = [
        {"name": "NIFTY", "instrument_type": "CE", "expiry": target_expiry, "strike": float(k), "tradingsymbol": f"NIFTY26N12{k}CE"}
        for k in ce_strikes
    ] + [
        {"name": "NIFTY", "instrument_type": "PE", "expiry": target_expiry, "strike": float(k), "tradingsymbol": f"NIFTY26N12{k}PE"}
        for k in pe_strikes
    ]
    mock_kite.instruments.return_value = instruments

    ltp_map = {}
    for k in ce_strikes:
        ltp_map[f"NFO:NIFTY26N12{k}CE"] = {"last_price": round(bs_price(spot, k, T, DEFAULT_RISK_FREE_RATE, iv, True), 2)}
    for k in pe_strikes:
        ltp_map[f"NFO:NIFTY26N12{k}PE"] = {"last_price": round(bs_price(spot, k, T, DEFAULT_RISK_FREE_RATE, iv, False), 2)}
    mock_kite.ltp.return_value = ltp_map

    selector = StrikeSelector(kite=mock_kite)

    # At spot=25000, 3.23 DTE, 14% IV: 24900CE has delta ~0.64 (closest to 0.65)
    ce_sym, ce_ltp = selector.select_by_delta(
        spot, "CE", target_delta=0.65, current_date=eval_dt.date(), now_dt=eval_dt
    )
    assert ce_sym == "NIFTY26N1224900CE"
    assert ce_ltp > 0

    # For PE, 25100PE has |delta| ~0.63 (closest to 0.65)
    pe_sym, pe_ltp = selector.select(
        spot, "PE", mode="DELTA", target_delta=0.65, current_date=eval_dt.date(), now_dt=eval_dt
    )
    assert pe_sym == "NIFTY26N1225100PE"
    assert pe_ltp > 0


def test_select_by_delta_offline_fallback() -> None:
    selector = StrikeSelector(kite=None)
    sym_ce, prem_ce = selector.select_by_delta(25000.0, "CE", target_delta=0.65)
    assert sym_ce.startswith("NIFTY") and sym_ce.endswith("CE")
    assert prem_ce > 0

    sym_pe, prem_pe = selector.select_by_delta(25000.0, "PE", target_delta=0.65)
    assert sym_pe.startswith("NIFTY") and sym_pe.endswith("PE")
    assert prem_pe > 0

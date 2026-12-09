"""
tests/test_discord_notifier.py
==============================
Unit tests for asynchronous DiscordNotifier worker and queue.
"""

from unittest.mock import MagicMock, patch
import time
from datetime import datetime, timezone, timedelta
import pytest

from src.discord_notifier import DiscordNotifier

IST = timezone(timedelta(hours=5, minutes=30))


def test_notifier_empty_url_is_noop():
    notifier = DiscordNotifier(webhook_url="")
    # Should not start worker thread
    assert notifier._worker_thread is None
    # Method calls should be immediate no-ops
    notifier.info("Test message")
    notifier.flush()
    notifier.stop()


def test_notifier_delivers_asynchronously():
    mock_resp = MagicMock()
    mock_resp.status_code = 204

    with patch("requests.Session.post", return_value=mock_resp) as mock_post:
        notifier = DiscordNotifier(
            webhook_url="https://discord.com/api/webhooks/mock/test",
            live_order_placement=False,
        )

        t_start = time.perf_counter()
        notifier.info("Hello async world!")
        elapsed = time.perf_counter() - t_start

        # Enqueuing must return immediately (< 50ms)
        assert elapsed < 0.05

        # Flush to wait for background thread to post
        notifier.flush(timeout=2.0)
        notifier.stop(timeout=1.0)

        mock_post.assert_called_once()
        call_kwargs = mock_post.call_args[1]
        assert "embeds" in call_kwargs["json"]
        assert call_kwargs["json"]["embeds"][0]["title"] == "ℹ️ System Notification"


def test_notifier_handles_http_error_gracefully():
    # If requests.post raises an exception, the caller is unaffected
    with patch("requests.Session.post", side_effect=RuntimeError("Connection reset by peer")):
        notifier = DiscordNotifier(webhook_url="https://discord.com/api/webhooks/mock/test")

        notifier.error("Something went wrong")
        notifier.flush(timeout=2.0)
        notifier.stop(timeout=1.0)
        # Background worker caught exception, caller thread does not crash


def test_notifier_rate_limit_backoff():
    rate_limit_resp = MagicMock()
    rate_limit_resp.status_code = 429
    rate_limit_resp.json.return_value = {"retry_after": 0.05}

    success_resp = MagicMock()
    success_resp.status_code = 200

    with patch("requests.Session.post", side_effect=[rate_limit_resp, success_resp]) as mock_post:
        notifier = DiscordNotifier(webhook_url="https://discord.com/api/webhooks/mock/test")

        notifier.info("Rate limit test")
        notifier.flush(timeout=2.0)
        notifier.stop(timeout=1.0)

        # Worker retried after backoff
        assert mock_post.call_count == 2


def test_morning_briefing_embed_format():
    mock_resp = MagicMock()
    mock_resp.status_code = 200

    with patch("requests.Session.post", return_value=mock_resp) as mock_post:
        notifier = DiscordNotifier(webhook_url="https://discord.com/api/webhooks/mock/test")

        notifier.morning_briefing(
            user_id="tql221",
            mode="SIMULATION",
            lot_size=65,
            timeframe=5,
            entry_cutoff="14:45",
            eod_exit="15:00",
            available_cash=125000.50,
            prev_close=24500.0,
            pivot=24520.0,
            r1=24600.0,
            s1=24450.0,
        )

        notifier.flush(timeout=2.0)
        notifier.stop(timeout=1.0)

        mock_post.assert_called_once()
        embed = mock_post.call_args[1]["json"]["embeds"][0]
        assert embed["title"] == "🛡️ Stocks Strike Engine — System Armed & Ready"
        field_dict = {f["name"]: f["value"] for f in embed["fields"]}
        assert "tql221" in field_dict["Broker Auth"]
        assert "125,000.50" in field_dict["Cash Available"]
        assert "24,520.00" in field_dict["Daily Pivots"]
        assert "5m Candle Builder Armed" in field_dict["Execution Parameters"]


def test_eod_summary_embed_format():
    mock_resp = MagicMock()
    mock_resp.status_code = 200

    with patch("requests.Session.post", return_value=mock_resp) as mock_post:
        notifier = DiscordNotifier(webhook_url="https://discord.com/api/webhooks/mock/test")

        notifier.eod_summary(
            date_str="2026-11-09",
            signals_evaluated=75,
            trades_taken_str="0 (No breakout met all 4 filter criteria)",
            day_range_str="₹24,520.00 – ₹24,780.00",
            next_session_str="tomorrow 08:50 AM IST",
        )

        notifier.flush(timeout=2.0)
        notifier.stop(timeout=1.0)

        mock_post.assert_called_once()
        embed = mock_post.call_args[1]["json"]["embeds"][0]
        assert embed["title"] == "📊 Stocks Strike Engine — EOD Session Summary"
        field_dict = {f["name"]: f["value"] for f in embed["fields"]}
        assert field_dict["Date"] == "2026-11-09"
        assert field_dict["Market Status"] == "Closed (15:30 IST)"
        assert field_dict["Signals Evaluated"] == "75 candles"
        assert "No breakout met all 4 filter criteria" in field_dict["Trades Taken"]
        assert "₹24,520.00 – ₹24,780.00" in field_dict["Day Range"]
        assert "tomorrow 08:50 AM IST" in field_dict["Bot Status"]


def test_auth_success_embed_format():
    mock_resp = MagicMock()
    mock_resp.status_code = 200

    with patch("requests.Session.post", return_value=mock_resp) as mock_post:
        notifier = DiscordNotifier(webhook_url="https://discord.com/api/webhooks/mock/test")

        notifier.auth_success(
            user_id="TQL221",
            message="Daily access token generated and saved to .env",
            service_status="Restarting nifty-strike-engine service",
        )

        notifier.flush(timeout=2.0)
        notifier.stop(timeout=1.0)

        mock_post.assert_called_once()
        embed = mock_post.call_args[1]["json"]["embeds"][0]
        assert embed["title"] == "🔑 Zerodha Morning Authentication Successful"
        field_dict = {f["name"]: f["value"] for f in embed["fields"]}
        assert "TQL221" in field_dict["Broker User ID"]
        assert "Success ✅" in field_dict["Auth Status"]
        assert "Daily access token generated and saved to .env" in field_dict["Token Storage"]
        assert "Restarting nifty-strike-engine service" in field_dict["Engine Action"]


def test_auth_failure_embed_format():
    mock_resp = MagicMock()
    mock_resp.status_code = 200

    with patch("requests.Session.post", return_value=mock_resp) as mock_post:
        notifier = DiscordNotifier(webhook_url="https://discord.com/api/webhooks/mock/test")

        notifier.auth_failure(
            user_id="TQL221",
            error="Step 1 (Credentials) rejected by Kite: Invalid password",
        )

        notifier.flush(timeout=2.0)
        notifier.stop(timeout=1.0)

        mock_post.assert_called_once()
        embed = mock_post.call_args[1]["json"]["embeds"][0]
        assert embed["title"] == "❌ Zerodha Morning Authentication Failed"
        field_dict = {f["name"]: f["value"] for f in embed["fields"]}
        assert "TQL221" in field_dict["Broker User ID"]
        assert "Failed ❌" in field_dict["Auth Status"]
        assert "Invalid password" in field_dict["Error Details"]


def test_ce_entry_embed_format_with_expiry():
    mock_resp = MagicMock()
    mock_resp.status_code = 200

    with patch("requests.Session.post", return_value=mock_resp) as mock_post:
        notifier = DiscordNotifier(webhook_url="https://discord.com/api/webhooks/mock/test")

        notifier.ce_entry(
            symbol="NIFTY26NOV25250CE",
            strike=25250,
            spot=25344.45,
            qty=65,
            candle_time=datetime(2026, 11, 17, 9, 15, tzinfo=IST),
            rsi=78.3,
            upper_bb=25293.32,
            r1=25337.67,
            entry_price=263.25,
            iv=14.8,
            delta=0.602,
            expiry="23-Nov-2026 (Rolled - Next Expiry)",
        )

        notifier.flush(timeout=2.0)
        notifier.stop(timeout=1.0)

        mock_post.assert_called_once()
        embed = mock_post.call_args[1]["json"]["embeds"][0]
        assert embed["title"] == "🚀 Long CE Position Opened (Call Buy)"
        field_dict = {f["name"]: f["value"] for f in embed["fields"]}
        assert field_dict["Contract"] == "NIFTY26NOV25250CE"
        assert field_dict["Expiry"] == "23-Nov-2026 (Rolled - Next Expiry)"
        assert "25,344.45" in field_dict["Underlying Spot"]
        assert "263.25" in field_dict["Entry Premium"]
        assert "14.8%" in field_dict["Greeks (IV / Delta)"]


def test_discord_error_log_handler_forwards_errors_only():
    import logging
    from src.discord_notifier import DiscordErrorLogHandler

    mock_notifier = MagicMock()
    handler = DiscordErrorLogHandler(mock_notifier)

    # ERROR record from application logger -> forwarded
    err_rec = logging.LogRecord(
        name="src.stock_session_manager",
        level=logging.ERROR,
        pathname="stock_session_manager.py",
        lineno=331,
        msg="HTTP historical_data failed for %s: %s",
        args=("DIVISLAB", "Incorrect `api_key` or `access_token`."),
        exc_info=None,
    )
    handler.handle(err_rec)
    mock_notifier.error.assert_called_once()
    sent_msg = mock_notifier.error.call_args[0][0]
    assert "DIVISLAB" in sent_msg
    assert "Incorrect `api_key` or `access_token`." in sent_msg

    # WARNING record -> ignored (handler level is ERROR)
    mock_notifier.reset_mock()
    warn_rec = logging.LogRecord(
        name="src.stock_session_manager",
        level=logging.WARNING,
        pathname="stock_session_manager.py",
        lineno=100,
        msg="Minor warning",
        args=(),
        exc_info=None,
    )
    handler.handle(warn_rec)
    mock_notifier.error.assert_not_called()

    # ERROR record from src.discord_notifier -> ignored to prevent recursion
    self_rec = logging.LogRecord(
        name="src.discord_notifier",
        level=logging.ERROR,
        pathname="discord_notifier.py",
        lineno=500,
        msg="Webhook failed",
        args=(),
        exc_info=None,
    )
    handler.handle(self_rec)
    mock_notifier.error.assert_not_called()


def test_mtm_update_embed_format():
    mock_resp = MagicMock()
    mock_resp.status_code = 200

    with patch("requests.Session.post", return_value=mock_resp) as mock_post:
        notifier = DiscordNotifier(webhook_url="https://discord.com/api/webhooks/mock/test")
        notifier.mtm_update(
            symbol="HAL26DEC5000CE",
            underlying="HAL",
            option_type="CE",
            qty=150,
            entry_price=180.0,
            current_ltp=210.0,
            unrealized_pnl=4500.0,
            roi_pct=16.67,
            context="Startup Restored",
            expiry="31-Dec-2026",
        )
        notifier.flush(timeout=2.0)
        notifier.stop(timeout=1.0)

        mock_post.assert_called_once()
        embed = mock_post.call_args[1]["json"]["embeds"][0]
        assert embed["title"] == "🟢 Startup Restored — Open Position MTM"
        assert embed["color"] == 0x10B981
        field_dict = {f["name"]: f["value"] for f in embed["fields"]}
        assert field_dict["Underlying"] == "HAL"
        assert "HAL26DEC5000CE" in field_dict["Contract"]
        assert "210.00" in field_dict["Current LTP"]
        assert "+4,500.00" in field_dict["Unrealized P&L"]
        assert "+16.7%" in field_dict["Unrealized P&L"]
        assert field_dict["Expiry"] == "31-Dec-2026"




"""Outbound Telegram notifications through the free Telegram Bot API."""

from __future__ import annotations

import os
import random
import time
from datetime import UTC, datetime
from typing import Any

import requests

from .security import AlertRateLimiter

_API_ROOT = "https://api.telegram.org"
_REQUEST_TIMEOUT = 10
_MAX_ATTEMPTS = 4
_MAX_BACKOFF_SECONDS = 8.0
_ALERT_LIMITER = AlertRateLimiter()


def send_telegram_alert(
    text: str,
    parse_mode: str | None = "Markdown",
    silent: bool = False,
) -> dict[str, Any]:
    """Send an owner alert with bounded retry/backoff or report dry-run status."""
    if not isinstance(text, str) or not text.strip():
        return {"ok": False, "status": "failed", "error": "Alert text must be non-empty."}
    if not _ALERT_LIMITER.allow(text):
        return {"ok": False, "status": "deduplicated", "error": "Alert cooldown/rate limit."}
    return _send_message(text, parse_mode=parse_mode, silent=silent)


def send_telegram_reply(text: str) -> dict[str, Any]:
    """Send an owner command response without applying alert deduplication."""
    if not isinstance(text, str) or not text.strip():
        return {"ok": False, "status": "failed", "error": "Reply text must be non-empty."}
    return _send_message(text, parse_mode=None, silent=False)


def _send_message(
    text: str,
    *,
    parse_mode: str | None,
    silent: bool,
) -> dict[str, Any]:
    env = os.environ
    token = env.get("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = env.get("OWNER_TELEGRAM_CHAT_ID", "").strip()
    if not chat_id:
        return {"ok": False, "status": "failed", "error": "OWNER_TELEGRAM_CHAT_ID is not set."}
    if env.get("TELEGRAM_DRY_RUN", "").strip().lower() == "true":
        print(f"[Telegram] DRY RUN: alert would be sent to configured owner ({len(text)} chars).")
        return {"ok": True, "status": "dry_run"}
    if not token:
        return {"ok": False, "status": "failed", "error": "TELEGRAM_BOT_TOKEN is not set."}

    payload: dict[str, Any] = {
        "chat_id": chat_id,
        "text": text,
        "disable_notification": bool(silent),
    }
    if parse_mode:
        payload["parse_mode"] = parse_mode
    endpoint = f"{_API_ROOT}/bot{token}/sendMessage"
    last_error = "Telegram API request failed."
    for attempt in range(_MAX_ATTEMPTS):
        try:
            response = requests.post(endpoint, json=payload, timeout=_REQUEST_TIMEOUT)
            if response.status_code == 429 or response.status_code >= 500:
                last_error = f"Telegram API returned HTTP {response.status_code}."
                if attempt + 1 < _MAX_ATTEMPTS:
                    time.sleep(_backoff(attempt, response))
                    continue
                return {"ok": False, "status": "failed", "error": last_error}
            if response.status_code >= 400:
                return {
                    "ok": False,
                    "status": "failed",
                    "error": f"Telegram API returned HTTP {response.status_code}.",
                }
            response.raise_for_status()
            body = response.json()
            if not isinstance(body, dict) or body.get("ok") is not True:
                description = body.get("description", "Telegram API rejected the message.") \
                    if isinstance(body, dict) else "Telegram API returned an invalid response."
                return {"ok": False, "status": "failed", "error": str(description)}
            return {
                "ok": True,
                "status": "sent",
                "message_id": body.get("result", {}).get("message_id")
                if isinstance(body.get("result"), dict)
                else None,
            }
        except requests.RequestException as exc:
            last_error = f"{type(exc).__name__}: {exc}"
            if attempt + 1 < _MAX_ATTEMPTS:
                time.sleep(_backoff(attempt))
                continue
        except (ValueError, TypeError) as exc:
            return {
                "ok": False,
                "status": "failed",
                "error": f"Invalid Telegram API response: {exc}",
            }
    return {"ok": False, "status": "failed", "error": last_error}


def _backoff(attempt: int, response=None) -> float:
    retry_after = None
    if response is not None:
        try:
            retry_after = float(response.headers.get("Retry-After", ""))
        except (TypeError, ValueError):
            retry_after = None
    if retry_after is not None:
        return min(max(retry_after, 0), _MAX_BACKOFF_SECONDS)
    return min((2**attempt) + random.uniform(0, 0.25), _MAX_BACKOFF_SECONDS)


def format_btcusd_alert(
    bias: str,
    confluence_score: float,
    entry_zone: str,
    stop_loss: str | float,
    take_profit: str | float,
    timestamp: str | datetime | None = None,
) -> str:
    """Format a concise BTCUSD SMC setup alert from caller-provided values."""
    if isinstance(timestamp, datetime):
        event_time = timestamp
        if event_time.tzinfo is None:
            event_time = event_time.replace(tzinfo=UTC)
        timestamp_text = event_time.isoformat()
    elif isinstance(timestamp, str) and timestamp.strip():
        timestamp_text = timestamp.strip()
    else:
        timestamp_text = datetime.now(UTC).isoformat(timespec="seconds")
    return (
        "*BTCUSD SMC setup*\n"
        f"*Bias:* {bias}\n"
        f"*Confluence:* {confluence_score:g}/100\n"
        f"*Entry zone:* {entry_zone}\n"
        f"*Stop-loss:* {stop_loss}\n"
        f"*Take-profit:* {take_profit}\n"
        f"*Time:* {timestamp_text}"
    )


__all__ = ["format_btcusd_alert", "send_telegram_alert", "send_telegram_reply"]

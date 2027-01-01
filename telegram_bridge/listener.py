"""Owner-only outbound long-poll listener for Telegram Bot API updates."""

from __future__ import annotations

import os
import threading
from collections.abc import Callable
from typing import Any

import requests

from .notifier import send_telegram_reply
from .security import authorize_chat_id, owner_chat_is_configured

_API_ROOT = "https://api.telegram.org"
_CONNECT_TIMEOUT = 10
_MAX_BACKOFF_SECONDS = 30.0


class TelegramListenerError(RuntimeError):
    """Raised when Telegram polling cannot be configured or returns bad data."""


def poll_once(
    command_handler: Callable[[str], Any],
    *,
    offset: int | None = None,
    timeout: int = 25,
) -> tuple[int | None, int]:
    """Poll one getUpdates batch, reject unauthorized chats, and dispatch text."""
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    if not token:
        raise TelegramListenerError("TELEGRAM_BOT_TOKEN is not set.")
    if not os.environ.get("OWNER_TELEGRAM_CHAT_ID", "").strip():
        raise TelegramListenerError("OWNER_TELEGRAM_CHAT_ID is not set.")
    if not callable(command_handler):
        raise TypeError("command_handler must be callable.")
    if isinstance(timeout, bool) or not isinstance(timeout, int) or not 0 <= timeout <= 50:
        raise ValueError("Telegram long-poll timeout must be an integer from 0 to 50 seconds.")

    params: dict[str, Any] = {"timeout": timeout, "allowed_updates": ["message"]}
    if offset is not None:
        params["offset"] = offset
    try:
        response = requests.get(
            f"{_API_ROOT}/bot{token}/getUpdates",
            params=params,
            timeout=(_CONNECT_TIMEOUT, timeout + _CONNECT_TIMEOUT),
        )
        response.raise_for_status()
        body = response.json()
    except requests.RequestException as exc:
        raise TelegramListenerError(f"Telegram getUpdates request failed: {exc}") from exc
    except ValueError as exc:
        raise TelegramListenerError(f"Telegram returned invalid JSON: {exc}") from exc
    if not isinstance(body, dict) or body.get("ok") is not True:
        description = body.get("description", "getUpdates returned an invalid response.") \
            if isinstance(body, dict) else "getUpdates returned an invalid response."
        raise TelegramListenerError(str(description))
    updates = body.get("result")
    if not isinstance(updates, list):
        raise TelegramListenerError("Telegram getUpdates result must be an array.")

    next_offset = offset
    processed = 0
    for update in updates:
        if not isinstance(update, dict):
            continue
        update_id = update.get("update_id")
        if isinstance(update_id, int) and not isinstance(update_id, bool):
            next_offset = max(next_offset or 0, update_id + 1)
        message = update.get("message")
        if not isinstance(message, dict):
            continue
        chat = message.get("chat")
        if not isinstance(chat, dict):
            continue
        chat_id = chat.get("id")
        if not authorize_chat_id(chat_id):
            continue
        text = message.get("text")
        if not isinstance(text, str) or not text.strip():
            continue
        processed += 1
        try:
            result = command_handler(text.strip())
            reply = _response_text(result)
        except Exception as exc:  # noqa: BLE001 - command callback is an isolation boundary
            print(f"[TelegramListener] Command handler failed: {type(exc).__name__}: {exc}")
            reply = "JARVIS could not process that command."
        response_result = send_telegram_reply(reply)
        if not response_result.get("ok"):
            print(
                "[TelegramListener] Reply was not sent: "
                f"{response_result.get('error', 'unknown Telegram API error')}"
            )
    return next_offset, processed


def run_listener(
    command_handler: Callable[[str], Any],
    stop_event: threading.Event | None = None,
    *,
    poll_timeout: int = 25,
    retry_delay: float = 1.0,
) -> None:
    """Long-poll until stopped; pass JARVIS's command dispatcher as the handler."""
    stop = stop_event or threading.Event()
    offset: int | None = None
    failures = 0
    while not stop.is_set():
        try:
            offset, _ = poll_once(command_handler, offset=offset, timeout=poll_timeout)
            failures = 0
        except TelegramListenerError as exc:
            failures += 1
            delay = min(retry_delay * (2 ** min(failures - 1, 5)), _MAX_BACKOFF_SECONDS)
            print(f"[TelegramListener] Poll failed; retrying in {delay:g}s: {exc}")
            stop.wait(delay)


def start_listener_if_configured(
    command_handler: Callable[[str], Any],
    stop_event: threading.Event | None = None,
    *,
    poll_timeout: int = 25,
) -> threading.Thread | None:
    """Start a daemon poller only when both owner credentials are configured."""
    if not os.environ.get("TELEGRAM_BOT_TOKEN", "").strip():
        return None
    if not owner_chat_is_configured():
        print(
            "[TelegramListener] Not started: set OWNER_TELEGRAM_CHAT_ID to a "
            "numeric private chat ID."
        )
        return None
    thread = threading.Thread(
        target=run_listener,
        args=(command_handler, stop_event),
        kwargs={"poll_timeout": poll_timeout},
        name="telegram-owner-listener",
        daemon=True,
    )
    thread.start()
    return thread


def _response_text(result: Any) -> str:
    if result is None:
        return "Command received."
    if isinstance(result, str):
        return result.strip() or "Command received."
    return str(result)


__all__ = [
    "TelegramListenerError",
    "poll_once",
    "run_listener",
    "start_listener_if_configured",
]

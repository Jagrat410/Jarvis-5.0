"""JARVIS action for sending owner-only Telegram alerts."""

from __future__ import annotations

from telegram_bridge.notifier import send_telegram_alert


def telegram_notify(parameters=None, **_context) -> str:
    if not isinstance(parameters, dict):
        return "Telegram alert was not sent: expected an object with a 'text' field."
    text = parameters.get("text")
    if not isinstance(text, str) or not text.strip():
        return "Telegram alert was not sent: 'text' must be non-empty."
    parse_mode = parameters.get("parse_mode", "Markdown")
    if parse_mode not in (None, "Markdown", "HTML"):
        return "Telegram alert was not sent: parse_mode must be Markdown, HTML, or null."
    silent = parameters.get("silent", False)
    if not isinstance(silent, bool):
        return "Telegram alert was not sent: 'silent' must be a boolean."

    result = send_telegram_alert(text, parse_mode=parse_mode, silent=silent)
    status = result.get("status")
    if status == "sent":
        return "Telegram alert sent successfully."
    if status == "dry_run":
        return "Telegram dry run completed; no alert was sent."
    if status == "deduplicated":
        return "Telegram alert suppressed by the duplicate/cooldown rate limit; it was not sent."
    return f"Telegram alert was not sent: {result.get('error', 'unknown error')}."


TOOL = {
    "name": "telegram_notify",
    "description": (
        "Send a text alert to the Telegram chat configured as OWNER_TELEGRAM_CHAT_ID. "
        "Requires TELEGRAM_BOT_TOKEN unless TELEGRAM_DRY_RUN=true. Does not send to "
        "arbitrary recipients. Duplicate/cooldown and burst-rate limits may suppress "
        "repeated alerts; the action reports whether a message was actually sent."
    ),
    "parameters": {
        "type": "OBJECT",
        "properties": {
            "text": {
                "type": "STRING",
                "description": "Non-empty alert text to send to the configured owner.",
            },
            "parse_mode": {
                "type": "STRING",
                "enum": ["Markdown", "HTML"],
                "description": "Optional Telegram formatting mode; defaults to Markdown.",
            },
            "silent": {
                "type": "BOOLEAN",
                "description": "Whether Telegram should send without a notification sound.",
            },
        },
        "required": ["text"],
    },
    "handler": telegram_notify,
    "tier": "extra",
    "brief": "Send an owner-only Telegram alert.",
}

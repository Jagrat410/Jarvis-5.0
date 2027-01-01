# Telegram Bridge

This package uses Telegram's free Bot API over outbound HTTPS only. It does not
open a public port, configure a webhook, or require ngrok.

Copy `.env.example` values into the process environment. Keep the bot token
private. `OWNER_TELEGRAM_CHAT_ID` must be the owner's private Telegram chat ID.
`TELEGRAM_DRY_RUN=true` logs a local dry-run result without sending network
requests.

`send_telegram_alert()` sends to the configured owner with retries, cooldown
deduplication, and a sliding-window alert limit. `format_btcusd_alert()` formats
caller-supplied BTCUSD setup details; it does not source or validate market data.

To receive messages, JARVIS starts `run_listener()` in a daemon thread when both
environment variables are configured, passing its existing typed-command
handler. Standalone integrations can start it with their dispatcher, for
example `run_listener(jarvis_command_handler, stop_event)`. The listener
long-polls `getUpdates`, checks each message's
`chat.id` against the configured owner before dispatch, and replies via
`sendMessage`. It only calls the provided Python handler; it does not execute
shell commands or evaluate message text as code. Unauthorized chat IDs are
rejected and logged to `security_audit.jsonl` without logging message contents.

Use the `telegram_notify` JARVIS action for on-demand outbound messages. It
reports dry-run, duplicate suppression, API failure, or successful send
distinctly rather than claiming delivery on an unconfirmed response.

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from core.action_loader import discover_actions
from telegram_bridge import listener, notifier
from telegram_bridge.security import AlertRateLimiter, authorize_chat_id


def _response(body, status_code=200, headers=None):
    return SimpleNamespace(
        status_code=status_code,
        headers=headers or {},
        raise_for_status=lambda: None,
        json=lambda: body,
    )


def test_allowlist_accepts_only_configured_owner_and_audits_rejections(tmp_path):
    audit_file = tmp_path / "security_audit.jsonl"
    env = {"OWNER_TELEGRAM_CHAT_ID": "123456789"}

    assert authorize_chat_id(123456789, env=env, audit_path=audit_file)
    assert not authorize_chat_id("999999999", env=env, audit_path=audit_file)
    assert not authorize_chat_id(123456789, env={}, audit_path=audit_file)
    assert not authorize_chat_id(True, env=env, audit_path=audit_file)

    records = [json.loads(line) for line in audit_file.read_text().splitlines()]
    assert [record["event"] for record in records] == [
        "unauthorized_chat",
        "owner_chat_unconfigured",
        "unauthorized_chat",
    ]
    assert records[0]["chat_id"] == "999999999"
    assert "message" not in records[0]


def test_alert_rate_limiter_deduplicates_and_enforces_burst_limit():
    limiter = AlertRateLimiter(
        cooldown_seconds=30,
        max_alerts=2,
        window_seconds=10,
        clock=lambda: 0,
    )

    assert limiter.allow("same alert", now=0)
    assert not limiter.allow("same alert", now=1)
    assert limiter.allow("another alert", now=2)
    assert not limiter.allow("third alert", now=3)
    assert limiter.allow("same alert", now=31)


def test_btcusd_alert_format_includes_requested_setup_fields():
    text = notifier.format_btcusd_alert(
        bias="Bullish",
        confluence_score=92,
        entry_zone="68,200-68,450",
        stop_loss="67,850",
        take_profit="70,100",
        timestamp="2026-12-06T09:00:00Z",
    )

    assert "*BTCUSD SMC setup*" in text
    assert "*Bias:* Bullish" in text
    assert "*Confluence:* 92/100" in text
    assert "*Entry zone:* 68,200-68,450" in text
    assert "*Stop-loss:* 67,850" in text
    assert "*Take-profit:* 70,100" in text
    assert "*Time:* 2026-12-06T09:00:00Z" in text


def test_send_telegram_alert_calls_send_message_api_and_reports_success(
    monkeypatch,
):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "test-token")
    monkeypatch.setenv("OWNER_TELEGRAM_CHAT_ID", "123456789")
    monkeypatch.delenv("TELEGRAM_DRY_RUN", raising=False)
    monkeypatch.setattr(notifier, "_ALERT_LIMITER", AlertRateLimiter())
    calls = []

    def fake_post(url, *, json, timeout):
        calls.append((url, json, timeout))
        return _response({"ok": True, "result": {"message_id": 45}})

    monkeypatch.setattr(notifier.requests, "post", fake_post)
    result = notifier.send_telegram_alert("BTC signal", silent=True)

    assert result == {"ok": True, "status": "sent", "message_id": 45}
    assert calls == [
        (
            "https://api.telegram.org/bottest-token/sendMessage",
            {
                "chat_id": "123456789",
                "text": "BTC signal",
                "disable_notification": True,
                "parse_mode": "Markdown",
            },
            notifier._REQUEST_TIMEOUT,
        )
    ]


def test_send_alert_dry_run_and_duplicate_suppression(monkeypatch):
    monkeypatch.setenv("TELEGRAM_DRY_RUN", "true")
    monkeypatch.setenv("OWNER_TELEGRAM_CHAT_ID", "123456789")
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    monkeypatch.setattr(notifier, "_ALERT_LIMITER", AlertRateLimiter())
    monkeypatch.setattr(
        notifier.requests,
        "post",
        lambda *_args, **_kwargs: pytest.fail("dry-run must not call Telegram"),
    )

    assert notifier.send_telegram_alert("dry alert")["status"] == "dry_run"
    assert notifier.send_telegram_alert("dry alert")["status"] == "deduplicated"


def test_send_telegram_alert_retries_server_errors_with_bounded_backoff(monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "test-token")
    monkeypatch.setenv("OWNER_TELEGRAM_CHAT_ID", "123456789")
    monkeypatch.delenv("TELEGRAM_DRY_RUN", raising=False)
    monkeypatch.setattr(notifier, "_ALERT_LIMITER", AlertRateLimiter())
    sleeps = []
    responses = iter(
        [
            _response({"ok": False}, status_code=503),
            _response({"ok": True, "result": {"message_id": 46}}),
        ]
    )
    monkeypatch.setattr(notifier.time, "sleep", sleeps.append)
    monkeypatch.setattr(notifier, "_backoff", lambda attempt, _response=None: attempt + 1)
    monkeypatch.setattr(notifier.requests, "post", lambda *_args, **_kwargs: next(responses))

    result = notifier.send_telegram_alert("retry alert")

    assert result["status"] == "sent"
    assert sleeps == [1]


def test_listener_get_updates_dispatches_only_allowlisted_chat_and_advances_offset(
    monkeypatch,
    tmp_path,
):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "test-token")
    monkeypatch.setenv("OWNER_TELEGRAM_CHAT_ID", "123456789")
    audit_file = tmp_path / "audit.jsonl"
    monkeypatch.setattr(listener, "authorize_chat_id", lambda chat_id: authorize_chat_id(
        chat_id,
        env={"OWNER_TELEGRAM_CHAT_ID": "123456789"},
        audit_path=audit_file,
    ))
    requests = []
    updates = {
        "ok": True,
        "result": [
            {
                "update_id": 10,
                "message": {"chat": {"id": 555}, "text": "/status"},
            },
            {
                "update_id": 11,
                "message": {"chat": {"id": 123456789}, "text": "/status"},
            },
        ],
    }

    def fake_get(url, *, params, timeout):
        requests.append((url, params, timeout))
        return _response(updates)

    replies = []
    monkeypatch.setattr(listener.requests, "get", fake_get)
    monkeypatch.setattr(
        listener,
        "send_telegram_reply",
        lambda text: replies.append(text) or {"ok": True, "status": "sent"},
    )
    commands = []

    next_offset, processed = listener.poll_once(
        commands.append,
        offset=8,
        timeout=1,
    )

    assert next_offset == 12
    assert processed == 1
    assert commands == ["/status"]
    assert replies == ["Command received."]
    assert requests[0][0] == "https://api.telegram.org/bottest-token/getUpdates"
    assert requests[0][1] == {
        "timeout": 1,
        "allowed_updates": ["message"],
        "offset": 8,
    }
    audit_records = [json.loads(line) for line in audit_file.read_text().splitlines()]
    assert audit_records[0]["chat_id"] == "555"


def test_listener_sends_command_handler_reply_to_owner(monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "test-token")
    monkeypatch.setenv("OWNER_TELEGRAM_CHAT_ID", "123456789")
    monkeypatch.setattr(listener, "authorize_chat_id", lambda chat_id: str(chat_id) == "123456789")
    monkeypatch.setattr(
        listener.requests,
        "get",
        lambda *_args, **_kwargs: _response(
            {
                "ok": True,
                "result": [
                    {
                        "update_id": 1,
                        "message": {
                            "chat": {"id": 123456789},
                            "text": "What is the system status?",
                        },
                    }
                ],
            }
        ),
    )
    sent = []
    monkeypatch.setattr(
        listener,
        "send_telegram_reply",
        lambda text: sent.append(text) or {"ok": True, "status": "sent"},
    )

    next_offset, processed = listener.poll_once(
        lambda command: f"Handled: {command}",
        timeout=0,
    )

    assert next_offset == 2
    assert processed == 1
    assert sent == ["Handled: What is the system status?"]


def test_listener_requires_configuration_and_callable_handler(monkeypatch):
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    with pytest.raises(listener.TelegramListenerError, match="TELEGRAM_BOT_TOKEN"):
        listener.poll_once(lambda _text: "ok")

    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "test-token")
    monkeypatch.setenv("OWNER_TELEGRAM_CHAT_ID", "123456789")
    with pytest.raises(TypeError, match="command_handler"):
        listener.poll_once(None)


def test_telegram_notify_action_is_discoverable_and_reports_result(monkeypatch):
    import actions.telegram_notify as action

    monkeypatch.setattr(
        action,
        "send_telegram_alert",
        lambda text, parse_mode, silent: {
            "ok": True,
            "status": "sent",
            "message_id": 45,
        },
    )
    registry = discover_actions(
        Path(__file__).resolve().parents[1] / "actions",
        logger=lambda _message: None,
    )

    assert registry.has("telegram_notify")
    assert "sent successfully" in registry.run(
        "telegram_notify",
        {"text": "Test alert"},
    )

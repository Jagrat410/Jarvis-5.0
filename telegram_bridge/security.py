"""Owner allowlisting, security audit logging, and alert deduplication."""

from __future__ import annotations

import hashlib
import json
import os
import re
import threading
import time
from collections import deque
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

_CHAT_ID = re.compile(r"^-?\d{1,20}$")
_DEFAULT_AUDIT_PATH = Path(__file__).with_name("security_audit.jsonl")
_AUDIT_LOCK = threading.Lock()


def _configured_owner(env: Mapping[str, str] = os.environ) -> str | None:
    value = env.get("OWNER_TELEGRAM_CHAT_ID", "").strip()
    return value if _CHAT_ID.fullmatch(value) else None


def _normalize_chat_id(chat_id: Any) -> str | None:
    if isinstance(chat_id, bool):
        return None
    value = str(chat_id).strip()
    return value if _CHAT_ID.fullmatch(value) else None


def _audit(
    event: str,
    chat_id: Any,
    *,
    audit_path: str | Path | None = None,
) -> None:
    path = Path(audit_path) if audit_path is not None else _DEFAULT_AUDIT_PATH
    record = {
        "timestamp": datetime.now(UTC).isoformat(),
        "event": event,
        "chat_id": _normalize_chat_id(chat_id),
    }
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with _AUDIT_LOCK, path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(record, separators=(",", ":")) + "\n")
    except OSError as exc:
        # A rejected chat must stay rejected even if the audit disk is unavailable.
        print(f"[TelegramSecurity] Could not write security audit log: {exc}")


def authorize_chat_id(
    chat_id: Any,
    *,
    env: Mapping[str, str] = os.environ,
    audit_path: str | Path | None = None,
) -> bool:
    """Return true only for the configured owner chat; otherwise log and deny."""
    owner_chat_id = _configured_owner(env)
    normalized_chat_id = _normalize_chat_id(chat_id)
    if owner_chat_id is not None and normalized_chat_id == owner_chat_id:
        return True
    _audit(
        "owner_chat_unconfigured" if owner_chat_id is None else "unauthorized_chat",
        chat_id,
        audit_path=audit_path,
    )
    return False


def owner_chat_is_configured(env: Mapping[str, str] = os.environ) -> bool:
    """Return whether the environment contains a syntactically valid owner chat ID."""
    return _configured_owner(env) is not None


class AlertRateLimiter:
    """Deduplicate identical alerts and cap bursts with an in-memory sliding window."""

    def __init__(
        self,
        *,
        cooldown_seconds: float = 300,
        max_alerts: int = 20,
        window_seconds: float = 60,
        clock=time.monotonic,
    ) -> None:
        if cooldown_seconds < 0 or max_alerts < 1 or window_seconds <= 0:
            raise ValueError("Invalid Telegram alert rate-limit configuration.")
        self.cooldown_seconds = float(cooldown_seconds)
        self.max_alerts = int(max_alerts)
        self.window_seconds = float(window_seconds)
        self._clock = clock
        self._last_by_digest: dict[str, float] = {}
        self._sent_at: deque[float] = deque()
        self._lock = threading.Lock()

    def allow(self, text: str, *, now: float | None = None) -> bool:
        """Record and allow an alert, or reject duplicate/burst traffic."""
        timestamp = self._clock() if now is None else float(now)
        digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
        with self._lock:
            self._sent_at_copy_expire(timestamp)
            previous = self._last_by_digest.get(digest)
            if previous is not None and timestamp - previous < self.cooldown_seconds:
                return False
            if len(self._sent_at) >= self.max_alerts:
                return False
            self._last_by_digest[digest] = timestamp
            self._sent_at.append(timestamp)
            expired_before = timestamp - max(self.window_seconds, self.cooldown_seconds)
            self._last_by_digest = {
                key: value
                for key, value in self._last_by_digest.items()
                if value >= expired_before
            }
            return True

    def _sent_at_copy_expire(self, timestamp: float) -> None:
        cutoff = timestamp - self.window_seconds
        while self._sent_at and self._sent_at[0] <= cutoff:
            self._sent_at.popleft()


__all__ = ["AlertRateLimiter", "authorize_chat_id", "owner_chat_is_configured"]

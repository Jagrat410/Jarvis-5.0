"""Atomic, bounded persistence for recent conversational context."""

from __future__ import annotations

import json
import os
import tempfile
from datetime import UTC, datetime
from pathlib import Path
from threading import Lock

from core.durable_memory import default_state_dir
from core.security_guard import validate_not_private

SCHEMA_VERSION = 1
MAX_MESSAGES = 120
MAX_MESSAGE_CHARS = 6000
MAX_TOTAL_CHARS = 120_000
SESSION_CHECKPOINT_PATH = default_state_dir() / ".jarvis_session.json"
_LOCK = Lock()


def _bounded_messages(messages: object) -> list[str]:
    if not isinstance(messages, (list, tuple)):
        raise ValueError("Session checkpoint messages must be a list.")  # noqa: TRY004
    result = [
        item[:MAX_MESSAGE_CHARS]
        for item in messages
        if isinstance(item, str) and item.strip()
    ][-MAX_MESSAGES:]
    while result and sum(map(len, result)) > MAX_TOTAL_CHARS:
        result.pop(0)
    return result


def load_session_checkpoint(
    path: str | Path | None = None,
) -> tuple[list[str], str | None]:
    """Load recent turns and the last summarized transcript digest."""
    target = validate_not_private(
        Path(path) if path is not None else SESSION_CHECKPOINT_PATH
    )
    with _LOCK:
        try:
            data = json.loads(target.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return [], None
        except (OSError, UnicodeError, json.JSONDecodeError) as exc:
            raise ValueError(f"Could not read the session checkpoint: {exc}") from exc
    if not isinstance(data, dict) or data.get("schema_version") != SCHEMA_VERSION:
        raise ValueError("Session checkpoint has an unsupported format.")
    messages = _bounded_messages(data.get("messages"))
    digest = data.get("summary_digest")
    if digest is not None and (
        not isinstance(digest, str)
        or len(digest) != 64
        or any(char not in "0123456789abcdef" for char in digest)
    ):
        raise ValueError("Session checkpoint summary marker is invalid.")
    return messages, digest


def save_session_checkpoint(
    messages: object,
    summary_digest: str | None = None,
    path: str | Path | None = None,
    active_paths: object | None = None,
) -> None:
    """Atomically persist recent turns without writing into the application tree."""
    target = validate_not_private(
        Path(path) if path is not None else SESSION_CHECKPOINT_PATH
    )
    bounded = _bounded_messages(messages)
    if summary_digest is not None and (
        not isinstance(summary_digest, str)
        or len(summary_digest) != 64
        or any(char not in "0123456789abcdef" for char in summary_digest)
    ):
        raise ValueError("summary_digest must be a lowercase SHA-256 digest.")
    payload = {
        "schema_version": SCHEMA_VERSION,
        "updated_at": datetime.now(UTC).isoformat(),
        "summary_digest": summary_digest,
        "messages": bounded,
    }
    if isinstance(active_paths, dict):
        payload["active_paths"] = {
            "active_folder": active_paths.get("active_folder"),
            "active_file": active_paths.get("active_file"),
            "active_repo": active_paths.get("active_repo"),
            "recent_paths": [
                item for item in active_paths.get("recent_paths", [])[-20:]
                if isinstance(item, dict)
            ],
        }
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary_path: Path | None = None
    with _LOCK:
        try:
            with tempfile.NamedTemporaryFile(
                "w",
                encoding="utf-8",
                newline="\n",
                dir=target.parent,
                prefix=f"{target.name}.",
                suffix=".tmp",
                delete=False,
            ) as temporary:
                temporary_path = Path(temporary.name)
                json.dump(payload, temporary, ensure_ascii=False, indent=2)
                temporary.write("\n")
                temporary.flush()
                os.fsync(temporary.fileno())
            os.replace(temporary_path, target)
        except OSError as exc:
            if temporary_path is not None:
                try:
                    temporary_path.unlink(missing_ok=True)
                except OSError:
                    pass
            raise OSError(f"Could not save the session checkpoint: {exc}") from exc


def load_active_path_snapshot(path: str | Path | None = None) -> dict[str, object]:
    target = validate_not_private(
        Path(path) if path is not None else SESSION_CHECKPOINT_PATH
    )
    with _LOCK:
        try:
            data = json.loads(target.read_text(encoding="utf-8"))
        except (FileNotFoundError, OSError, UnicodeError, json.JSONDecodeError):
            return {}
    snapshot = data.get("active_paths") if isinstance(data, dict) else None
    return snapshot if isinstance(snapshot, dict) else {}


def clear_session_checkpoint(path: str | Path | None = None) -> None:
    """Remove persisted context after an explicit clean-slate request."""
    target = validate_not_private(
        Path(path) if path is not None else SESSION_CHECKPOINT_PATH
    )
    with _LOCK:
        try:
            target.unlink(missing_ok=True)
        except OSError as exc:
            raise OSError(f"Could not clear the session checkpoint: {exc}") from exc

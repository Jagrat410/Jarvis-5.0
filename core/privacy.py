"""Small shared helpers for keeping secrets and volatile titles out of context."""

from __future__ import annotations

import re
from typing import Any

_SECRET_ASSIGNMENT = re.compile(
    r"(?i)\b(api[_-]?key|access[_-]?token|refresh[_-]?token|session[_-]?token|"
    r"client[_-]?secret|password|passwd|secret|token|authorization|"
    r"cookie|credential)\b\s*[:=]\s*"
    r"(?:\"[^\"]*\"|'[^']*'|[^\s,;]+)"
)
_BEARER_TOKEN = re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/-]+=*")
_KNOWN_TOKEN = re.compile(
    r"\b(?:gh[pousr]_[A-Za-z0-9_]{20,}|github_pat_[A-Za-z0-9_]{20,}|"
    r"sk-[A-Za-z0-9_-]{20,}|ya29\.[A-Za-z0-9_-]{20,}|"
    r"xox[baprs]-[A-Za-z0-9-]{15,}|AIza[A-Za-z0-9_-]{30,})\b"
)
_JWT = re.compile(
    r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b"
)
_URL = re.compile(r"(?i)\bhttps?://[^\s<>\"']+")
_WINDOWS_PATH = re.compile(r"(?i)(?:[a-z]:\\|\\\\)[^\s<>\"']+")
_EMAIL = re.compile(r"\b[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}\b", re.IGNORECASE)
_UUID = re.compile(
    r"\b[0-9a-f]{8}-[0-9a-f]{4}-[1-8][0-9a-f]{3}-"
    r"[89ab][0-9a-f]{3}-[0-9a-f]{12}\b",
    re.IGNORECASE,
)
_OPAQUE_TOKEN = re.compile(r"\b[A-Za-z0-9_]{40,}\b")
_UNIX_PATH = re.compile(r"(?<!\w)/(?:[^/\s<>\"']+/)*[^/\s<>\"']+")
_WHITESPACE = re.compile(r"\s+")


def scrub_sensitive_text(value: Any, limit: int | None = None) -> str | None:
    """Redact common inline credentials and bearer tokens from arbitrary text."""
    if value is None:
        return None
    text = value if isinstance(value, str) else str(value)
    text = _BEARER_TOKEN.sub("Bearer [REDACTED]", text)
    text = _SECRET_ASSIGNMENT.sub(r"\1=[REDACTED]", text)
    text = _KNOWN_TOKEN.sub("[REDACTED]", text)
    text = _JWT.sub("[REDACTED]", text)
    text = _OPAQUE_TOKEN.sub("[REDACTED]", text)
    if limit is not None:
        text = text[:max(0, int(limit))]
    return text


def scrub_window_title(value: Any, limit: int = 200) -> str | None:
    """Redact credentials and volatile identifiers from a window title."""
    text = scrub_sensitive_text(value)
    if text is None:
        return None
    text = _URL.sub("[URL]", text)
    text = _WINDOWS_PATH.sub("[PATH]", text)
    text = _UNIX_PATH.sub("[PATH]", text)
    text = _EMAIL.sub("[EMAIL]", text)
    text = _UUID.sub("[ID]", text)
    text = _WHITESPACE.sub(" ", text).strip()
    return text[:max(0, int(limit))]

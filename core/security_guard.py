"""Central path and action-argument guard for private local data."""

from __future__ import annotations

import os
from pathlib import Path
import re
from urllib.parse import unquote


PRIVATE_BLOCKLIST_ROOT = Path(r"E:\Series\Our Folder")


class SecurityError(PermissionError):
    """Raised when an operation targets the private blocklisted directory."""


def _normalized_path_text(value: str) -> str:
    text = unquote(value).replace("/", "\\")
    text = re.sub(r"\\+", r"\\", text)
    return text.casefold()


def _is_within(path: Path, parent: Path) -> bool:
    try:
        common = os.path.normcase(os.path.commonpath((str(path), str(parent))))
        return common == os.path.normcase(str(parent))
    except ValueError:
        return False


def _reject_text_target(value: str) -> None:
    normalized = _normalized_path_text(value)
    root = _normalized_path_text(str(PRIVATE_BLOCKLIST_ROOT))
    start = 0
    while True:
        index = normalized.find(root, start)
        if index < 0:
            return
        end = index + len(root)
        suffix = normalized[end:]
        if (
            not suffix
            or suffix[0] in "\\/\"'`.,;:)]}"
            or not suffix.strip()
        ):
            raise SecurityError(
                "Access to the configured private directory is blocked."
            )
        start = index + 1


def validate_not_private(target_path: str | os.PathLike[str]) -> Path:
    """Resolve a path and reject the private root and every descendant."""
    try:
        raw_path = os.fspath(target_path)
    except TypeError as exc:
        raise TypeError("target_path must be a filesystem path.") from exc
    if not isinstance(raw_path, str) or not raw_path.strip():
        raise ValueError("target_path must be a non-empty filesystem path.")

    _reject_text_target(raw_path)
    resolved = Path(raw_path).expanduser().resolve(strict=False)
    private_root = PRIVATE_BLOCKLIST_ROOT.expanduser().resolve(strict=False)
    if _is_within(resolved, private_root):
        raise SecurityError("Access to the configured private directory is blocked.")
    return resolved


def validate_parameter_paths(value: object, key_hint: str = "") -> None:
    """Reject explicit private-path references before dispatching a tool call."""
    if isinstance(value, (str, os.PathLike)):
        text = os.fspath(value)
        if isinstance(text, str):
            if not text.strip():
                return
            _reject_text_target(text)
            path_key = any(
                marker in key_hint.casefold()
                for marker in (
                    "path", "file", "directory", "folder", "destination", "source",
                )
            )
            is_url = isinstance(value, str) and "://" in value
            if isinstance(value, os.PathLike) or (path_key and not is_url):
                validate_not_private(text)
        return
    if isinstance(value, dict):
        for key, item in value.items():
            validate_parameter_paths(item, str(key))
        return
    if isinstance(value, (list, tuple, set, frozenset)):
        for item in value:
            validate_parameter_paths(item, key_hint)


def validate_command_not_private(command: str | list[str] | tuple[str, ...]) -> None:
    """Reject literal blocklisted paths embedded in a local command."""
    if isinstance(command, str):
        _reject_text_target(command)
        return
    for argument in command:
        _reject_text_target(str(argument))

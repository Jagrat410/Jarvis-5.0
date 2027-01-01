"""Path policy for user-generated artifacts outside the JARVIS source tree."""

from __future__ import annotations

import os
from pathlib import Path

from core.security_guard import validate_not_private


EXTERNAL_WORKSPACE_ROOT = Path(r"C:\Users\jagra\Downloads\JARVIS 5.0")
JARVIS_SOURCE_ROOT = EXTERNAL_WORKSPACE_ROOT / "JARVIS 5.0"


def _is_within(path: Path, parent: Path) -> bool:
    try:
        common = os.path.normcase(os.path.commonpath((str(path), str(parent))))
        return common == os.path.normcase(str(parent))
    except ValueError:
        return False


def resolve_safe_output_path(target_path: str | Path) -> Path:
    """Anchor relative paths externally and reject source-tree or out-of-root targets."""
    if not isinstance(target_path, (str, Path)) or not str(target_path).strip():
        raise ValueError("Output path must be a non-empty path.")
    requested = Path(target_path).expanduser()
    if not requested.is_absolute():
        requested = EXTERNAL_WORKSPACE_ROOT / requested
    return validate_safe_output_path(requested)


def validate_safe_output_path(target_path: Path) -> Path:
    """Resolve a target and allow only paths under the external workspace, not source."""
    if not isinstance(target_path, Path):
        raise TypeError("target_path must be a pathlib.Path.")
    validate_not_private(target_path)
    external_root = EXTERNAL_WORKSPACE_ROOT.resolve()
    source_root = JARVIS_SOURCE_ROOT.resolve()
    resolved = target_path.expanduser().resolve()
    if not _is_within(resolved, external_root):
        raise ValueError(
            f"Output path must be inside the external workspace: {external_root}"
        )
    if _is_within(resolved, source_root):
        raise ValueError(
            f"Output path cannot be inside the JARVIS source tree: {source_root}"
        )
    return resolved

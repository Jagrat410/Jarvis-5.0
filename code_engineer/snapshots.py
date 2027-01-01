"""Persistent, per-edit snapshots and guarded rollback support."""

from __future__ import annotations

import json
import os
import re
import shutil
import tempfile
import uuid
from pathlib import Path

from core.security_guard import validate_not_private, validate_parameter_paths

SNAPSHOT_DIR = Path(__file__).resolve().parent / ".snapshots"
_SNAPSHOT_ID_RE = re.compile(r"^[0-9a-f]{32}$")


def _rooted_path(root: Path, relative: str) -> Path:
    value = Path(relative)
    if value.is_absolute() or any(part in {"..", ""} for part in value.parts):
        raise ValueError(f"snapshot path must be project-relative: {relative!r}")
    candidate = validate_not_private(root / value)
    resolved_root = validate_not_private(root)
    if os.path.commonpath((str(candidate), str(resolved_root))) != str(resolved_root):
        raise ValueError(f"snapshot path escapes project root: {relative!r}")
    validate_parameter_paths({"file_path": str(candidate)})
    return candidate


def _atomic_write(path: Path, content: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=f".{path.name}.",
        suffix=".tmp",
        dir=path.parent,
    )
    try:
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary_name, path)
    finally:
        if os.path.exists(temporary_name):
            os.unlink(temporary_name)


def create_snapshot(
    project_root: str | Path,
    relative_paths: list[str] | tuple[str, ...],
    *,
    snapshot_dir: str | Path | None = None,
) -> str:
    """Capture existing bytes and nonexistence for every target in one snapshot."""
    root = validate_not_private(Path(project_root).resolve())
    base = validate_not_private(Path(snapshot_dir or SNAPSHOT_DIR).resolve())
    snapshot_id = uuid.uuid4().hex
    directory = base / snapshot_id
    entries = []
    for relative in relative_paths:
        target = _rooted_path(root, relative)
        existed = target.is_file()
        if target.exists() and not existed:
            raise ValueError(f"snapshot target is not a regular file: {relative}")
        backup_relative = Path("files") / Path(relative)
        if existed:
            backup = directory / backup_relative
            _atomic_write(backup, target.read_bytes())
        entries.append({
            "path": Path(relative).as_posix(),
            "existed": existed,
            "backup": backup_relative.as_posix() if existed else None,
        })
    directory.mkdir(parents=True, exist_ok=True)
    manifest = {
        "snapshot_id": snapshot_id,
        "project_root": str(root),
        "files": entries,
    }
    _atomic_write(
        directory / "manifest.json",
        (json.dumps(manifest, indent=2) + "\n").encode("utf-8"),
    )
    return snapshot_id


def rollback_snapshot(
    snapshot_id: str,
    project_root: str | Path | None = None,
    *,
    snapshot_dir: str | Path | None = None,
) -> dict[str, object]:
    """Restore a snapshot atomically, removing files that did not previously exist."""
    if not isinstance(snapshot_id, str) or not _SNAPSHOT_ID_RE.fullmatch(snapshot_id):
        raise ValueError("snapshot_id must be a 32-character lowercase hexadecimal ID.")
    base = validate_not_private(Path(snapshot_dir or SNAPSHOT_DIR).resolve())
    directory = base / snapshot_id
    manifest_path = directory / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    if manifest.get("snapshot_id") != snapshot_id:
        raise ValueError("snapshot manifest ID does not match the requested snapshot.")
    saved_root = validate_not_private(Path(manifest["project_root"]).resolve())
    root = validate_not_private(Path(project_root).resolve()) if project_root else saved_root
    if root != saved_root:
        raise ValueError("snapshot belongs to a different project root.")

    restored: list[str] = []
    for entry in manifest.get("files", []):
        relative = entry.get("path")
        if not isinstance(relative, str):
            raise TypeError("snapshot manifest contains an invalid path.")
        target = _rooted_path(root, relative)
        if entry.get("existed") is True:
            backup_relative = entry.get("backup")
            if not isinstance(backup_relative, str):
                raise ValueError(f"snapshot backup is missing for {relative}.")
            backup = validate_not_private(directory / backup_relative)
            if os.path.commonpath((str(backup), str(directory))) != str(directory):
                raise ValueError("snapshot backup path escapes its snapshot directory.")
            _atomic_write(target, backup.read_bytes())
        else:
            if target.is_dir():
                raise ValueError(f"rollback target became a directory: {relative}")
            target.unlink(missing_ok=True)
        restored.append(relative)
    return {"snapshot_id": snapshot_id, "restored": restored}


def discard_snapshot(snapshot_id: str, *, snapshot_dir: str | Path | None = None) -> None:
    """Remove a snapshot after a successful transaction."""
    if not isinstance(snapshot_id, str) or not _SNAPSHOT_ID_RE.fullmatch(snapshot_id):
        raise ValueError("snapshot_id must be a 32-character lowercase hexadecimal ID.")
    base = validate_not_private(Path(snapshot_dir or SNAPSHOT_DIR).resolve())
    directory = validate_not_private(base / snapshot_id)
    if directory.parent != base:
        raise ValueError("snapshot path escapes the snapshot directory.")
    shutil.rmtree(directory, ignore_errors=False)

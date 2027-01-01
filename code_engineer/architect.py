"""Model-backed multi-file feature planning, implementation, and verification."""

from __future__ import annotations

import json
import os
import re
from collections.abc import Callable
from pathlib import Path
from typing import Any

from code_engineer.patcher import (
    MAX_REPAIR_ATTEMPTS,
    PatchError,
    apply_verified_changes,
)
from core.security_guard import validate_not_private

_MAX_PLAN_FILES = 100
_MAX_CONTEXT_FILES = 500


def _parse_files(response: str) -> dict[str, str]:
    text = response.strip()
    text = re.sub(r"^```(?:json)?\s*", "", text, flags=re.IGNORECASE)
    text = re.sub(r"\s*```$", "", text)
    try:
        payload = json.loads(text)
    except json.JSONDecodeError as exc:
        raise PatchError(f"Architect response is not valid JSON: {exc}") from exc
    files = payload.get("files") if isinstance(payload, dict) else None
    if not isinstance(files, list) or not files or len(files) > _MAX_PLAN_FILES:
        raise PatchError(
            f"Architect response must contain 1-{_MAX_PLAN_FILES} file objects."
        )
    changes: dict[str, str] = {}
    for index, entry in enumerate(files):
        if not isinstance(entry, dict):
            raise PatchError(f"Architect file entry {index} must be an object.")
        path, content = entry.get("path"), entry.get("content")
        if not isinstance(path, str) or not path.strip():
            raise PatchError(f"Architect file entry {index} requires a relative path.")
        if not isinstance(content, str):
            raise PatchError(f"Architect file entry {path!r} requires string content.")
        normalized = Path(path.replace("\\", "/")).as_posix()
        if normalized in changes:
            raise PatchError(f"Architect returned duplicate path {normalized!r}.")
        changes[normalized] = content
    return changes


def _project_context(project_root: Path) -> str:
    files: list[str] = []
    excluded = {
        ".git", ".pytest_cache", ".ruff_cache", ".snapshots",
        ".staged", ".venv", "__pycache__", "node_modules", "venv",
    }
    for current, dirs, filenames in os.walk(project_root):
        current_path = Path(current)
        dirs[:] = sorted(
            name for name in dirs
            if name.casefold() not in excluded
            and not (current_path / name).is_symlink()
        )
        for filename in sorted(filenames):
            path = current_path / filename
            if path.suffix.casefold() != ".py" or path.is_symlink():
                continue
            files.append(path.relative_to(project_root).as_posix())
            if len(files) >= _MAX_CONTEXT_FILES:
                break
        if len(files) >= _MAX_CONTEXT_FILES:
            break
    return "\n".join(files) or "(no Python files found)"


def architect_feature(
    description: str,
    project_root: str | Path,
    generate: Callable[[str], str],
    *,
    timeout: int = 300,
) -> dict[str, Any]:
    """Ask for a bounded multi-file plan, then apply it as one verified transaction."""
    root = validate_not_private(Path(project_root).resolve())
    if not isinstance(description, str) or not description.strip():
        raise PatchError("Architect mode requires a non-empty feature description.")
    context = _project_context(root)
    prompt = (
        "You are a senior software architect implementing a feature in this Python "
        "project. Make the smallest coherent multi-file change. Return only valid "
        "JSON with this shape: "
        '{"files":[{"path":"relative/path.py","content":"complete file contents"}]}. '
        "Use project-relative paths, include only changed/new files, and never include "
        "secrets, environment files, dependencies, virtual environments, or generated "
        "artifacts.\n\n"
        f"Project root: {root}\nPython file inventory:\n{context}\n\n"
        f"Feature request:\n{description}\n\nImplementation JSON:"
    )
    changes = _parse_files(generate(prompt))
    expected_new = {
        path for path in changes
        if not (root / path).exists()
    }

    def repair(
        previous: dict[str, str],
        verification: dict[str, Any],
        attempt: int,
    ) -> dict[str, str] | None:
        diagnostics = json.dumps(verification, ensure_ascii=False, default=str)[:20000]
        repair_prompt = (
            f"Repair the multi-file implementation after verification attempt {attempt} "
            f"of {MAX_REPAIR_ATTEMPTS}. Return only valid JSON with exactly the same "
            "file paths and full updated contents. Fix the exact SyntaxError, Ruff, "
            "pytest, or verification failures; do not make unrelated changes.\n\n"
            f"Feature request:\n{description}\n\n"
            f"Diagnostics:\n{diagnostics}\n\n"
            f"Current files:\n{json.dumps([{'path': path, 'content': value} for path, value in previous.items()], ensure_ascii=False)}\n\n"
            "Corrected JSON:"
        )
        return _parse_files(generate(repair_prompt))

    return apply_verified_changes(
        root,
        changes,
        expected_new=expected_new,
        repair_callback=repair,
        timeout=timeout,
    )

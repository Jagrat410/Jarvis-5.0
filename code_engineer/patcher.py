"""Validated, atomic patches with staged protection and closed-loop verification."""

from __future__ import annotations

import ast
import difflib
import json
import os
import re
import tempfile
from collections.abc import Callable
from pathlib import Path, PureWindowsPath
from typing import Any

from code_engineer.snapshots import (
    SNAPSHOT_DIR,
    create_snapshot,
    rollback_snapshot,
)
from code_engineer.verifier import run_checks, verify_staged_changes
from core.security_guard import (
    validate_not_private,
    validate_parameter_paths,
)

STAGED_DIR = Path(__file__).resolve().parent / ".staged"
MAX_REPAIR_ATTEMPTS = 4
_SECRET_PARTS = {
    "credentials",
    "secrets",
    ".ssh",
}
_SECRET_SUFFIXES = {".der", ".key", ".pem", ".p12", ".pfx"}
_SECRET_NAMES = {"api_keys.json", "long_term.json"}
_SECRET_MARKERS = (
    "api_key",
    "api-key",
    "apikey",
    "credential",
    "private_key",
    "secret",
    "access_token",
    "refresh_token",
)


class PatchError(ValueError):
    """A requested patch is unsafe, malformed, or failed verification."""


def _is_within(path: Path, root: Path) -> bool:
    try:
        return os.path.commonpath((str(path), str(root))) == str(root)
    except ValueError:
        return False


def _relative_path(project_root: Path, path: str | Path) -> tuple[str, Path]:
    raw = str(path)
    windows_path = PureWindowsPath(raw)
    parts = raw.replace("\\", "/").split("/")
    if (
        Path(raw).is_absolute()
        or windows_path.is_absolute()
        or windows_path.drive
        or any(part == ".." for part in parts)
    ):
        raise PatchError("Target paths must be project-relative and cannot traverse upward.")
    relative = Path(*[part for part in parts if part and part != "."])
    if not relative.parts:
        raise PatchError("A file path is required.")
    target = validate_not_private(project_root / relative)
    if not _is_within(target, project_root):
        raise PatchError("Target path resolves outside the project root.")
    normalized = target.relative_to(project_root).as_posix()
    _validate_target_name(Path(normalized))
    validate_parameter_paths({"file_path": str(target)})
    return normalized, target


def _validate_target_name(relative: Path) -> None:
    parts = {part.casefold() for part in relative.parts}
    name = relative.name.casefold()
    if (
        bool(parts & _SECRET_PARTS)
        or name in _SECRET_NAMES
        or name == ".env"
        or name.startswith(".env.")
        or relative.suffix.casefold() in _SECRET_SUFFIXES
        or any(marker in name for marker in _SECRET_MARKERS)
    ):
        raise PatchError(f"Refusing to edit a protected secret/config path: {relative}")
    if any(
        part in {
            ".git", ".snapshots", ".staged", ".venv",
            "venv", "node_modules",
        }
        for part in parts
    ):
        raise PatchError(f"Refusing to edit a generated or dependency directory: {relative}")


def _is_protected(relative: str) -> bool:
    normalized = relative.replace("\\", "/").casefold()
    return (
        normalized in {"main.py", "ui.py", "core/gemini.py"}
        or normalized.startswith("code_engineer/")
    )


def _validate_python(relative: str, content: str) -> None:
    if not relative.casefold().endswith(".py"):
        return
    try:
        ast.parse(content, filename=relative)
    except SyntaxError as exc:
        raise PatchError(
            f"SyntaxError in {relative}:{exc.lineno or 0}:{exc.offset or 0}: "
            f"{exc.msg}"
        ) from exc


def _atomic_write_text(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=f".{path.name}.",
        suffix=".tmp",
        dir=path.parent,
        text=True,
    )
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary_name, path)
    finally:
        if os.path.exists(temporary_name):
            os.unlink(temporary_name)


def _diff(root: Path, changes: dict[str, str]) -> str:
    parts = []
    for relative, updated in changes.items():
        target = root / relative
        before = target.read_text(encoding="utf-8") if target.is_file() else ""
        parts.extend(difflib.unified_diff(
            before.splitlines(keepends=True),
            updated.splitlines(keepends=True),
            fromfile=f"a/{relative}" if target.exists() else "/dev/null",
            tofile=f"b/{relative}",
        ))
    return "".join(parts)


def apply_verified_changes(
    project_root: str | Path,
    changes: dict[str, str],
    *,
    expected_new: set[str] | None = None,
    verifier: Callable[..., dict[str, Any]] = run_checks,
    repair_callback: Callable[[dict[str, str], dict[str, Any], int], dict[str, str] | None] | None = None,
    verification_root: str | Path | None = None,
    post_check: Callable[[Path, list[str]], dict[str, Any]] | None = None,
    snapshot_dir: str | Path | None = None,
    staged_dir: str | Path | None = None,
    timeout: int = 300,
) -> dict[str, Any]:
    """Apply a multi-file transaction, verify it, and rollback failed live edits."""
    root = validate_not_private(Path(project_root).resolve())
    if not isinstance(changes, dict) or not changes:
        raise PatchError("At least one path-to-source change is required.")

    normalized: dict[str, str] = {}
    targets: dict[str, Path] = {}
    new_paths = {Path(path).as_posix() for path in (expected_new or set())}
    for raw_path, content in changes.items():
        if not isinstance(content, str):
            raise PatchError(f"Updated content for {raw_path!r} must be a string.")
        relative, target = _relative_path(root, raw_path)
        if relative in normalized:
            raise PatchError(f"Duplicate target path: {relative}")
        if target.exists() and not target.is_file():
            raise PatchError(f"Target is not a regular file: {relative}")
        if relative in new_paths and target.exists():
            raise PatchError(f"New-file creation refuses to overwrite: {relative}")
        normalized[relative] = content
        targets[relative] = target
    if new_paths - set(normalized):
        raise PatchError("expected_new contains paths not present in the changes.")

    protected = any(_is_protected(path) for path in normalized)
    snapshot_root = Path(snapshot_dir or SNAPSHOT_DIR).resolve()
    stage_root = validate_not_private(Path(staged_dir or STAGED_DIR).resolve())
    check_root = validate_not_private(
        Path(verification_root).resolve() if verification_root else root
    )
    snapshot_id: str | None = None
    staged_path: Path | None = None
    staged_changes: dict[str, str] = {}
    current = dict(normalized)
    last_verification: dict[str, Any] = {
        "passed": False,
        "error": "verification has not run",
    }
    changed_files = sorted(normalized)
    written_live = False

    for attempt in range(1, MAX_REPAIR_ATTEMPTS + 1):
        try:
            for relative, content in current.items():
                _validate_python(relative, content)
        except PatchError as exc:
            last_verification = {
                "passed": False,
                "attempt": attempt,
                "syntax_error": str(exc),
            }
        else:
            try:
                if snapshot_id is None:
                    snapshot_id = create_snapshot(
                        root,
                        list(normalized),
                        snapshot_dir=snapshot_dir,
                    )
                    staged_path = stage_root / snapshot_id
                if protected:
                    assert staged_path is not None
                    for relative, content in current.items():
                        _atomic_write_text(staged_path / relative, content)
                    staged_changes = dict(current)
                    result = verify_staged_changes(
                        root,
                        current,
                        changed_files,
                        timeout=timeout,
                        check_runner=verifier,
                        post_check=post_check,
                    )
                else:
                    written_live = True
                    for relative, content in current.items():
                        _atomic_write_text(targets[relative], content)
                    verify_files = changed_files
                    if check_root != root:
                        verify_files = [str(targets[relative]) for relative in changed_files]
                    result = verifier(
                        check_root,
                        changed_files=verify_files,
                        timeout=timeout,
                    )
                    if result.get("passed") is True and post_check is not None:
                        extra = post_check(check_root, verify_files)
                        result["execution"] = extra
                        result["passed"] = extra.get("passed") is True
                result["attempt"] = attempt
                last_verification = result
            except Exception as exc:  # noqa: BLE001
                last_verification = {
                    "passed": False,
                    "attempt": attempt,
                    "error": f"{type(exc).__name__}: {exc}",
                }

            if last_verification.get("passed") is True:
                break

        if repair_callback is None or attempt == MAX_REPAIR_ATTEMPTS:
            break
        try:
            repaired = repair_callback(dict(current), last_verification, attempt)
        except Exception as exc:  # noqa: BLE001
            last_verification = {
                **last_verification,
                "repair_error": f"{type(exc).__name__}: {exc}",
            }
            break
        if not isinstance(repaired, dict) or set(repaired) != set(normalized):
            last_verification = {
                **last_verification,
                "repair_error": "repair must return content for every original target path",
            }
            break
        current = repaired

    if protected:
        if staged_path is None or not staged_path.is_dir():
            return {
                "status": "rejected",
                "files_changed": [],
                "files_staged": [],
                "snapshot_id": snapshot_id,
                "ruff": last_verification.get("ruff"),
                "pytest": last_verification.get("pytest"),
                "verification": last_verification,
                "diff": "",
            }
        diff = _diff(root, staged_changes)
        manifest = {
            "snapshot_id": snapshot_id,
            "status": "staged_for_approval",
            "files": changed_files,
            "verification": last_verification,
        }
        _atomic_write_text(
            staged_path / "manifest.json",
            json.dumps(manifest, indent=2) + "\n",
        )
        return {
            "status": "staged_for_approval",
            "files_changed": [],
            "files_staged": changed_files,
            "snapshot_id": snapshot_id,
            "ruff": last_verification.get("ruff"),
            "pytest": last_verification.get("pytest"),
            "verification": last_verification,
            "diff": diff,
            "staged_path": str(staged_path),
        }

    if last_verification.get("passed") is True:
        return {
            "status": "verified",
            "files_changed": changed_files,
            "files_staged": [],
            "snapshot_id": snapshot_id,
            "ruff": last_verification.get("ruff"),
            "pytest": last_verification.get("pytest"),
            "verification": last_verification,
            "diff": _diff(root, current),
        }

    if written_live and snapshot_id is not None:
        rollback_snapshot(
            snapshot_id,
            root,
            snapshot_dir=snapshot_root,
        )
    return {
        "status": (
            "rolled_back"
            if written_live
            else "rejected"
            if "syntax_error" in last_verification
            else "verification_failed"
        ),
        "files_changed": [],
        "files_staged": [],
        "snapshot_id": snapshot_id,
        "ruff": last_verification.get("ruff"),
        "pytest": last_verification.get("pytest"),
        "verification": last_verification,
        "diff": _diff(root, current),
    }


def _compose_patch(current: str, patch: dict[str, Any], relative: str) -> tuple[str, bool]:
    if not isinstance(patch, dict):
        raise PatchError("patch must be an object.")
    operation = patch.get("operation")
    if operation == "create":
        content = patch.get("content")
        if not isinstance(content, str):
            raise PatchError("create patch requires string content.")
        return content, True
    if operation == "replace":
        content = patch.get("content")
        if not isinstance(content, str):
            raise PatchError("replace patch requires string content.")
        return content, False
    if operation == "search_replace":
        search = patch.get("search")
        replacement = patch.get("replace")
        if not isinstance(search, str) or not search:
            raise PatchError("search_replace requires a non-empty search string.")
        if not isinstance(replacement, str):
            raise PatchError("search_replace requires a string replacement.")
        count = current.count(search)
        if count == 0:
            raise PatchError(f"search text was not found in {relative}.")
        if count != 1 and patch.get("replace_all") is not True:
            raise PatchError(
                f"search text occurs {count} times in {relative}; provide replace_all=true "
                "or a more specific search string."
            )
        return current.replace(search, replacement, -1 if patch.get("replace_all") else 1), False
    if operation == "line_range":
        start = patch.get("start_line")
        end = patch.get("end_line")
        replacement = patch.get("replacement")
        if (
            not isinstance(start, int)
            or isinstance(start, bool)
            or not isinstance(end, int)
            or isinstance(end, bool)
            or not isinstance(replacement, str)
        ):
            raise PatchError("line_range requires integer start_line/end_line and string replacement.")
        lines = current.splitlines(keepends=True)
        if start < 1 or end < start - 1 or end > len(lines):
            raise PatchError(
                f"line_range {start}-{end} is invalid for {relative} with {len(lines)} lines."
            )
        replacement_lines = replacement.splitlines(keepends=True)
        if replacement and not replacement.endswith(("\n", "\r")):
            replacement_lines[-1] += "\n"
        return "".join(lines[:start - 1] + replacement_lines + lines[end:]), False
    raise PatchError("patch operation must be create, replace, search_replace, or line_range.")


def apply_patch(
    project_root: str | Path,
    path: str,
    patch: dict[str, Any],
    **kwargs: Any,
) -> dict[str, Any]:
    """Apply a structured targeted patch and run the transaction verifier."""
    root = validate_not_private(Path(project_root).resolve())
    relative, target = _relative_path(root, path)
    operation = patch.get("operation") if isinstance(patch, dict) else None
    if operation == "create":
        if target.exists():
            raise PatchError(f"New-file creation refuses to overwrite: {relative}")
        current = ""
    else:
        if not target.is_file():
            raise PatchError(f"Patch target does not exist: {relative}")
        current = target.read_text(encoding="utf-8")
    updated, is_new = _compose_patch(current, patch, relative)
    return apply_verified_changes(
        root,
        {relative: updated},
        expected_new={relative} if is_new else set(),
        **kwargs,
    )


def _clean_model_code(text: str) -> str:
    cleaned = text.strip()
    cleaned = re.sub(r"^```[a-zA-Z0-9_-]*\s*", "", cleaned)
    cleaned = re.sub(r"\s*```$", "", cleaned)
    return cleaned.strip() + ("\n" if cleaned.strip() else "")


def engineer_file(
    project_root: str | Path,
    path: str,
    instruction: str,
    generate: Callable[[str], str],
    *,
    mode: str = "edit",
    language: str = "python",
    create: bool = False,
    initial_content: str | None = None,
    post_check: Callable[[Path, list[str]], dict[str, Any]] | None = None,
    verification_root: str | Path | None = None,
    verifier: Callable[..., dict[str, Any]] = run_checks,
    timeout: int = 300,
) -> dict[str, Any]:
    """Generate a full-file candidate, then verify or stage it transactionally."""
    root = validate_not_private(Path(project_root).resolve())
    relative, target = _relative_path(root, path)
    if target.suffix.casefold() == ".xlsx":
        raise PatchError("Code engineering does not edit XLSX workbooks.")
    if create and target.exists():
        raise PatchError(f"New-file creation refuses to overwrite: {relative}")
    if not create and not target.is_file():
        raise PatchError(f"Edit target does not exist: {relative}")
    original = (
        (initial_content or "")
        if create
        else target.read_text(encoding="utf-8")
    )
    if len(original.encode("utf-8")) > 1_000_000:
        raise PatchError(f"Edit target exceeds the 1 MB engineering limit: {relative}")

    initial_prompt = (
        f"You are a careful {language} software engineer. {mode.capitalize()} the "
        "requested source file. Return only the complete updated file contents, "
        "without markdown fences or explanation. Preserve unrelated behavior and "
        "make the smallest coherent change.\n\n"
        f"File: {relative}\nTask: {instruction}\n\n"
        f"Current file:\n{original}\n\nUpdated file:"
    )
    candidate = _clean_model_code(generate(initial_prompt))

    def repair(
        current: dict[str, str],
        verification: dict[str, Any],
        attempt: int,
    ) -> dict[str, str]:
        diagnostics = json.dumps(verification, ensure_ascii=False, default=str)[:16000]
        prompt = (
            f"You are repairing {language} code after verification attempt {attempt}. "
            "Return only the complete corrected file, with no markdown or explanation. "
            "Fix the exact syntax, Ruff, pytest, or execution failures below; preserve "
            "the requested behavior and avoid unrelated changes.\n\n"
            f"File: {relative}\nTask: {instruction}\n"
            f"Verification diagnostics:\n{diagnostics}\n\n"
            f"Current candidate:\n{current[relative]}\n\nCorrected file:"
        )
        return {relative: _clean_model_code(generate(prompt))}

    def repair_and_update(
        current: dict[str, str],
        verification: dict[str, Any],
        attempt: int,
    ) -> dict[str, str]:
        updated = repair(current, verification, attempt)
        return updated

    result = apply_verified_changes(
        root,
        {relative: candidate},
        expected_new={relative} if create else set(),
        verifier=verifier,
        repair_callback=repair_and_update,
        verification_root=verification_root,
        post_check=post_check,
        timeout=timeout,
    )
    return result

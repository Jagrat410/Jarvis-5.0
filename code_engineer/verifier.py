"""Explicit Ruff and pytest checks for live and staged project changes."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

from core.security_guard import validate_not_private, validate_parameter_paths

_COPY_EXCLUDED = {
    ".git",
    ".pytest_cache",
    ".ruff_cache",
    ".snapshots",
    ".staged",
    ".venv",
    "__pycache__",
    "node_modules",
    "venv",
}
_PYTEST_COUNTS = {
    "passed_count": re.compile(r"(\d+)\s+passed\b"),
    "failed_count": re.compile(r"(\d+)\s+failed\b"),
    "error_count": re.compile(r"(\d+)\s+errors?\b"),
    "skipped_count": re.compile(r"(\d+)\s+skipped\b"),
}


def _run(command: list[str], cwd: Path, timeout: int) -> dict[str, Any]:
    try:
        result = subprocess.run(
            command,
            cwd=str(cwd),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            shell=False,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        stdout = exc.stdout.decode(errors="replace") if isinstance(exc.stdout, bytes) else (exc.stdout or "")
        stderr = exc.stderr.decode(errors="replace") if isinstance(exc.stderr, bytes) else (exc.stderr or "")
        return {
            "passed": False,
            "returncode": None,
            "timed_out": True,
            "stdout": stdout[-12000:],
            "stderr": stderr[-12000:],
            "error": f"timed out after {timeout} seconds",
        }
    except OSError as exc:
        return {
            "passed": False,
            "returncode": None,
            "timed_out": False,
            "stdout": "",
            "stderr": "",
            "error": f"{type(exc).__name__}: {exc}",
        }
    return {
        "passed": result.returncode == 0,
        "returncode": result.returncode,
        "timed_out": False,
        "stdout": result.stdout[-12000:],
        "stderr": result.stderr[-12000:],
        "error": "",
    }


def _counts(output: str) -> dict[str, int]:
    return {
        key: int(match.group(1)) if (match := pattern.search(output)) else 0
        for key, pattern in _PYTEST_COUNTS.items()
    }


def run_checks(
    project_root: str | Path,
    changed_files: list[str] | tuple[str, ...] = (),
    *,
    timeout: int = 300,
) -> dict[str, Any]:
    """Run Ruff on changed Python files and pytest, requiring zero exit codes."""
    root = validate_not_private(Path(project_root).resolve())
    paths = []
    for raw in changed_files:
        candidate = Path(raw)
        if candidate.is_absolute():
            resolved = validate_not_private(candidate)
            validate_parameter_paths({"file_path": str(resolved)})
            candidate = resolved
        else:
            resolved = validate_not_private(root / candidate)
            validate_parameter_paths({"file_path": str(resolved)})
            if os.path.commonpath((str(resolved), str(root))) != str(root):
                raise ValueError(f"verification path escapes project root: {raw}")
        if resolved.suffix.casefold() == ".py":
            paths.append(
                str(candidate) if candidate.is_absolute() else candidate.as_posix()
            )

    ruff_targets = paths or ["."]
    ruff = _run(
        [sys.executable, "-m", "ruff", "check", *ruff_targets],
        root,
        timeout,
    )
    pytest = _run([sys.executable, "-m", "pytest", "-q"], root, timeout)
    pytest.update(_counts(pytest["stdout"] + "\n" + pytest["stderr"]))
    return {
        "passed": ruff["passed"] is True and pytest["passed"] is True,
        "ruff": ruff,
        "pytest": pytest,
    }


def run_python_file(
    path: str | Path,
    args: list[str] | tuple[str, ...] = (),
    *,
    timeout: int = 30,
) -> dict[str, Any]:
    """Run one Python file and report success only for an explicit zero exit."""
    target = validate_not_private(Path(path).resolve())
    validate_parameter_paths({"file_path": str(target)})
    if not target.is_file() or target.suffix.casefold() != ".py":
        raise ValueError("Python execution target must be an existing .py file.")
    command = [sys.executable, str(target), *(str(arg) for arg in args)]
    return _run(command, target.parent, timeout)


def _copy_ignore(directory: str, names: list[str]) -> set[str]:
    base = Path(directory)
    ignored = set()
    for name in names:
        candidate = base / name
        folded = name.casefold()
        if (
            folded in _COPY_EXCLUDED
            or candidate.is_symlink()
            or folded == ".env"
            or folded.startswith(".env.")
            or candidate.suffix.casefold() in {".der", ".key", ".pem", ".p12", ".pfx"}
            or name in {"api_keys.json", "long_term.json"}
            or any(
                marker in folded
                for marker in (
                    "api_key", "api-key", "apikey", "credential",
                    "private_key", "secret", "access_token", "refresh_token",
                )
            )
        ):
            ignored.add(name)
    return ignored


def verify_staged_changes(
    project_root: str | Path,
    changes: dict[str, str],
    changed_files: list[str] | tuple[str, ...],
    *,
    timeout: int = 300,
    check_runner=None,
    post_check=None,
) -> dict[str, Any]:
    """Verify staged buffers in an isolated source mirror, never in the live tree."""
    root = validate_not_private(Path(project_root).resolve())
    with tempfile.TemporaryDirectory(prefix="jarvis-code-stage-") as temporary:
        mirror = Path(temporary) / "project"
        shutil.copytree(root, mirror, ignore=_copy_ignore, symlinks=True)
        for relative, content in changes.items():
            target = validate_not_private(mirror / relative)
            if os.path.commonpath((str(target), str(mirror))) != str(mirror):
                raise ValueError(f"staged path escapes verification mirror: {relative}")
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8", newline="")
        runner = check_runner or run_checks
        result = runner(mirror, changed_files=changed_files, timeout=timeout)
        if result.get("passed") is True and post_check is not None:
            extra = post_check(mirror, list(changed_files))
            result["execution"] = extra
            result["passed"] = extra.get("passed") is True
        return result

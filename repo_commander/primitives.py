"""Bounded file, search, write, and command primitives for managed repositories."""

from __future__ import annotations

import fnmatch
import os
import re
import shlex
import shutil
import subprocess
from pathlib import Path, PureWindowsPath
from typing import Any

from core.security_guard import (
    validate_command_not_private,
    validate_not_private,
    validate_parameter_paths,
)
from repo_commander.sandbox import RepoSandbox, is_secret_path

_IGNORED_DIRECTORIES = {".git", ".venv", "node_modules"}
_MAX_READ_BYTES = 1_000_000
_MAX_SEARCH_BYTES = 256_000
_MAX_SEARCH_FILES = 5_000
_MAX_RESULTS = 500


def _repo_root(repo_path: str | os.PathLike[str]) -> tuple[Path, RepoSandbox]:
    root = validate_not_private(repo_path)
    if not root.is_dir():
        raise FileNotFoundError(f"Managed repository source directory not found: {root}")
    if root.name.casefold() != "source" or root.parent.parent.name.casefold() != "external_repos":
        raise PermissionError("Repository primitives require a managed external_repos/<name>/source directory.")
    sandbox = RepoSandbox(root.parent.parent.parent, root.parent.name)
    sandbox.ensure_layout()
    if root != sandbox.source.resolve():
        raise PermissionError("Repository path does not match the managed repository source directory.")
    return root, sandbox


def _safe_relative_path(root: Path, rel_path: str | os.PathLike[str], *, allow_example: bool = True) -> Path:
    raw = os.fspath(rel_path)
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError("rel_path must be a non-empty relative path.")
    posix = Path(raw)
    windows = PureWindowsPath(raw)
    if posix.is_absolute() or windows.is_absolute() or windows.drive:
        raise ValueError("Repository paths must be relative.")
    parts = raw.replace("\\", "/").split("/")
    if any(part in {"", ".", ".."} for part in parts):
        raise ValueError("Repository paths cannot contain traversal or empty components.")
    relative = Path(*parts)
    if is_secret_path(relative) and not (
        allow_example and relative.as_posix().casefold() == ".env.example"
    ):
        raise PermissionError("Secret and environment files are not accessible to repository primitives.")

    candidate = root
    for part in parts:
        candidate = candidate / part
        if candidate.is_symlink() or bool(getattr(candidate, "is_junction", lambda: False)()):
            raise PermissionError("Repository symbolic links are not accessible to repository primitives.")
    resolved = validate_not_private(candidate)
    if not RepoSandbox._within(resolved, root):
        raise PermissionError("Repository path escaped its managed source directory.")
    return resolved


def read_repo_file(
    repo_path: str | os.PathLike[str],
    rel_path: str | os.PathLike[str],
    max_bytes: int = 32000,
) -> str:
    """Read a bounded UTF-8 file from a managed repository source directory."""
    if not isinstance(max_bytes, int) or isinstance(max_bytes, bool) or not 1 <= max_bytes <= _MAX_READ_BYTES:
        raise ValueError(f"max_bytes must be from 1 to {_MAX_READ_BYTES}.")
    root, _sandbox = _repo_root(repo_path)
    path = _safe_relative_path(root, rel_path)
    if not path.is_file():
        raise FileNotFoundError(f"Repository file not found: {rel_path}")
    with path.open("rb") as stream:
        content = stream.read(max_bytes + 1)
    if len(content) > max_bytes:
        raise ValueError(f"Repository file exceeds the {max_bytes}-byte read limit.")
    return content.decode("utf-8")


def search_repo(
    repo_path: str | os.PathLike[str],
    pattern: str,
    glob_pattern: str = "*",
) -> list[dict[str, Any]]:
    """Search relative filenames and bounded UTF-8 text without following links."""
    if not isinstance(pattern, str) or not pattern or len(pattern) > 500:
        raise ValueError("pattern must contain between 1 and 500 characters.")
    if not isinstance(glob_pattern, str) or not glob_pattern or len(glob_pattern) > 500:
        raise ValueError("glob_pattern must contain between 1 and 500 characters.")
    validate_parameter_paths(pattern)
    validate_parameter_paths(glob_pattern)
    glob_pattern = glob_pattern.replace("\\", "/")
    root, _sandbox = _repo_root(repo_path)
    needle = pattern.casefold()
    results: list[dict[str, Any]] = []
    scanned_files = 0
    for current, dirs, filenames in os.walk(root, followlinks=False):
        current_path = Path(current)
        dirs[:] = [
            name for name in dirs
            if name.casefold() not in _IGNORED_DIRECTORIES
            and not (current_path / name).is_symlink()
            and not bool(getattr(current_path / name, "is_junction", lambda: False)())
        ]
        for filename in filenames:
            path = current_path / filename
            if path.is_symlink() or bool(getattr(path, "is_junction", lambda: False)()):
                continue
            relative = path.relative_to(root).as_posix()
            if is_secret_path(relative) and relative.casefold() != ".env.example":
                continue
            if not fnmatch.fnmatchcase(relative.casefold(), glob_pattern.casefold()):
                continue
            scanned_files += 1
            if scanned_files > _MAX_SEARCH_FILES:
                return results
            if needle in relative.casefold():
                results.append({"path": relative, "line": None, "match": "filename"})
            try:
                with path.open("rb") as stream:
                    data = stream.read(_MAX_SEARCH_BYTES + 1)
                if len(data) > _MAX_SEARCH_BYTES or b"\0" in data:
                    continue
                text = data.decode("utf-8")
            except (OSError, UnicodeError):
                continue
            for line_number, line in enumerate(text.splitlines(), 1):
                if needle in line.casefold():
                    results.append({
                        "path": relative,
                        "line": line_number,
                        "match": line[:500],
                    })
                    if len(results) >= _MAX_RESULTS:
                        return results
            if len(results) >= _MAX_RESULTS:
                return results
    return results


def write_repo_file(
    repo_path: str | os.PathLike[str],
    rel_path: str | os.PathLike[str],
    content: str,
) -> str:
    """Create or replace a UTF-8 file strictly inside the managed source root."""
    if not isinstance(content, str):
        raise TypeError("content must be a string.")
    if len(content.encode("utf-8")) > _MAX_READ_BYTES:
        raise ValueError(f"content exceeds the {_MAX_READ_BYTES}-byte write limit.")
    validate_parameter_paths(content)
    root, _sandbox = _repo_root(repo_path)
    path = _safe_relative_path(root, rel_path, allow_example=False)
    path.parent.mkdir(parents=True, exist_ok=True)
    path = _safe_relative_path(root, rel_path, allow_example=False)
    if path.is_symlink() or not RepoSandbox._within(path.resolve(), root):
        raise PermissionError("Repository symbolic links are not writable.")
    path.write_text(content, encoding="utf-8", newline="\n")
    return str(path)


def _requires_confirmation(arguments: list[str]) -> bool:
    tokens = [
        Path(argument.strip("\"'")).name.casefold().removesuffix(".cmd").removesuffix(".exe")
        for argument in arguments
    ]
    joined = " ".join(arguments).casefold()
    for index, token in enumerate(tokens):
        following = tokens[index + 1] if index + 1 < len(tokens) else ""
        if token in {
            "curl", "wget", "invoke-webrequest", "invoke-restmethod", "scp",
            "ssh", "npx", "gh",
        }:
            return True
        if token in {"rm", "rmdir", "del", "erase", "format"}:
            return True
        if token == "pip" and following in {"install", "uninstall"}:
            return True
        if token == "npm" and following in {"install", "uninstall", "publish"}:
            return True
        if token == "git" and following in {
            "push", "clean", "clone", "fetch", "pull", "checkout",
        }:
            return True
        if token == "git" and following == "reset" and "--hard" in tokens[index + 2:]:
            return True
        if token == "docker" and following == "push":
            return True
        if token == "gh" and following in {"release", "pr"} and any(
            item in {"create", "merge", "edit"} for item in tokens[index + 2:]
        ):
            return True
        if token == "terraform" and following in {"apply", "destroy"}:
            return True
    return bool(re.search(r"\b(?:https?://|git@[^ ]+)", joined))


def run_repo_shell(
    repo_path: str | os.PathLike[str],
    command: str | list[str] | tuple[str, ...],
    timeout: float = 60,
    *,
    confirmed: bool = False,
) -> dict[str, Any]:
    """Run a bounded argument-vector command with quarantined home/temp/PATH."""
    root, sandbox = _repo_root(repo_path)
    if not isinstance(timeout, (int, float)) or isinstance(timeout, bool) or not 1 <= timeout <= 600:
        raise ValueError("timeout must be between 1 and 600 seconds.")
    if isinstance(command, str):
        arguments = shlex.split(command, posix=os.name != "nt")
        arguments = [
            item[1:-1]
            if len(item) >= 2 and item[0] == item[-1] and item[0] in {"'", '"'}
            else item
            for item in arguments
        ]
    elif isinstance(command, (list, tuple)):
        arguments = list(command)
    else:
        raise TypeError("command must be a string or a sequence of strings.")
    if not arguments or not all(isinstance(item, str) and item for item in arguments):
        raise ValueError("command must contain non-empty string arguments.")
    validate_command_not_private(arguments)
    outbound_or_destructive = _requires_confirmation(arguments)
    if confirmed is not True:
        message = (
            "Outbound or destructive repository commands require confirmed=True."
            if outbound_or_destructive
            else "Executing repository commands requires confirmed=True."
        )
        raise PermissionError(message)
    executable = arguments[0]
    executable_path = Path(executable)
    if executable_path.is_absolute() or PureWindowsPath(executable).is_absolute() or PureWindowsPath(executable).drive:
        resolved_executable = executable_path.resolve(strict=False)
        path_executable = shutil.which(executable)
        if (
            not RepoSandbox._within(resolved_executable, sandbox.root)
            and path_executable is None
        ):
            raise PermissionError("Absolute command executables must be repository-local or available on PATH.")
    elif "/" in executable or "\\" in executable:
        if ".." in executable.replace("\\", "/").split("/"):
            raise PermissionError("Command executable path traversal is blocked.")
        if not RepoSandbox._within((root / executable).resolve(strict=False), root):
            raise PermissionError("Command executable must remain inside the managed repository.")
    for argument in arguments[1:]:
        value = argument.partition("=")[2] if argument.startswith("-") and "=" in argument else argument
        components = value.replace("\\", "/").split("/")
        if ".." in components:
            raise PermissionError("Command path traversal is blocked.")
        if Path(value).is_absolute() or PureWindowsPath(value).is_absolute() or PureWindowsPath(value).drive:
            resolved = Path(value).resolve(strict=False)
            if not RepoSandbox._within(resolved, root):
                raise PermissionError("Command paths must remain inside the managed repository.")
    env = sandbox.isolated_environment()
    venv = sandbox.venv / ("Scripts" if os.name == "nt" else "bin")
    if venv.is_dir():
        env["PATH"] = os.pathsep.join(
            [str(venv), env.get("PATH", "")]
        ).rstrip(os.pathsep)
    try:
        result = subprocess.run(
            arguments,
            cwd=str(root),
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=float(timeout),
            shell=False,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        stdout = exc.stdout.decode(errors="replace") if isinstance(exc.stdout, bytes) else (exc.stdout or "")
        stderr = exc.stderr.decode(errors="replace") if isinstance(exc.stderr, bytes) else (exc.stderr or "")
        return {
            "exit_code": None,
            "stdout": stdout[-20000:],
            "stderr": stderr[-20000:],
            "timed_out": True,
        }
    except OSError as exc:
        return {
            "exit_code": None,
            "stdout": "",
            "stderr": f"{type(exc).__name__}: {exc}",
            "timed_out": False,
        }
    return {
        "exit_code": result.returncode,
        "stdout": result.stdout[-20000:],
        "stderr": result.stderr[-20000:],
        "timed_out": False,
    }

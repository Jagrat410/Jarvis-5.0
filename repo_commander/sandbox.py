"""Filesystem boundaries and isolated subprocess execution for external repos."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from core.security_guard import (
    validate_command_not_private,
    validate_not_private,
    validate_parameter_paths,
)

_REPO_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$")
_SECRET_PARTS = {
    ".ssh",
    "credentials",
    "secrets",
}
_SECRET_SUFFIXES = {".key", ".pem", ".p12", ".pfx", ".der"}
_SECRET_MARKERS = ("credential", "secret", "private_key", "api_key", "token")
_GITHUB_TOKEN_KEYS = {"GITHUB_CLASSIC_TOKEN", "GITHUB_PAT", "GITHUB_TOKEN"}


def validate_repo_name(name: str) -> str:
    if not isinstance(name, str) or not _REPO_NAME_RE.fullmatch(name):
        raise ValueError("Repository name must contain only letters, digits, dot, underscore or hyphen.")
    if name in {".", ".."} or name.casefold().startswith(".env"):
        raise ValueError("Repository name is reserved.")
    return name


def npm_command(args: Sequence[str]) -> list[str]:
    npm = shutil.which("npm") or shutil.which("npm.cmd")
    if not npm:
        raise FileNotFoundError("npm was not found on PATH.")
    if os.name == "nt" and Path(npm).suffix.casefold() in {".cmd", ".bat"}:
        node = shutil.which("node")
        cli = Path(npm).parent / "node_modules" / "npm" / "bin" / "npm-cli.js"
        if not node or not cli.is_file():
            raise FileNotFoundError("Could not resolve node.exe and npm-cli.js for shell-free npm execution.")
        return [node, str(cli), *args]
    return [npm, *args]


def is_secret_path(path: str | Path) -> bool:
    candidate = Path(path)
    parts = {part.casefold() for part in candidate.parts}
    name = candidate.name.casefold()
    return (
        any(part == ".env" or part.startswith(".env.") for part in parts)
        or bool(parts & _SECRET_PARTS)
        or candidate.suffix.casefold() in _SECRET_SUFFIXES
        or any(marker in name for marker in _SECRET_MARKERS)
    )


def _is_link(path: Path) -> bool:
    return path.is_symlink() or bool(getattr(path, "is_junction", lambda: False)())


@dataclass(frozen=True)
class RepoSandbox:
    project_root: Path
    name: str

    def __post_init__(self) -> None:
        root = validate_not_private(self.project_root).resolve()
        name = validate_repo_name(self.name)
        object.__setattr__(self, "project_root", root)
        object.__setattr__(self, "name", name)

    @property
    def external_root(self) -> Path:
        return self.project_root / "external_repos"

    @property
    def root(self) -> Path:
        return self.external_root / self.name

    @property
    def source(self) -> Path:
        return self.root / "source"

    @property
    def output(self) -> Path:
        return self.root / "work_output"

    @property
    def venv(self) -> Path:
        return self.root / ".venv"

    @property
    def python(self) -> Path:
        if os.name == "nt":
            return self.venv / "Scripts" / "python.exe"
        return self.venv / "bin" / "python"

    @property
    def manifest(self) -> Path:
        return self.root / ".jarvis_manifest.json"

    def ensure_layout(self) -> None:
        if self.external_root.is_symlink():
            raise PermissionError("external_repos cannot be a symbolic link.")
        external = validate_not_private(self.external_root)
        if not self._within(external, self.project_root):
            raise PermissionError("external_repos resolves outside the project root.")
        for protected in (self.source, self.venv, self.manifest):
            if _is_link(protected):
                raise PermissionError(f"Repository path cannot be a symbolic link: {protected.name}")
            resolved = validate_not_private(protected)
            if not self._within(resolved, self.root):
                raise PermissionError(f"Repository path escaped its quarantine: {protected.name}")
        for directory in (
            self.external_root,
            self.root,
            self.output,
            self.root / ".tmp",
            self.root / ".home",
            self.root / ".xdg-data",
            self.root / ".config",
        ):
            if _is_link(directory):
                raise PermissionError(f"Sandbox directory cannot be a symbolic link: {directory.name}")
            checked = validate_not_private(directory)
            if not self._within(checked, self.external_root):
                raise PermissionError("Repository sandbox path escaped external_repos.")
            checked.mkdir(parents=True, exist_ok=True)

    def resolve_source_path(self, relative: str | Path, *, must_exist: bool = True) -> Path:
        self.ensure_layout()
        raw = Path(relative)
        if raw.is_absolute() or any(part in {"..", ""} for part in raw.parts):
            raise ValueError("Repository paths must be relative and cannot traverse upward.")
        if is_secret_path(raw):
            raise PermissionError("Secret and environment files are not accessible to repo tasks.")
        candidate = self.source
        for part in raw.parts:
            candidate = candidate / part
            if _is_link(candidate):
                raise PermissionError("Repository symbolic links are not accessible to tasks.")
        resolved = validate_not_private(candidate)
        if is_secret_path(resolved.relative_to(self.source)):
            raise PermissionError("Resolved repository path points to a secret or environment file.")
        if not self._within(resolved, self.source):
            raise PermissionError("Repository path escaped its source directory.")
        validate_parameter_paths({"file_path": str(resolved)})
        if must_exist and not resolved.exists():
            raise FileNotFoundError(f"Repository path does not exist: {raw}")
        return resolved

    def resolve_output_path(self, relative: str | Path) -> Path:
        self.ensure_layout()
        raw = Path(relative)
        if raw.is_absolute() or any(part in {"..", ""} for part in raw.parts):
            raise ValueError("Output paths must be relative to work_output.")
        if is_secret_path(raw):
            raise PermissionError("Writing secret/environment files is blocked.")
        candidate = self.output
        for part in raw.parts:
            candidate = candidate / part
            if _is_link(candidate):
                raise PermissionError("Output symbolic links are not allowed.")
        resolved = validate_not_private(candidate)
        if not self._within(resolved, self.output):
            raise PermissionError("Output path escaped the repository work_output directory.")
        validate_parameter_paths({"file_path": str(resolved)})
        return resolved

    def isolated_environment(self, *, cdp_endpoint: str | None = None) -> dict[str, str]:
        self.ensure_layout()
        inherited = os.environ
        env = {
            key: inherited[key]
            for key in ("PATH", "PATHEXT", "SYSTEMROOT", "WINDIR", "COMSPEC")
            if key in inherited
        }
        for key in _GITHUB_TOKEN_KEYS:
            env.pop(key, None)
        if "PATH" in env:
            path_entries = []
            for entry in env["PATH"].split(os.pathsep):
                if not entry:
                    continue
                try:
                    resolved = Path(entry).resolve()
                except OSError:
                    continue
                if self._within(resolved, self.project_root):
                    continue
                path_entries.append(entry)
            venv_bin = self.venv / ("Scripts" if os.name == "nt" else "bin")
            env["PATH"] = os.pathsep.join([str(venv_bin), *path_entries])
        home = str(self.root / ".home")
        temp = str(self.root / ".tmp")
        env.update({
            "HOME": home,
            "USERPROFILE": home,
            "APPDATA": str(self.root / ".config"),
            "LOCALAPPDATA": str(self.root / ".config"),
            "TMP": temp,
            "TEMP": temp,
            "TMPDIR": temp,
            "XDG_DATA_HOME": str(self.root / ".xdg-data"),
            "XDG_CONFIG_HOME": str(self.root / ".config"),
            "XDG_CACHE_HOME": str(self.root / ".tmp"),
            "PYTHONNOUSERSITE": "1",
        })
        if cdp_endpoint is not None:
            match = re.fullmatch(r"http://127\.0\.0\.1:(\d{1,5})", cdp_endpoint)
            if not match or not 1 <= int(match.group(1)) <= 65535:
                raise ValueError("CDP endpoint must use the local 127.0.0.1 address.")
            env["CDP_ENDPOINT"] = cdp_endpoint
            env["CHROME_CDP_URL"] = cdp_endpoint
        return env

    def run(
        self,
        command: Sequence[str],
        *,
        timeout: int = 300,
        confirmed: bool = False,
        cdp_endpoint: str | None = None,
    ) -> dict[str, Any]:
        if not command or not all(isinstance(part, str) and part for part in command):
            raise ValueError("Command must be a non-empty list of strings.")
        if not isinstance(timeout, int) or isinstance(timeout, bool) or not 1 <= timeout <= 3600:
            raise ValueError("timeout must be an integer from 1 to 3600 seconds.")
        if confirmed is not True:
            return {
                "status": "awaiting_confirmation",
                "returncode": None,
                "stdout": "",
                "stderr": "",
                "created_files": [],
                "confirmation_required": True,
            }
        validate_command_not_private(list(command))
        validate_parameter_paths(list(command))
        self.ensure_layout()
        before = self._output_files()
        try:
            result = subprocess.run(
                list(command),
                cwd=str(self.output),
                env=self.isolated_environment(cdp_endpoint=cdp_endpoint),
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
                "status": "timed_out",
                "returncode": None,
                "stdout": stdout[-20000:],
                "stderr": stderr[-20000:],
                "created_files": self._new_files(before),
                "confirmation_required": False,
            }
        except OSError as exc:
            return {
                "status": "spawn_failed",
                "returncode": None,
                "stdout": "",
                "stderr": f"{type(exc).__name__}: {exc}",
                "created_files": self._new_files(before),
                "confirmation_required": False,
            }
        after = self._output_files()
        return {
            "status": "completed" if result.returncode == 0 else "failed",
            "returncode": result.returncode,
            "stdout": result.stdout[-20000:],
            "stderr": result.stderr[-20000:],
            "created_files": sorted(after - before),
            "confirmation_required": False,
        }

    def _new_files(self, before: set[str]) -> list[str]:
        return sorted(self._output_files() - before)

    def _output_files(self) -> set[str]:
        files = set()
        for current, dirs, filenames in os.walk(self.output, followlinks=False):
            current_path = Path(current)
            dirs[:] = [
                name for name in dirs
                if not _is_link(current_path / name)
            ]
            for name in filenames:
                path = current_path / name
                if path.is_file() and not _is_link(path):
                    files.add(path.relative_to(self.output).as_posix())
        return files

    def create_python_environment(self, *, timeout: int = 300) -> dict[str, Any]:
        self.ensure_layout()
        if self.python.is_file():
            return {"status": "ready", "python": str(self.python)}
        result = self.run(
            [os.fspath(shutil.which("python") or os.sys.executable), "-m", "venv", str(self.venv)],
            timeout=timeout,
            confirmed=True,
        )
        result["python"] = str(self.python)
        if result["status"] == "completed":
            result["status"] = "ready"
        return result

    @staticmethod
    def _within(path: Path, parent: Path) -> bool:
        try:
            return os.path.commonpath((str(path.resolve()), str(parent.resolve()))) == str(parent.resolve())
        except ValueError:
            return False


def sandbox_for(project_root: str | Path, repo_name: str) -> RepoSandbox:
    return RepoSandbox(Path(project_root), validate_repo_name(repo_name))

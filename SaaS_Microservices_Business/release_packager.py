"""Verification-gated PyInstaller packaging with fail-closed source sanitizing."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
from collections.abc import Callable
from pathlib import Path

from .saas_factory import SaaSFactory, SaaSFactoryError

_SECRET_ASSIGNMENT = re.compile(
    r"""(?imx)^(\s*(?:(?:export\s+)?(?:const|let|var)\s+)?
        [A-Z0-9_]*(?:API[_-]?KEY|TOKEN|SECRET|PASSWORD)[A-Z0-9_]*
        \s*=\s*)(["'])(?!\$\{)([^"'\r\n]{8,})\2"""
)
_SECRET_JSON_VALUE = re.compile(
    r"""(?imx)(["']?(?:API[_-]?KEY|TOKEN|SECRET|PASSWORD)["']?\s*:\s*)
        (["'])(?!\$\{)([^"'\r\n]{8,})\2"""
)
_INLINE_TOKEN = re.compile(r"\b(?:sk_live_|sk_test_|gh[pousr]_|github_pat_)[A-Za-z0-9_-]{12,}")
_ABSOLUTE_PERSONAL_PATH = re.compile(
    r"""(?i)(["'])((?:[A-Z]:\\+Users\\+[^\\/"']+|/Users/[^/"']+)[^"']*)\1"""
)
_EXCLUDED_DIRS = {
    ".git",
    ".venv",
    "venv",
    "__pycache__",
    "build",
    "dist",
    ".pytest_cache",
    ".ruff_cache",
    ".mypy_cache",
}
_EXCLUDED_FILES = {".env", ".env.local", ".env.production"}
_TEXT_SUFFIXES = {".py", ".toml", ".txt", ".md", ".json", ".yaml", ".yml", ".html", ".css", ".js"}


class ReleasePackager:
    def __init__(
        self,
        root: str | Path | None = None,
        *,
        runner: Callable = subprocess.run,
    ) -> None:
        self.factory = SaaSFactory(root, runner=runner)
        self.root = self.factory.root
        self.runner = runner

    def sanitize_source(self, project: Path, destination: Path) -> None:
        for directory, dirnames, filenames in os.walk(project, followlinks=False):
            dirnames[:] = [
                name for name in dirnames if not self._is_transient_dir(name)
            ]
            entries = [Path(directory) / name for name in (*dirnames, *filenames)]
            if any(path.is_symlink() for path in entries):
                raise SaaSFactoryError("Packaging refused: project contains symbolic links.")

        def ignore(directory, names):
            ignored = set()
            for name in names:
                path = Path(directory) / name
                if (
                    (path.is_dir() and self._is_transient_dir(name))
                    or name in _EXCLUDED_FILES
                    or name.endswith((".pem", ".key", ".p12"))
                    or name.startswith(".saas_")
                ):
                    ignored.add(name)
            return ignored

        shutil.copytree(project, destination, ignore=ignore)
        for directory, dirnames, filenames in os.walk(destination, followlinks=False):
            dirnames[:] = [
                name for name in dirnames if not self._is_transient_dir(name)
            ]
            for name in filenames:
                path = Path(directory) / name
                if not path.is_file():
                    continue
                self._sanitize_file(path)

    @staticmethod
    def _is_transient_dir(name: str) -> bool:
        normalized = str(name).casefold()
        return (
            normalized in _EXCLUDED_DIRS
            or "pycache" in normalized
        )

    @staticmethod
    def _sanitize_file(path: Path) -> None:
        if (
            path.suffix.lower() not in _TEXT_SUFFIXES
            and path.name not in {".gitignore", ".dockerignore", "LICENSE", "Makefile"}
        ):
            raise SaaSFactoryError(
                f"Packaging refused: unsupported binary or non-source file {path.name}."
            )
        try:
            text = path.read_text(encoding="utf-8")
        except UnicodeDecodeError as exc:
            raise SaaSFactoryError(f"Could not inspect source file {path.name}.") from exc
        text = _SECRET_ASSIGNMENT.sub(lambda match: f'{match.group(1)}""', text)
        text = _SECRET_JSON_VALUE.sub(lambda match: f'{match.group(1)}""', text)
        text = _INLINE_TOKEN.sub("", text)
        text = _ABSOLUTE_PERSONAL_PATH.sub(
            lambda match: f"{match.group(1)}{match.group(1)}",
            text,
        )
        path.write_text(text, encoding="utf-8")
        if (
            _INLINE_TOKEN.search(text)
            or _SECRET_ASSIGNMENT.search(text)
            or _SECRET_JSON_VALUE.search(text)
            or _ABSOLUTE_PERSONAL_PATH.search(text)
        ):
            raise SaaSFactoryError(
                f"Packaging refused: sensitive material remains in {path.name}."
            )

    def package(
        self,
        name: str,
        *,
        windowed: bool | None = None,
        timeout: int = 300,
    ) -> Path:
        project = self.factory.project_path(name)
        self.factory._require_verified(project)
        entrypoint = project / "app.py"
        if not entrypoint.is_file():
            raise SaaSFactoryError("Packaging requires an app.py entry point.")
        use_windowed = self.factory.uses_gui(name) if windowed is None else windowed
        release_dir = self.factory.releases / project.name
        release_dir.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(
            prefix="saas-sanitize-",
            dir=self.factory.releases,
        ) as temp:
            sanitized = Path(temp) / project.name
            self.sanitize_source(project, sanitized)
            self._verify_sanitized_copy(sanitized, timeout)
            command = [
                self._python_executable(),
                "-m",
                "PyInstaller",
                "--onefile",
                "--noconfirm",
                "--clean",
                *(["--windowed"] if use_windowed else []),
                "--name",
                project.name,
                "--distpath",
                str(release_dir),
                "--workpath",
                str(Path(temp) / "build"),
                str(sanitized / "app.py"),
            ]
            result = self.runner(
                command,
                cwd=sanitized,
                capture_output=True,
                text=True,
                timeout=timeout,
                check=False,
            )
            if result.returncode:
                raise SaaSFactoryError(
                    f"PyInstaller failed: {(result.stderr or result.stdout or '')[-3000:]}"
                )
        executable = release_dir / f"{project.name}.exe"
        if not executable.is_file():
            raise SaaSFactoryError("PyInstaller reported success but produced no executable.")
        (release_dir / "setup_jarvis.bat").write_text(
            "@echo off\n"
            "setlocal\n"
            f'if not exist "%~dp0{executable.name}" (\n'
            f'  echo Product executable not found: {executable.name}\n'
            "  exit /b 3\n"
            ")\n"
            f'start "" "%~dp0{executable.name}" %*\n',
            encoding="utf-8",
        )
        requirements_file = self.root / "requirements-business.txt"
        if not requirements_file.is_file():
            requirements_file = Path(__file__).resolve().with_name(
                "requirements-business.txt"
            )
        shutil.copy2(requirements_file, release_dir / "requirements-business.txt")
        (release_dir / "release.json").write_text(
            json.dumps(
                {
                    "project": project.name,
                    "executable": executable.name,
                    "verified": True,
                    "sanitized": True,
                    "windowed": use_windowed,
                },
                indent=2,
            ),
            encoding="utf-8",
        )
        return executable

    def _verify_sanitized_copy(self, project: Path, timeout: int) -> None:
        python = self._python_executable()
        for gate, command in (
            ("lint", [python, "-m", "ruff", "check", "."]),
            ("tests", [python, "-m", "pytest", "-q"]),
        ):
            result = self.runner(
                command,
                cwd=project,
                capture_output=True,
                text=True,
                timeout=timeout,
                check=False,
            )
            if result.returncode:
                raise SaaSFactoryError(
                    f"Sanitized release copy failed {gate}: "
                    f"{(result.stderr or result.stdout or '')[-2000:]}"
                )

    def _python_executable(self) -> str:
        return self.factory._verification_python()

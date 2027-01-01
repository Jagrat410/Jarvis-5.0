"""Helpers for resolving the project-local Python runtime."""

from __future__ import annotations

import os
from pathlib import Path


def project_root(entrypoint: str | Path) -> Path:
    return Path(entrypoint).resolve().parent


def project_venv_interpreter(
    root: str | Path,
    current_executable: str | Path,
    *,
    windows: bool | None = None,
) -> Path | None:
    root = Path(root).resolve()
    current_executable = Path(current_executable)
    if windows is None:
        windows = os.name == "nt"

    scripts = root / "venv" / ("Scripts" if windows else "bin")
    if windows and current_executable.name.casefold() == "pythonw.exe":
        names = ("pythonw.exe", "python.exe")
    else:
        names = ("python.exe",) if windows else ("python",)
    return next((scripts / name for name in names if (scripts / name).is_file()), None)


def is_project_venv(root: str | Path, prefix: str | Path) -> bool:
    expected = (Path(root).resolve() / "venv").resolve()
    return os.path.normcase(str(expected)) == os.path.normcase(str(Path(prefix).resolve()))


__all__ = ["is_project_venv", "project_root", "project_venv_interpreter"]

"""Allowlisted local dependency setup and loopback-only project preview servers."""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import threading
import time
from typing import Any
from urllib.error import URLError
from urllib.request import urlopen
import webbrowser

from core.output_paths import validate_safe_output_path
from core.security_guard import validate_command_not_private, validate_not_private
from core.stack_architect import build_project_manifest


_COMMAND_TIMEOUT = 300
_SERVER_TIMEOUT = 25.0
_STARTED: dict[str, list[subprocess.Popen]] = {}
_STARTED_LOCK = threading.Lock()


class TerminalExecutionError(RuntimeError):
    """A bounded local setup or server-start operation failed."""


def _validate_project(project_dir: str | Path) -> tuple[Path, dict[str, Any]]:
    root = validate_safe_output_path(Path(project_dir).expanduser())
    marker = validate_safe_output_path(root / ".jarvis-project.json")
    if not marker.is_file():
        raise TerminalExecutionError(
            "The selected directory is not a JARVIS-generated project."
        )
    try:
        manifest = json.loads(marker.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise TerminalExecutionError("Project manifest is invalid.") from exc
    if not isinstance(manifest, dict):
        raise TerminalExecutionError("Project manifest must be a JSON object.")
    try:
        expected = build_project_manifest(
            manifest.get("description"),
            manifest.get("display_name"),
            manifest.get("stack_type"),
        )
    except (TypeError, ValueError) as exc:
        raise TerminalExecutionError("Project manifest is unsupported.") from exc
    if (
        manifest != expected
        or root.name != expected["project_name"]
    ):
        raise TerminalExecutionError(
            "Project manifest does not match an approved local template."
        )
    if expected["dependencies"]["pip"]:
        validate_safe_output_path(root / ".venv")
        validate_safe_output_path(root / ".pip-cache")
    npm_dependencies = expected["dependencies"]["npm"]
    if npm_dependencies.get("dependencies") or npm_dependencies.get("devDependencies"):
        npm_root = root / "frontend" if expected["stack_type"] == "fastapi_react" else root
        validate_safe_output_path(npm_root)
        for npm_write_path in (
            npm_root / ".npm-cache",
            npm_root / "node_modules",
            npm_root / "package-lock.json",
        ):
            validate_safe_output_path(npm_write_path)
    requirements = expected["dependencies"]["pip"]
    if requirements:
        try:
            requirements_path = validate_safe_output_path(root / "requirements.txt")
            actual_requirements = requirements_path.read_text(
                encoding="utf-8",
            )
        except OSError as exc:
            raise TerminalExecutionError("Project dependency file is missing.") from exc
        if actual_requirements != "\n".join(requirements) + "\n":
            raise TerminalExecutionError(
                "Project dependency file differs from its approved manifest."
            )
    if npm_dependencies.get("dependencies") or npm_dependencies.get("devDependencies"):
        npm_root = root / "frontend" if expected["stack_type"] == "fastapi_react" else root
        try:
            package_path = validate_safe_output_path(npm_root / "package.json")
            package = json.loads(package_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise TerminalExecutionError("Project package manifest is invalid.") from exc
        expected_package = {
            "name": (
                f"{expected['project_name']}-frontend"
                if expected["stack_type"] == "fastapi_react"
                else expected["project_name"]
            ),
            "private": True,
            "version": "1.0.0",
            **({"type": "module"} if expected["stack_type"] == "fastapi_react" else {}),
            "scripts": (
                {"dev": "vite"}
                if expected["stack_type"] == "fastapi_react"
                else {"start": "node server.js"}
            ),
            **npm_dependencies,
        }
        if package != expected_package:
            raise TerminalExecutionError(
                "Project package manifest differs from its approved template."
            )
    return root, expected


def _run_checked(command: list[str], cwd: Path, *, timeout: int) -> None:
    cwd = validate_not_private(cwd)
    validate_command_not_private(command)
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
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise TerminalExecutionError(
            f"Local setup command failed ({type(exc).__name__})."
        ) from exc
    if result.returncode:
        detail = (result.stderr or result.stdout or "").strip().splitlines()
        message = detail[-1][:240] if detail else "command returned a non-zero status"
        raise TerminalExecutionError(
            f"Local dependency setup failed: {message}"
        )


def _npm_command(arguments: list[str]) -> list[str]:
    npm = shutil.which("npm")
    if not npm:
        raise TerminalExecutionError(
            "Node.js/npm is required for this project but npm was not found on PATH."
        )
    if os.name == "nt" and Path(npm).suffix.casefold() in {".cmd", ".bat"}:
        command = subprocess.list2cmdline([npm, *arguments])
        return [
            os.environ.get("COMSPEC", "cmd.exe"),
            "/d",
            "/s",
            "/c",
            command,
        ]
    return [npm, *arguments]


def install_dependencies(project_dir: str | Path) -> dict[str, str]:
    """Install only the pinned project template dependencies in local envs."""
    root, manifest = _validate_project(project_dir)
    installed: dict[str, str] = {}
    if manifest["dependencies"]["pip"]:
        venv_dir = root / ".venv"
        python_bin = (
            venv_dir / "Scripts" / "python.exe"
            if os.name == "nt"
            else venv_dir / "bin" / "python"
        )
        if not python_bin.exists():
            _run_checked(
                [sys.executable, "-m", "venv", str(venv_dir)],
                root,
                timeout=60,
            )
        _run_checked(
            [
                str(python_bin),
                "-m",
                "pip",
                "install",
                "--disable-pip-version-check",
                "--no-input",
                "--timeout",
                "30",
                "--cache-dir",
                str(validate_safe_output_path(root / ".pip-cache")),
                "-r",
                str(root / "requirements.txt"),
            ],
            root,
            timeout=_COMMAND_TIMEOUT,
        )
        installed["pip"] = "installed"

    npm_dependencies = manifest["dependencies"]["npm"]
    if npm_dependencies.get("dependencies") or npm_dependencies.get("devDependencies"):
        npm_root = root / "frontend" if manifest["stack_type"] == "fastapi_react" else root
        _run_checked(
            _npm_command([
                "install",
                "--no-audit",
                "--no-fund",
                "--no-progress",
                "--ignore-scripts",
                "--cache",
                str(validate_safe_output_path(npm_root / ".npm-cache")),
                "--logs-dir",
                str(validate_safe_output_path(npm_root / ".npm-cache" / "_logs")),
            ]),
            npm_root,
            timeout=_COMMAND_TIMEOUT,
        )
        installed["npm"] = "installed"
    return installed


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as server:
        server.bind(("127.0.0.1", 0))
        return int(server.getsockname()[1])


def _spawn(
    command: list[str],
    *,
    cwd: Path,
    env: dict[str, str],
) -> subprocess.Popen:
    cwd = validate_not_private(cwd)
    validate_command_not_private(command)
    kwargs: dict[str, Any] = {
        "cwd": str(cwd),
        "env": env,
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.STDOUT,
        "shell": False,
    }
    if os.name == "nt":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    try:
        return subprocess.Popen(command, **kwargs)
    except OSError as exc:
        raise TerminalExecutionError(
            f"Could not start local preview server ({type(exc).__name__})."
        ) from exc


def _wait_ready(process: subprocess.Popen, url: str) -> None:
    deadline = time.monotonic() + _SERVER_TIMEOUT
    last_error = "server did not become ready"
    while time.monotonic() < deadline:
        return_code = process.poll()
        if return_code is not None:
            raise TerminalExecutionError(
                f"Preview server exited during startup (code {return_code})."
            )
        try:
            with urlopen(url, timeout=1.0) as response:
                if 200 <= response.status < 400:
                    return
        except (OSError, URLError, TimeoutError) as exc:
            last_error = type(exc).__name__
        time.sleep(0.2)
    raise TerminalExecutionError(
        f"Preview server did not become ready ({last_error})."
    )


def _terminate(processes: list[subprocess.Popen]) -> None:
    for process in reversed(processes):
        if process.poll() is None:
            try:
                process.terminate()
                process.wait(timeout=3)
            except (OSError, subprocess.TimeoutExpired):
                try:
                    process.kill()
                except OSError:
                    pass


def start_preview(project_dir: str | Path, *, open_browser: bool = True) -> dict[str, Any]:
    """Launch the approved template server(s) on 127.0.0.1 and verify readiness."""
    root, manifest = _validate_project(project_dir)
    stack = manifest["stack_type"]
    env = os.environ.copy()
    processes: list[subprocess.Popen] = []
    servers: list[dict[str, Any]] = []
    python_bin = (
        root / ".venv" / "Scripts" / "python.exe"
        if os.name == "nt"
        else root / ".venv" / "bin" / "python"
    )

    try:
        if stack.startswith("fastapi"):
            backend_port = _free_port()
            backend = _spawn(
                [
                    str(python_bin),
                    "-m",
                    "uvicorn",
                    "backend.main:app",
                    "--host",
                    "127.0.0.1",
                    "--port",
                    str(backend_port),
                ],
                cwd=root,
                env=env,
            )
            processes.append(backend)
            backend_url = f"http://127.0.0.1:{backend_port}"
            _wait_ready(backend, backend_url + "/api/health")
            servers.append({"name": "backend", "url": backend_url, "port": backend_port})
            if stack == "fastapi_react":
                frontend_port = _free_port()
                frontend_env = env.copy()
                frontend_env["JARVIS_BACKEND_PORT"] = str(backend_port)
                npm_cache = validate_safe_output_path(
                    root / "frontend" / ".npm-cache"
                )
                frontend_env["npm_config_cache"] = str(npm_cache)
                frontend_env["npm_config_logs_dir"] = str(npm_cache / "_logs")
                npm_args = [
                    "run",
                    "dev",
                    "--",
                    "--host",
                    "127.0.0.1",
                    "--port",
                    str(frontend_port),
                    "--strictPort",
                ]
                frontend = _spawn(
                    _npm_command(npm_args),
                    cwd=root / "frontend",
                    env=frontend_env,
                )
                processes.append(frontend)
                preview_url = f"http://127.0.0.1:{frontend_port}"
                _wait_ready(frontend, preview_url)
                servers.append({
                    "name": "frontend",
                    "url": preview_url,
                    "port": frontend_port,
                })
            else:
                preview_url = backend_url
        elif stack == "flask_sqlite":
            port = _free_port()
            flask_env = env.copy()
            flask_env["FLASK_DEBUG"] = "0"
            process = _spawn(
                [
                    str(python_bin),
                    "-m",
                    "flask",
                    "--app",
                    "backend.main:app",
                    "run",
                    "--no-reload",
                    "--host",
                    "127.0.0.1",
                    "--port",
                    str(port),
                ],
                cwd=root,
                env=flask_env,
            )
            processes.append(process)
            preview_url = f"http://127.0.0.1:{port}"
            _wait_ready(process, preview_url + "/api/health")
            servers.append({"name": "web", "url": preview_url, "port": port})
        elif stack == "node_express_vanilla":
            node = shutil.which("node")
            if not node:
                raise TerminalExecutionError(
                    "Node.js is required for this project but node was not found on PATH."
                )
            port = _free_port()
            node_env = env.copy()
            node_env["PORT"] = str(port)
            process = _spawn([node, "server.js"], cwd=root, env=node_env)
            processes.append(process)
            preview_url = f"http://127.0.0.1:{port}"
            _wait_ready(process, preview_url + "/api/health")
            servers.append({"name": "web", "url": preview_url, "port": port})
        else:
            raise TerminalExecutionError(f"Unsupported stack: {stack}")

        if open_browser:
            try:
                if not webbrowser.open(preview_url):
                    raise TerminalExecutionError(
                        "The preview server is running, but the default browser "
                        "did not open the local preview."
                    )
            except TerminalExecutionError:
                raise
            except Exception as exc:
                raise TerminalExecutionError(
                    f"The preview server is running, but browser launch failed "
                    f"({type(exc).__name__})."
                ) from exc
        with _STARTED_LOCK:
            _STARTED[str(root)] = processes
        return {
            "project_dir": str(root),
            "stack_type": stack,
            "preview_url": preview_url,
            "servers": servers,
            "process_ids": [process.pid for process in processes],
        }
    except Exception:
        _terminate(processes)
        raise


def stop_preview(project_dir: str | Path) -> bool:
    """Stop only preview processes started by this executor in this runtime."""
    root = validate_safe_output_path(Path(project_dir).expanduser())
    with _STARTED_LOCK:
        processes = _STARTED.pop(str(root), None)
    if not processes:
        return False
    _terminate(processes)
    return True

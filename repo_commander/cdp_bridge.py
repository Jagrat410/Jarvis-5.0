"""Loopback-only Chrome DevTools sessions with a dedicated external profile."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import time
import urllib.error
import urllib.request
from pathlib import Path
from threading import RLock
from typing import Any
from urllib.parse import quote, urlsplit

from core.security_guard import validate_not_private
from repo_commander.process_utils import process_identity, terminate_verified_process
from repo_commander.sandbox import RepoSandbox

_CDP_PROCESS: subprocess.Popen | None = None
_LOCK = RLock()
_TOKEN_KEYS = {"GITHUB_CLASSIC_TOKEN", "GITHUB_PAT", "GITHUB_TOKEN"}


def _profile_root(project_root: str | Path) -> Path:
    project = validate_not_private(Path(project_root).resolve())
    external = project / "external_repos"
    if external.is_symlink():
        raise PermissionError("external_repos cannot be a symbolic link.")
    external = validate_not_private(external)
    if not RepoSandbox._within(external, project):
        raise PermissionError("external_repos resolves outside the project root.")
    profile = external / ".cdp_profile"
    if profile.is_symlink():
        raise PermissionError("CDP profile cannot be a symbolic link.")
    profile = validate_not_private(profile)
    if not RepoSandbox._within(profile, external):
        raise PermissionError("CDP profile escaped external_repos.")
    for directory in (external, profile, profile / "user-data", profile / ".tmp", profile / ".home"):
        if directory.is_symlink():
            raise PermissionError("CDP profile directories cannot be symbolic links.")
        directory.mkdir(parents=True, exist_ok=True)
    return profile


def _state_path(project_root: str | Path) -> Path:
    path = _profile_root(project_root) / "cdp.json"
    if path.is_symlink():
        raise PermissionError("CDP state cannot be a symbolic link.")
    return path


def _write_state(path: Path, state: dict[str, Any]) -> None:
    temporary = path.with_suffix(".json.tmp")
    if temporary.is_symlink():
        raise PermissionError("CDP temporary state cannot be a symbolic link.")
    temporary.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    temporary.replace(path)


def _fetch_json(
    port: int,
    endpoint_path: str,
    *,
    timeout: float = 1.0,
    method: str | None = None,
) -> tuple[Any | None, str | None]:
    url = f"http://127.0.0.1:{port}{endpoint_path}"
    request = urllib.request.Request(url, method=method) if method else url
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(request, timeout=timeout) as response:
            data = json.loads(response.read(64_000).decode("utf-8"))
    except (OSError, ValueError, urllib.error.URLError) as exc:
        return None, f"{type(exc).__name__}: {exc}"
    if not isinstance(data, (dict, list)):
        return None, "ValueError: endpoint returned JSON with an unsupported shape"
    return data, None


def _probe_endpoint(port: int, timeout: float = 1.0) -> dict[str, Any] | None:
    data, _diagnostic = _fetch_json(port, "/json/version", timeout=timeout)
    return data if isinstance(data, dict) else None


def _open_tabs(port: int) -> tuple[list[dict[str, str]], str | None]:
    data, diagnostic = _fetch_json(port, "/json/list")
    if not isinstance(data, list):
        return [], diagnostic or "ValueError: /json/list did not return a list"
    tabs = []
    for item in data:
        if (
            isinstance(item, dict)
            and isinstance(item.get("url"), str)
            and item.get("type", "page") == "page"
        ):
            tabs.append({
                "url": item["url"],
                "title": item.get("title", "") if isinstance(item.get("title", ""), str) else "",
            })
    return tabs, None


def _browser_running(
    state: dict[str, Any],
    endpoint_url: str,
    endpoint_reachable: bool,
) -> bool:
    if endpoint_reachable:
        return True
    requested_port = urlsplit(endpoint_url).port
    if state.get("port") == requested_port:
        process = _CDP_PROCESS
        if process is not None and process.poll() is None:
            return True
    pid = state.get("pid")
    expected_identity = state.get("process_identity")
    return (
        state.get("port") == requested_port
        and isinstance(pid, int)
        and isinstance(expected_identity, str)
        and process_identity(pid) == expected_identity
    )


def _connection_fields(
    *,
    state: dict[str, Any],
    endpoint_url: str,
    version: dict[str, Any] | None,
    version_error: str | None,
    tabs: list[dict[str, str]],
    diagnostic: str | None = None,
) -> dict[str, Any]:
    reachable = version is not None
    return {
        "browser_running": _browser_running(state, endpoint_url, reachable),
        "cdp_endpoint_reachable": reachable,
        "endpoint_url": endpoint_url,
        "open_tabs": tabs,
        "diagnostic": diagnostic or (None if reachable else version_error),
    }


def _validate_target_url(url: str | None) -> str | None:
    if url is None:
        return None
    if not isinstance(url, str) or not url.strip():
        raise ValueError("url must be a non-empty http:// or https:// URL.")
    candidate = url.strip()
    parsed = urlsplit(candidate)
    try:
        port = parsed.port
    except ValueError as exc:
        raise ValueError("url must contain a valid http:// or https:// host and port.") from exc
    if (
        parsed.scheme.casefold() not in {"http", "https"}
        or not parsed.netloc
        or parsed.hostname is None
        or (port is not None and not 1 <= port <= 65535)
        or parsed.username is not None
        or parsed.password is not None
        or any(ord(character) < 32 for character in candidate)
    ):
        raise ValueError("url must be a valid http:// or https:// URL without embedded credentials.")
    return candidate


def _open_url(port: int, url: str) -> dict[str, Any]:
    encoded_url = quote(url, safe="")
    endpoint_path = f"/json/new?{encoded_url}"
    data, put_error = _fetch_json(port, endpoint_path, timeout=2.0, method="PUT")
    if isinstance(data, dict):
        return data
    data, get_error = _fetch_json(port, endpoint_path, timeout=2.0)
    if isinstance(data, dict):
        return data
    diagnostic = get_error or put_error or "ValueError: invalid target metadata"
    raise RuntimeError(f"CDP failed to open the requested URL: {diagnostic}")


def _find_browser() -> str | None:
    browser_roots = []
    configured_root = os.environ.get("PLAYWRIGHT_BROWSERS_PATH")
    if configured_root and configured_root != "0":
        browser_roots.append(Path(configured_root).expanduser())
    if os.name == "nt":
        local_app_data = os.environ.get("LOCALAPPDATA")
        if local_app_data:
            browser_roots.append(Path(local_app_data) / "ms-playwright")
    else:
        browser_roots.append(Path.home() / ".cache" / "ms-playwright")

    candidates = []
    for root in browser_roots:
        if not root.is_dir():
            continue
        try:
            for chromium_dir in root.glob("chromium-*"):
                executables = [
                    chromium_dir / "chrome-win64" / "chrome.exe",
                    chromium_dir / "chrome-win" / "chrome.exe",
                ]
                executables.extend(chromium_dir.glob("chrome-linux*/chrome"))
                for executable in executables:
                    if executable.is_file():
                        try:
                            resolved = executable.resolve()
                        except OSError:
                            continue
                        candidates.append((chromium_dir.name, resolved))
        except OSError:
            continue
    if candidates:
        def revision(candidate: tuple[str, Path]) -> int:
            match = re.search(r"(\d+)$", candidate[0])
            return int(match.group(1)) if match else -1

        candidates.sort(
            key=revision,
            reverse=True,
        )
        return str(candidates[0][1])

    for name in ("chrome", "chrome.exe", "msedge", "msedge.exe"):
        path = shutil.which(name)
        if path:
            return path
    candidates = []
    for variable, relative in (
        ("PROGRAMFILES", Path("Google/Chrome/Application/chrome.exe")),
        ("PROGRAMFILES(X86)", Path("Google/Chrome/Application/chrome.exe")),
        ("LOCALAPPDATA", Path("Google/Chrome/Application/chrome.exe")),
        ("PROGRAMFILES", Path("Microsoft/Edge/Application/msedge.exe")),
        ("PROGRAMFILES(X86)", Path("Microsoft/Edge/Application/msedge.exe")),
        ("LOCALAPPDATA", Path("Microsoft/Edge/Application/msedge.exe")),
    ):
        base = os.environ.get(variable)
        if base:
            candidates.append(Path(base) / relative)
    return next((str(path) for path in candidates if path.is_file()), None)


def _browser_environment(profile: Path) -> dict[str, str]:
    env = os.environ.copy()
    for key in tuple(env):
        if key.upper() in _TOKEN_KEYS:
            env.pop(key, None)
    home = str(profile / ".home")
    temp = str(profile / ".tmp")
    env.update({
        "HOME": home,
        "USERPROFILE": home,
        "TMP": temp,
        "TEMP": temp,
        "TMPDIR": temp,
        "XDG_DATA_HOME": str(profile / ".home" / ".local" / "share"),
        "XDG_CONFIG_HOME": str(profile / ".home" / ".config"),
        "XDG_CACHE_HOME": temp,
    })
    return env


def start_cdp(
    *,
    project_root: str | Path,
    port: int = 9222,
    browser_path: str | None = None,
    attach_existing: bool = False,
    confirmed: bool = False,
    startup_timeout: float = 12.0,
    url: str | None = None,
    headless: bool = False,
) -> dict[str, Any]:
    if not isinstance(port, int) or isinstance(port, bool) or not 1 <= port <= 65535:
        raise ValueError("CDP port must be an integer from 1 to 65535.")
    if not isinstance(startup_timeout, (int, float)) or not 0.1 <= startup_timeout <= 20:
        raise ValueError("startup_timeout must be from 0.1 to 20 seconds.")
    target_url = _validate_target_url(url)
    profile = _profile_root(project_root)
    endpoint = f"http://127.0.0.1:{port}"
    existing_data, existing_error = _fetch_json(port, "/json/version")
    existing = existing_data if isinstance(existing_data, dict) else None
    if existing is not None:
        tabs, tabs_error = _open_tabs(port)
        state = {
            "status": "attached",
            "attached": True,
            "port": port,
            "endpoint": endpoint,
            "browser": existing.get("Browser"),
            "webSocketDebuggerUrl": existing.get("webSocketDebuggerUrl"),
            "updated_at": time.time(),
        }
        diagnostic = tabs_error
        if target_url is not None and not any(tab["url"] == target_url for tab in tabs):
            try:
                state["target"] = _open_url(port, target_url)
                state["opened_url"] = target_url
                tabs, tabs_error = _open_tabs(port)
                diagnostic = tabs_error
                if not tabs or all(tab["url"] == "about:blank" for tab in tabs):
                    remaining_tabs = "no tabs" if not tabs else "only about:blank"
                    diagnostic = (
                        f"CDP accepted the target URL {target_url!r}, but /json/list "
                        f"still contains {remaining_tabs}."
                    )
            except RuntimeError as exc:
                diagnostic = str(exc)
        _write_state(_state_path(project_root), state)
        return {
            **state,
            **_connection_fields(
                state=state,
                endpoint_url=endpoint,
                version=existing,
                version_error=None,
                tabs=tabs,
                diagnostic=diagnostic,
            ),
        }
    if attach_existing:
        return {
            "status": "unreachable",
            "endpoint": endpoint,
            "message": "No existing loopback CDP endpoint was found to attach to.",
            **_connection_fields(
                state={},
                endpoint_url=endpoint,
                version=None,
                version_error=existing_error,
                tabs=[],
            ),
        }
    if confirmed is not True:
        return {
            "status": "awaiting_confirmation",
            "confirmation_required": True,
            "endpoint": endpoint,
            "user_data_dir": str(profile / "user-data"),
            **_connection_fields(
                state={},
                endpoint_url=endpoint,
                version=None,
                version_error=existing_error,
                tabs=[],
            ),
        }

    executable = browser_path or _find_browser()
    if not executable:
        raise FileNotFoundError("Chrome or Edge was not found; supply browser_path to start an isolated CDP session.")
    executable_path = Path(executable).expanduser().resolve()
    if not executable_path.is_file():
        raise FileNotFoundError("The configured Chrome/Edge executable does not exist.")
    user_data = profile / "user-data"
    log_path = profile / "browser.log"
    command = [
        str(executable_path),
        "--remote-debugging-address=127.0.0.1",
        f"--remote-debugging-port={port}",
        f"--user-data-dir={user_data}",
        "--no-first-run",
        "--no-default-browser-check",
    ]
    if headless:
        command.append("--headless=new")
    command.append(target_url or "about:blank")
    flags = (
        getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        | getattr(subprocess, "DETACHED_PROCESS", 0)
        if os.name == "nt"
        else 0
    )
    with _LOCK:
        global _CDP_PROCESS
        with log_path.open("ab") as log_stream:
            _CDP_PROCESS = subprocess.Popen(
                command,
                cwd=str(profile),
                env=_browser_environment(profile),
                stdin=subprocess.DEVNULL,
                stdout=log_stream,
                stderr=subprocess.STDOUT,
                shell=False,
                close_fds=True,
                creationflags=flags,
                start_new_session=os.name != "nt",
            )
        process = _CDP_PROCESS

    state = {
        "status": "starting",
        "attached": False,
        "port": port,
        "endpoint": endpoint,
        "pid": process.pid,
        "process_identity": process_identity(process.pid),
        "browser": str(executable_path),
        "user_data_dir": str(user_data),
        "log_path": str(log_path),
        "updated_at": time.time(),
    }
    state_path = _state_path(project_root)
    _write_state(state_path, state)
    deadline = time.monotonic() + startup_timeout
    version_error = existing_error
    while True:
        data, version_error = _fetch_json(port, "/json/version")
        version = data if isinstance(data, dict) else None
        if version is not None:
            tabs, tabs_error = _open_tabs(port)
            diagnostic = tabs_error
            if target_url is not None and tabs and all(
                tab["url"] == "about:blank" for tab in tabs
            ):
                try:
                    state["target"] = _open_url(port, target_url)
                    state["opened_url"] = target_url
                    tabs, tabs_error = _open_tabs(port)
                    diagnostic = tabs_error
                    if not tabs or all(tab["url"] == "about:blank" for tab in tabs):
                        remaining_tabs = "no tabs" if not tabs else "only about:blank"
                        diagnostic = (
                            f"CDP accepted the target URL {target_url!r}, but /json/list "
                            f"still contains {remaining_tabs}."
                        )
                except RuntimeError as exc:
                    diagnostic = str(exc)
            state.update({
                "status": "running",
                "browser_version": version.get("Browser"),
                "Browser": version.get("Browser"),
                "webSocketDebuggerUrl": version.get("webSocketDebuggerUrl"),
            })
            state["updated_at"] = time.time()
            _write_state(state_path, state)
            return {
                **state,
                **_connection_fields(
                    state=state,
                    endpoint_url=endpoint,
                    version=version,
                    version_error=None,
                    tabs=tabs,
                    diagnostic=diagnostic,
                ),
            }
        if process.poll() is not None:
            diagnostic = (
                f"Chrome/Edge exited before its DevTools endpoint became ready "
                f"(exit status {process.returncode})."
            )
            if version_error:
                diagnostic += f" /json/version: {version_error}"
            state.update({
                "status": "failed",
                "exit_status": process.returncode,
                "diagnostic": diagnostic,
            })
            state["updated_at"] = time.time()
            _write_state(state_path, state)
            return {
                **state,
                **_connection_fields(
                    state=state,
                    endpoint_url=endpoint,
                    version=None,
                    version_error=version_error,
                    tabs=[],
                    diagnostic=diagnostic,
                ),
            }
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            diagnostic = version_error or (
                f"TimeoutError: Chrome/Edge did not expose /json/version "
                f"within {startup_timeout:g} seconds."
            )
            state.update({
                "status": "timeout",
                "diagnostic": diagnostic,
            })
            state["updated_at"] = time.time()
            _write_state(state_path, state)
            return {
                **state,
                **_connection_fields(
                    state=state,
                    endpoint_url=endpoint,
                    version=None,
                    version_error=version_error,
                    tabs=[],
                    diagnostic=diagnostic,
                ),
            }
        time.sleep(min(0.25, remaining))


def cdp_status(*, project_root: str | Path, port: int | None = None) -> dict[str, Any]:
    if port is not None and (
        not isinstance(port, int) or isinstance(port, bool) or not 1 <= port <= 65535
    ):
        raise ValueError("CDP port must be an integer from 1 to 65535.")
    state_path = _state_path(project_root)
    state = {}
    if state_path.is_file():
        state = json.loads(state_path.read_text(encoding="utf-8"))
    selected_port = port if port is not None else state.get("port", 9222)
    if not isinstance(selected_port, int) or not 1 <= selected_port <= 65535:
        raise ValueError("Stored CDP port is invalid.")
    endpoint = f"http://127.0.0.1:{selected_port}"
    data, version_error = _fetch_json(selected_port, "/json/version")
    version = data if isinstance(data, dict) else None
    tabs, tabs_error = _open_tabs(selected_port) if version is not None else ([], None)
    return {
        "status": "connected" if version is not None else "unreachable",
        "endpoint": endpoint,
        "browser": version.get("Browser") if version else state.get("browser"),
        "attached": state.get("attached") is True,
        "pid": state.get("pid"),
        "user_data_dir": state.get("user_data_dir"),
        "log_path": state.get("log_path"),
        **_connection_fields(
            state=state,
            endpoint_url=endpoint,
            version=version,
            version_error=version_error,
            tabs=tabs,
            diagnostic=tabs_error,
        ),
    }


def stop_cdp(*, project_root: str | Path) -> dict[str, Any]:
    global _CDP_PROCESS
    state_path = _state_path(project_root)
    if not state_path.is_file():
        return {"status": "not_running"}
    state = json.loads(state_path.read_text(encoding="utf-8"))
    if state.get("attached") is True:
        return {
            "status": "attached",
            "message": "The attached browser is user-owned and was not stopped.",
            "endpoint": state.get("endpoint"),
        }
    with _LOCK:
        process = _CDP_PROCESS
        if process is not None and process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=2)
            _CDP_PROCESS = None
            state["status"] = "stopped"
        else:
            pid = state.get("pid")
            identity = state.get("process_identity")
            if not isinstance(pid, int) or not terminate_verified_process(pid, identity):
                return {
                    "status": "unknown",
                    "message": "Could not safely verify the persisted browser process; it was not stopped.",
                    "endpoint": state.get("endpoint"),
                }
            state["status"] = "stopping"
    state["updated_at"] = time.time()
    _write_state(state_path, state)
    return {"status": state["status"], "endpoint": state.get("endpoint")}


def get_cdp_endpoint(project_root: str | Path, port: int = 9222) -> str:
    status = cdp_status(project_root=project_root, port=port)
    if status["status"] != "connected":
        raise RuntimeError("CDP was requested but no healthy loopback CDP endpoint is available.")
    return status["endpoint"]

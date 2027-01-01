"""Clone/update GitHub repositories and build a bounded capability manifest."""

from __future__ import annotations

import json
import os
import re
import shutil
import stat
import subprocess
import tempfile
import tomllib
import zipfile
from io import BytesIO
from pathlib import Path, PurePosixPath
from typing import Any
from urllib.parse import quote, urlparse

import requests

from core.security_guard import (
    validate_command_not_private,
    validate_parameter_paths,
)
from repo_commander.sandbox import (
    RepoSandbox,
    is_secret_path,
    npm_command,
    sandbox_for,
    validate_repo_name,
)
from repo_commander.skill_translator import scan_specialists

_PYTHON_ENTRY_FILES = ("cli.py", "main.py", "__main__.py", "server.py")
_MCP_MARKERS = ("fastmcp", "mcpserver", "mcp.server", "from mcp import")
_GITHUB_API = "https://api.github.com"
_TOKEN_ENV_KEYS = ("GITHUB_CLASSIC_TOKEN", "GITHUB_PAT", "GITHUB_TOKEN")
_MAX_ARCHIVE_BYTES = 100 * 1024 * 1024
_MAX_UNPACKED_BYTES = 500 * 1024 * 1024
_MAX_ARCHIVE_FILES = 20_000


def parse_github_source(source: str) -> tuple[str, str]:
    if not isinstance(source, str) or not source.strip():
        raise ValueError("Provide a GitHub URL or owner/repository slug.")
    value = source.strip()
    if "://" not in value:
        value = f"https://github.com/{value}"
    parsed = urlparse(value)
    if parsed.scheme != "https" or (parsed.hostname or "").casefold() != "github.com":
        raise ValueError("Only canonical HTTPS GitHub repositories are supported.")
    if parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise ValueError("GitHub source URL cannot include credentials, query strings, or fragments.")
    parts = [part for part in parsed.path.strip("/").split("/") if part]
    if len(parts) != 2:
        raise ValueError("GitHub source must identify exactly owner/repository.")
    owner, repo = parts
    repo = repo.removesuffix(".git")
    if not re.fullmatch(r"[A-Za-z0-9_.-]+", owner) or not re.fullmatch(
        r"[A-Za-z0-9_.-]+", repo
    ):
        raise ValueError("GitHub owner/repository contains unsupported characters.")
    name = validate_repo_name(f"{owner}--{repo}")
    return f"https://github.com/{owner}/{repo}.git", name


def _github_owner_repo(source: str) -> tuple[str, str, str]:
    clone_url, name = parse_github_source(source)
    parts = [part for part in urlparse(clone_url).path.strip("/").split("/") if part]
    return parts[0], parts[1].removesuffix(".git"), name


def _redact_token_data(value: Any, token: str | None) -> Any:
    if not token:
        return value
    if isinstance(value, str):
        return value.replace(token, "[REDACTED]")
    if isinstance(value, dict):
        return {
            key: _redact_token_data(item, token)
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [_redact_token_data(item, token) for item in value]
    return value


def _read_dotenv_token(project_root: str | Path) -> str | None:
    root = Path(project_root).expanduser().resolve()
    dotenv = root / ".env"
    if dotenv.is_symlink() or not dotenv.is_file():
        return None
    try:
        content = dotenv.read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        return None
    values: dict[str, str] = {}
    for line in content.splitlines():
        entry = line.strip()
        if not entry or entry.startswith("#"):
            continue
        if entry.startswith("export "):
            entry = entry[7:].lstrip()
        key, separator, value = entry.partition("=")
        if not separator or key.strip() not in _TOKEN_ENV_KEYS:
            continue
        token = value.strip()
        if len(token) >= 2 and token[0] == token[-1] and token[0] in {"'", '"'}:
            token = token[1:-1]
        if token and not any(character in token for character in "\r\n"):
            values[key.strip()] = token
    return next((values[key] for key in _TOKEN_ENV_KEYS if values.get(key)), None)


def _github_token(project_root: str | Path) -> str | None:
    for key in _TOKEN_ENV_KEYS:
        token = os.environ.get(key, "").strip()
        if token and not any(character in token for character in "\r\n"):
            return token
    return _read_dotenv_token(project_root)


def _github_headers(token: str | None) -> dict[str, str]:
    headers = {
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "JARVIS-RepoCommander",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def _github_response(
    url: str,
    token: str | None,
    *,
    stream: bool = False,
    timeout: int = 90,
):
    try:
        response = requests.get(
            url,
            headers=_github_headers(token),
            timeout=(min(10, timeout), timeout),
            allow_redirects=True,
            stream=stream,
        )
    except requests.RequestException as exc:
        raise RuntimeError(f"GitHub API request failed ({type(exc).__name__}).") from None
    status = getattr(response, "status_code", 0)
    if status < 200 or status >= 300:
        close = getattr(response, "close", None)
        if callable(close):
            close()
        raise RuntimeError(f"GitHub API request failed with HTTP {status}.")
    return response


def check_github_access(
    source: str,
    *,
    project_root: str | Path,
) -> dict[str, Any]:
    """Verify repository access without returning or persisting credentials."""
    owner, repo, name = _github_owner_repo(source)
    token = _github_token(project_root)
    url = f"{_GITHUB_API}/repos/{quote(owner, safe='')}/{quote(repo, safe='')}"
    response = _github_response(url, token)
    try:
        payload = response.json()
    except (ValueError, AttributeError):
        raise RuntimeError("GitHub API returned invalid repository metadata.") from None
    finally:
        close = getattr(response, "close", None)
        if callable(close):
            close()
    if not isinstance(payload, dict) or not isinstance(payload.get("default_branch"), str):
        raise TypeError("GitHub API repository metadata is missing default_branch.")
    result = {
        "status": "accessible",
        "repo_name": name,
        "full_name": payload.get("full_name"),
        "default_branch": payload["default_branch"],
        "private": payload.get("private"),
        "authenticated": bool(token),
    }
    return _redact_token_data(result, token)


class _ArchiveUnavailable(RuntimeError):
    pass


def _download_archive(url: str, token: str | None, *, timeout: int = 90) -> bytes:
    try:
        response = _github_response(url, token, stream=True, timeout=timeout)
    except RuntimeError as exc:
        raise _ArchiveUnavailable(str(exc)) from None
    archive = bytearray()
    try:
        content_length = response.headers.get("Content-Length")
        if content_length and int(content_length) > _MAX_ARCHIVE_BYTES:
            raise _ArchiveUnavailable("GitHub archive exceeds the download size limit.")
        chunks = response.iter_content(chunk_size=1024 * 1024)
        for chunk in chunks:
            if not chunk:
                continue
            archive.extend(chunk)
            if len(archive) > _MAX_ARCHIVE_BYTES:
                raise _ArchiveUnavailable("GitHub archive exceeds the download size limit.")
    except _ArchiveUnavailable:
        raise
    except Exception as exc:  # noqa: BLE001 - prevent transport details from leaking credentials.
        raise _ArchiveUnavailable(
            f"GitHub archive download failed ({type(exc).__name__})."
        ) from None
    finally:
        close = getattr(response, "close", None)
        if callable(close):
            close()
    return bytes(archive)


def _extract_zipball(content: bytes, sandbox: RepoSandbox) -> None:
    """Safely unpack one GitHub zipball root, rejecting traversal and links."""
    sandbox.ensure_layout()
    staging = Path(tempfile.mkdtemp(prefix=".github-unpack-", dir=sandbox.root))
    extracted = staging / "source"
    extracted.mkdir()
    try:
        with zipfile.ZipFile(BytesIO(content)) as archive:
            members = archive.infolist()
            if not members or len(members) > _MAX_ARCHIVE_FILES:
                raise ValueError("GitHub archive is empty or exceeds the file-count limit.")
            if sum(item.file_size for item in members) > _MAX_UNPACKED_BYTES:
                raise ValueError("GitHub archive exceeds the uncompressed size limit.")
            wrapper: str | None = None
            total_copied = 0
            for member in members:
                raw_name = member.filename
                if "\\" in raw_name:
                    raise ValueError("GitHub archive contains an invalid path.")
                path_text = raw_name[:-1] if member.is_dir() and raw_name.endswith("/") else raw_name
                raw_parts = path_text.split("/")
                if any(part in {"", ".", ".."} for part in raw_parts):
                    raise ValueError("GitHub archive contains a zip-slip path.")
                path = PurePosixPath(raw_name)
                if path.is_absolute() or not path.parts or any(
                    part in {"", ".", ".."} for part in path.parts
                ):
                    raise ValueError("GitHub archive contains a zip-slip path.")
                if ":" in path.parts[0]:
                    raise ValueError("GitHub archive contains an absolute or drive path.")
                if wrapper is None:
                    wrapper = path.parts[0]
                if path.parts[0] != wrapper:
                    raise ValueError("GitHub archive contains multiple wrapper roots.")
                relative_parts = path.parts[1:]
                if not relative_parts:
                    continue
                relative = Path(*relative_parts)
                if is_secret_path(relative):
                    continue
                mode = member.external_attr >> 16
                if stat.S_ISLNK(mode):
                    raise ValueError("GitHub archive contains a symbolic link.")
                target = extracted.joinpath(*relative.parts)
                resolved = target.resolve()
                if not RepoSandbox._within(resolved, extracted):
                    raise ValueError("GitHub archive contains a zip-slip path.")
                if member.is_dir():
                    target.mkdir(parents=True, exist_ok=True)
                    continue
                target.parent.mkdir(parents=True, exist_ok=True)
                with archive.open(member) as source, target.open("wb") as output:
                    copied = 0
                    while chunk := source.read(1024 * 1024):
                        copied += len(chunk)
                        total_copied += len(chunk)
                        if (
                            copied > member.file_size
                            or total_copied > _MAX_UNPACKED_BYTES
                        ):
                            raise ValueError("GitHub archive member exceeded its declared size.")
                        output.write(chunk)
            if wrapper is None:
                raise ValueError("GitHub archive has no wrapper directory.")
        _replace_source(sandbox, extracted)
    except (zipfile.BadZipFile, OSError) as exc:
        raise RuntimeError(f"Could not safely extract GitHub archive ({type(exc).__name__}).") from None
    finally:
        shutil.rmtree(staging, ignore_errors=True)


def _replace_source(sandbox: RepoSandbox, replacement: Path) -> None:
    source = sandbox.source
    backup = sandbox.root / f".source-backup-{os.getpid()}-{os.urandom(4).hex()}"
    if backup.exists():
        raise FileExistsError("A previous repository replacement is still present.")
    moved_old = False
    try:
        if source.exists():
            source.replace(backup)
            moved_old = True
        replacement.replace(source)
    except OSError:
        if moved_old and backup.exists() and not source.exists():
            backup.replace(source)
        raise
    if moved_old:
        shutil.rmtree(backup)


def _run_git(sandbox: RepoSandbox, args: list[str], timeout: int = 300) -> dict[str, Any]:
    sandbox.ensure_layout()
    command = [shutil.which("git") or "git", *args]
    validate_command_not_private(command)
    validate_parameter_paths(command)
    env = sandbox.isolated_environment()
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GCM_INTERACTIVE"] = "never"
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    result = subprocess.run(
        command,
        cwd=str(sandbox.output),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        shell=False,
        check=False,
    )
    return {
        "returncode": result.returncode,
        "stdout": result.stdout[-12000:],
        "stderr": result.stderr[-12000:],
    }


def _git_ingest(
    sandbox: RepoSandbox,
    clone_url: str,
    *,
    timeout: int,
) -> dict[str, str]:
    source = sandbox.source
    expected = "/".join(
        [part for part in urlparse(clone_url).path.strip("/").split("/") if part]
    ).removesuffix(".git").casefold()
    if source.is_dir() and (source / ".git").is_dir():
        origin = _run_git(sandbox, ["-C", str(source), "remote", "get-url", "origin"])
        if origin["returncode"] != 0:
            raise RuntimeError("Could not validate existing Git checkout origin.")
        if origin["stdout"].strip().removesuffix(".git").casefold() != clone_url.removesuffix(".git").casefold():
            raise PermissionError("Existing checkout origin does not match the requested repository.")
        result = _run_git(sandbox, ["-C", str(source), "pull", "--ff-only"], timeout=timeout)
        if result["returncode"] != 0:
            raise RuntimeError("Git update failed; interactive credential prompts are disabled.")
        checkout = source
    else:
        if source.exists():
            try:
                manifest = json.loads(sandbox.manifest.read_text(encoding="utf-8"))
            except (OSError, UnicodeError, json.JSONDecodeError):
                raise FileExistsError(
                    "Repository source already exists without a trusted repo manifest."
                ) from None
            if str(manifest.get("repository", "")).casefold() != expected:
                raise PermissionError("Existing repository manifest does not match the requested repository.")
        checkout = sandbox.root / f".git-checkout-{os.getpid()}-{os.urandom(4).hex()}"
        try:
            result = _run_git(
                sandbox,
                ["clone", "--depth", "1", clone_url, str(checkout)],
                timeout=timeout,
            )
            if result["returncode"] != 0:
                raise RuntimeError("Git clone failed; interactive credential prompts are disabled.")
            _replace_source(sandbox, checkout)
        finally:
            if checkout.exists():
                shutil.rmtree(checkout, ignore_errors=True)

    branch = _run_git(sandbox, ["-C", str(source), "rev-parse", "--abbrev-ref", "HEAD"])
    commit = _run_git(sandbox, ["-C", str(source), "rev-parse", "HEAD"])
    if branch["returncode"] != 0 or commit["returncode"] != 0:
        raise RuntimeError("Could not resolve Git checkout branch and commit.")
    return {
        "branch": branch["stdout"].strip(),
        "commit_sha": commit["stdout"].strip(),
        "ingest_method": "git",
        "repository": expected,
    }


def _github_json(
    url: str,
    token: str | None,
    *,
    timeout: int = 90,
) -> dict[str, Any]:
    response = _github_response(url, token, timeout=timeout)
    try:
        payload = response.json()
    except (ValueError, AttributeError):
        raise RuntimeError("GitHub API returned invalid JSON.") from None
    finally:
        close = getattr(response, "close", None)
        if callable(close):
            close()
    if not isinstance(payload, dict):
        raise TypeError("GitHub API returned an unexpected response.")
    return payload


def _api_ingest(
    sandbox: RepoSandbox,
    owner: str,
    repo: str,
    token: str | None,
    *,
    timeout: int,
) -> dict[str, Any]:
    owner_path = quote(owner, safe="")
    repo_path = quote(repo, safe="")
    repo_url = f"{_GITHUB_API}/repos/{owner_path}/{repo_path}"
    metadata = _github_json(repo_url, token, timeout=timeout)
    branch = metadata.get("default_branch")
    if not isinstance(branch, str) or not branch:
        raise RuntimeError("GitHub API repository metadata is missing default_branch.")
    encoded_branch = quote(branch, safe="")
    commit_info = _github_json(
        f"{repo_url}/commits/{encoded_branch}",
        token,
        timeout=timeout,
    )
    commit_sha = commit_info.get("sha")
    if not isinstance(commit_sha, str) or not re.fullmatch(r"[0-9a-fA-F]{40,64}", commit_sha):
        raise RuntimeError("GitHub API returned an invalid commit SHA.")

    existing_manifest: dict[str, Any] = {}
    if sandbox.manifest.is_file():
        try:
            existing_manifest = json.loads(sandbox.manifest.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError):
            existing_manifest = {}
    known_repository_value = existing_manifest.get("repository")
    known_repository = (
        known_repository_value.casefold()
        if isinstance(known_repository_value, str)
        else ""
    )
    existing_sha = existing_manifest.get("commit_sha")
    expected_repository = f"{owner}/{repo}".casefold()
    if sandbox.source.exists() and known_repository != expected_repository:
        raise FileExistsError("Repository source exists but its manifest does not match this GitHub repository.")

    if (
        sandbox.source.is_dir()
        and known_repository == expected_repository
        and existing_manifest.get("ingest_method") == "github_api"
        and isinstance(existing_sha, str)
        and existing_sha.casefold() == commit_sha.casefold()
    ):
        return {
            "ingest_method": "github_api",
            "branch": branch,
            "commit_sha": commit_sha,
            "repository": expected_repository,
            "updated": False,
        }

    archive_url = f"{repo_url}/zipball/{encoded_branch}"
    archive = _download_archive(archive_url, token, timeout=timeout)
    _extract_zipball(archive, sandbox)
    return {
        "ingest_method": "github_api",
        "branch": branch,
        "commit_sha": commit_sha,
        "repository": expected_repository,
        "updated": True,
    }


def _write_manifest(
    sandbox: RepoSandbox,
    manifest: dict[str, Any],
    *,
    token: str | None = None,
) -> None:
    sandbox.ensure_layout()
    safe_manifest = _redact_token_data(manifest, token)
    descriptor, temporary = tempfile.mkstemp(
        prefix=".manifest-",
        suffix=".tmp",
        dir=sandbox.root,
    )
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="") as stream:
            json.dump(safe_manifest, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, sandbox.manifest)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def _tracked_files(source: Path, limit: int = 5000) -> list[Path]:
    files = []
    for current, dirs, filenames in os.walk(source, followlinks=False):
        current_path = Path(current)
        dirs[:] = [
            name for name in dirs
            if name.casefold() not in {".git", "node_modules", ".venv", "venv", "__pycache__"}
            and not (current_path / name).is_symlink()
            and not bool(getattr(current_path / name, "is_junction", lambda: False)())
            and not is_secret_path(Path(name))
        ]
        for filename in sorted(filenames):
            path = current_path / filename
            if (
                path.is_symlink()
                or bool(getattr(path, "is_junction", lambda: False)())
                or is_secret_path(path.relative_to(source))
            ):
                continue
            files.append(path)
            if len(files) >= limit:
                return files
    return files


def detect_capabilities(sandbox: RepoSandbox) -> dict[str, Any]:
    sandbox.ensure_layout()
    source = sandbox.source
    if not source.is_dir():
        raise FileNotFoundError(f"Repository source has not been installed: {source}")
    files = _tracked_files(source)
    relative_paths = {path.relative_to(source).as_posix() for path in files}
    python_project = (
        "pyproject.toml" in relative_paths
        or "requirements.txt" in relative_paths
        or any(path.endswith(".py") for path in relative_paths)
    )
    python_entrypoints: list[dict[str, str]] = []
    pyproject = source / "pyproject.toml"
    if "pyproject.toml" in relative_paths:
        try:
            config = tomllib.loads(pyproject.read_text(encoding="utf-8"))
            scripts = config.get("project", {}).get("scripts", {})
            if isinstance(scripts, dict):
                python_entrypoints.extend(
                    {"name": str(name), "target": str(target), "kind": "project_script"}
                    for name, target in scripts.items()
                    if isinstance(name, str) and isinstance(target, str)
                )
        except (OSError, UnicodeError, tomllib.TOMLDecodeError):
            pass
    for filename in _PYTHON_ENTRY_FILES:
        if filename in relative_paths:
            python_entrypoints.append({"name": filename, "target": filename, "kind": "script"})
    python_entrypoints.extend(
        {"name": relative, "target": relative, "kind": "script"}
        for relative in sorted(relative_paths)
        if relative.startswith("scripts/") and relative.endswith(".py")
    )

    package_json_path = source / "package.json"
    package_json: dict[str, Any] = {}
    if "package.json" in relative_paths:
        try:
            package_json = json.loads(package_json_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError):
            package_json = {}
    scripts = package_json.get("scripts", {})
    scripts = scripts if isinstance(scripts, dict) else {}
    node_available = bool(shutil.which("node"))
    npx_available = bool(shutil.which("npx") or shutil.which("npx.cmd"))
    node_entrypoints = []
    if isinstance(package_json.get("bin"), str):
        node_entrypoints.append({"name": package_json.get("name", "default"), "target": package_json["bin"], "kind": "bin"})
    elif isinstance(package_json.get("bin"), dict):
        node_entrypoints.extend(
            {"name": str(name), "target": str(target), "kind": "bin"}
            for name, target in package_json["bin"].items()
            if isinstance(target, str)
        )
    node_entrypoints.extend(
        {"name": str(name), "target": str(target), "kind": "npm_script"}
        for name, target in scripts.items()
        if isinstance(name, str) and isinstance(target, str)
    )
    mcp_markers = []
    for path in files:
        if path.suffix.casefold() not in {".py", ".js", ".mjs", ".cjs", ".ts"}:
            continue
        try:
            text = path.read_text(encoding="utf-8", errors="replace")[:200_000].casefold()
        except OSError:
            continue
        if any(marker in text for marker in _MCP_MARKERS):
            mcp_markers.append(path.relative_to(source).as_posix())
    mcp_markers.extend(
        f"package.json:scripts.{name}"
        for name, target in scripts.items()
        if isinstance(target, str) and "mcp" in f"{name} {target}".casefold()
    )
    specialist_records = scan_specialists(source)
    manifest = {
        "schema_version": 1,
        "repo_name": sandbox.name,
        "source": str(source),
        "python": {
            "detected": python_project,
            "environment": str(sandbox.venv) if python_project else None,
            "entrypoints": python_entrypoints,
            "requirements": [name for name in ("requirements.txt", "pyproject.toml") if name in relative_paths],
        },
        "node": {
            "detected": "package.json" in relative_paths,
            "node_available": node_available,
            "npx_available": npx_available,
            "package_name": package_json.get("name"),
            "entrypoints": node_entrypoints,
            "dependencies_detected": bool(package_json.get("dependencies") or package_json.get("devDependencies")),
        },
        "mcp": {
            "detected": bool(mcp_markers),
            "entrypoints": sorted(set(mcp_markers)),
            "configs": [
                relative for relative in relative_paths
                if Path(relative).name.casefold() in {
                    ".mcp.json", "mcp.json", "mcp_config.json", "mcpservers.json"
                }
            ],
        },
        "agent_packs": {
            "count": len(specialist_records),
            "records": [record["metadata"] for record in specialist_records],
        },
        "indexed_file_count": len(files),
    }
    return manifest


def install_and_index(
    source: str,
    *,
    project_root: str | Path,
    install_node_dependencies: bool = False,
    install_python_dependencies: bool = False,
    confirm_dependency_install: bool = False,
    method: str = "github_api",
    git_fallback: bool = True,
    timeout: int = 600,
) -> dict[str, Any]:
    if not isinstance(timeout, int) or isinstance(timeout, bool) or not 1 <= timeout <= 3600:
        raise ValueError("timeout must be an integer from 1 to 3600 seconds.")
    clone_url, name = parse_github_source(source)
    owner, repo, _ = _github_owner_repo(source)
    if method not in {"github_api", "git"}:
        raise ValueError("method must be 'github_api' or 'git'.")
    sandbox = sandbox_for(project_root, name)
    sandbox.ensure_layout()
    token = _github_token(project_root)
    if method == "git":
        source_info = _git_ingest(sandbox, clone_url, timeout=timeout)
    else:
        try:
            source_info = _api_ingest(
                sandbox,
                owner,
                repo,
                token,
                timeout=timeout,
            )
        except _ArchiveUnavailable:
            if not git_fallback:
                raise
            source_info = _git_ingest(sandbox, clone_url, timeout=timeout)

    manifest = detect_capabilities(sandbox)
    manifest.update(source_info)
    setup_results = {}
    if manifest["python"]["detected"]:
        setup_results["python_environment"] = sandbox.create_python_environment(timeout=timeout)
        if setup_results["python_environment"].get("status") != "ready":
            from repo_commander.context_store import update_context

            update_context(
                sandbox,
                manifest=manifest,
                setup_status=setup_results,
            )
            raise RuntimeError(
                "Could not provision the isolated Python environment: "
                f"{setup_results['python_environment'].get('stderr', '')}"
            )
        if install_python_dependencies:
            requirements = sandbox.resolve_source_path("requirements.txt", must_exist=False)
            pyproject = sandbox.resolve_source_path("pyproject.toml", must_exist=False)
            if not confirm_dependency_install:
                setup_results["python_dependencies"] = {
                    "status": "awaiting_confirmation",
                    "message": "Installing repository-specified Python packages requires explicit confirmation.",
                }
            elif requirements.is_file():
                install = sandbox.run(
                    [str(sandbox.python), "-m", "pip", "install", "-r", str(requirements)],
                    timeout=timeout,
                    confirmed=True,
                )
                setup_results["python_dependencies"] = install
                setup_results["python_dependencies"]["command"] = [
                    str(sandbox.python),
                    "-m",
                    "pip",
                    "install",
                    "-r",
                    str(requirements),
                ]
                if install["status"] != "completed":
                    from repo_commander.context_store import update_context

                    update_context(
                        sandbox,
                        manifest=manifest,
                        setup_status=setup_results,
                    )
                    raise RuntimeError(f"Python dependency install failed: {install['stderr']}")
            elif pyproject.is_file():
                command = [
                    str(sandbox.python),
                    "-m",
                    "pip",
                    "install",
                    str(sandbox.source),
                ]
                installed_command = command
                install = sandbox.run(command, timeout=timeout, confirmed=True)
                if install["status"] != "completed":
                    first_stderr = install.get("stderr") or "(no stderr returned)"
                    fallback_command = [
                        str(sandbox.python),
                        "-m",
                        "pip",
                        "install",
                        "--no-build-isolation",
                        str(sandbox.source),
                    ]
                    fallback = sandbox.run(
                        fallback_command,
                        timeout=timeout,
                        confirmed=True,
                    )
                    if fallback["status"] == "completed":
                        install = fallback
                        installed_command = fallback_command
                    else:
                        fallback_stderr = fallback.get("stderr") or "(no stderr returned)"
                        setup_results["python_dependencies"] = fallback
                        setup_results["python_dependencies"]["command"] = fallback_command
                        from repo_commander.context_store import update_context

                        update_context(
                            sandbox,
                            manifest=manifest,
                            setup_status=setup_results,
                        )
                        raise RuntimeError(
                            "Python project install failed with and without build "
                            "isolation. "
                            f"Build-isolated stderr: {first_stderr}\n"
                            f"No-build-isolation stderr: {fallback_stderr}"
                        )
                setup_results["python_dependencies"] = install
                setup_results["python_dependencies"]["command"] = installed_command
            else:
                setup_results["python_dependencies"] = {
                    "status": "not_installed",
                    "message": "Neither requirements.txt nor pyproject.toml was found.",
                }
    if install_node_dependencies and manifest["node"]["detected"]:
        if not confirm_dependency_install:
            setup_results["node_dependencies"] = {
                "status": "awaiting_confirmation",
                "message": "Installing repository-specified npm packages requires explicit confirmation.",
            }
        else:
            try:
                command = npm_command(
                    ["install", "--prefix", str(sandbox.source), "--ignore-scripts", "--no-audit", "--no-fund"]
                )
            except FileNotFoundError as exc:
                setup_results["node_dependencies"] = {
                    "status": "unavailable",
                    "error": str(exc),
                }
            else:
                install = sandbox.run(
                    command,
                    timeout=timeout,
                    confirmed=True,
                )
                setup_results["node_dependencies"] = install
                setup_results["node_dependencies"]["command"] = command
                if install["status"] != "completed":
                    from repo_commander.context_store import update_context

                    update_context(
                        sandbox,
                        manifest=manifest,
                        setup_status=setup_results,
                    )
                    raise RuntimeError(f"Node dependency install failed: {install['stderr']}")
    manifest["setup"] = setup_results
    manifest = _redact_token_data(manifest, token)
    _write_manifest(sandbox, manifest, token=token)
    validate_parameter_paths({"file_path": str(sandbox.manifest)})
    from repo_commander.context_store import update_context

    context_path = update_context(
        sandbox,
        manifest=manifest,
        setup_status=setup_results,
    )
    result = {
        "status": "indexed",
        "repo_name": name,
        "manifest": manifest,
        "manifest_path": str(sandbox.manifest),
        "context_path": str(context_path),
    }
    return _redact_token_data(result, token)


def list_capabilities(
    repo_name: str,
    *,
    project_root: str | Path,
    source: str | None = None,
) -> dict[str, Any]:
    if source is not None:
        return check_github_access(source, project_root=project_root)
    sandbox = sandbox_for(project_root, repo_name)
    if sandbox.manifest.is_file():
        manifest = json.loads(sandbox.manifest.read_text(encoding="utf-8"))
        token = _github_token(project_root)
        safe_manifest = _redact_token_data(manifest, token)
        if safe_manifest != manifest:
            _write_manifest(sandbox, safe_manifest, token=token)
        from repo_commander.context_store import update_context

        update_context(sandbox, manifest=safe_manifest)
        return safe_manifest
    manifest = detect_capabilities(sandbox)
    _write_manifest(sandbox, manifest)
    from repo_commander.context_store import update_context

    update_context(sandbox, manifest=manifest)
    return manifest

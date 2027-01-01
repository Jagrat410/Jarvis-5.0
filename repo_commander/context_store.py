"""Small, secret-free per-repository context stored in REPO_CONTEXT.md."""

from __future__ import annotations

import json
import os
import re
import shutil
from pathlib import Path
from typing import Any

from core.security_guard import validate_not_private
from repo_commander.sandbox import RepoSandbox

_CONTEXT_LIMIT = 32_000
_ENV_KEY_RE = re.compile(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=")


def _context_path(sandbox: RepoSandbox) -> Path:
    sandbox.ensure_layout()
    source = sandbox.source.resolve(strict=False)
    if source.is_symlink() or bool(getattr(source, "is_junction", lambda: False)()):
        raise PermissionError("Repository source cannot be a symbolic link.")
    if not RepoSandbox._within(source, sandbox.root):
        raise PermissionError("Repository source escaped its managed root.")
    directory = source / ".jarvis"
    if directory.is_symlink() or bool(getattr(directory, "is_junction", lambda: False)()):
        raise PermissionError("Repository context directory cannot be a symbolic link.")
    path = directory / "REPO_CONTEXT.md"
    if path.is_symlink():
        raise PermissionError("Repository context file cannot be a symbolic link.")
    validate_not_private(path)
    return path


def _read_manifest(sandbox: RepoSandbox, manifest: dict[str, Any] | None) -> dict[str, Any]:
    if manifest is not None:
        return manifest
    try:
        return json.loads(sandbox.manifest.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return {}


def _safe_file(sandbox: RepoSandbox, name: str) -> Path | None:
    path = sandbox.source / name
    if path.is_symlink() or bool(getattr(path, "is_junction", lambda: False)()):
        return None
    try:
        resolved = validate_not_private(path)
    except (OSError, ValueError):
        return None
    if not RepoSandbox._within(resolved, sandbox.source):
        return None
    return resolved if resolved.is_file() else None


def _required_env_keys(sandbox: RepoSandbox) -> list[str]:
    example = _safe_file(sandbox, ".env.example")
    if example is None:
        return []
    try:
        if example.stat().st_size > 64_000:
            return []
        with example.open("r", encoding="utf-8", errors="replace") as stream:
            lines = [stream.readline() for _ in range(1000)]
    except OSError:
        return []
    keys = sorted({
        match.group(1)
        for line in lines
        if (match := _ENV_KEY_RE.match(line)) is not None
    })
    return keys[:200]


def _present_env_keys(sandbox: RepoSandbox) -> set[str]:
    """Read only key names from .env; never retain or return value text."""
    env_file = _safe_file(sandbox, ".env")
    if env_file is None:
        return set()
    found = set()
    try:
        with env_file.open("r", encoding="utf-8", errors="replace") as stream:
            for _ in range(1000):
                line = stream.readline(4096)
                if not line:
                    break
                match = _ENV_KEY_RE.match(line)
                if match:
                    found.add(match.group(1))
    except OSError:
        return set()
    return found


def check_prerequisites(
    sandbox: RepoSandbox,
    manifest: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Report required environment-key presence and missing host CLIs."""
    manifest_data = _read_manifest(sandbox, manifest)
    required_keys = _required_env_keys(sandbox)
    present_keys = _present_env_keys(sandbox)
    missing_keys = [key for key in required_keys if key not in present_keys]
    required_clis = []
    python_detected = (
        isinstance(manifest_data.get("python"), dict)
        and manifest_data["python"].get("detected") is True
    ) or bool(_safe_file(sandbox, "pyproject.toml") or _safe_file(sandbox, "requirements.txt"))
    node_detected = (
        isinstance(manifest_data.get("node"), dict)
        and manifest_data["node"].get("detected") is True
    ) or bool(_safe_file(sandbox, "package.json"))
    if python_detected:
        required_clis.extend(["python"])
    if node_detected:
        required_clis.extend(["node", "npm"])
    declared_clis = manifest_data.get("external_clis", [])
    if isinstance(declared_clis, list):
        required_clis.extend(
            item for item in declared_clis
            if isinstance(item, str) and re.fullmatch(r"[A-Za-z0-9._+-]{1,80}", item)
        )
    missing_clis = [
        name for name in dict.fromkeys(required_clis) if shutil.which(name) is None
    ]
    return {
        "required_env_keys": required_keys,
        "missing_env_keys": missing_keys,
        "env_file_present": _safe_file(sandbox, ".env") is not None,
        "required_clis": list(dict.fromkeys(required_clis)),
        "missing_clis": missing_clis,
        "entrypoints": _entrypoints(manifest_data),
    }


def _entrypoints(manifest: dict[str, Any]) -> list[str]:
    entries = []
    for language in ("python", "node", "mcp"):
        for item in manifest.get(language, {}).get("entrypoints", []):
            if isinstance(item, dict):
                name = item.get("name") or item.get("target")
                if isinstance(name, str) and name:
                    entries.append(f"{language}: {name}")
            elif isinstance(item, str) and item:
                entries.append(f"{language}: {item}")
    return sorted(set(entries))[:300]


def update_context(
    sandbox: RepoSandbox,
    *,
    manifest: dict[str, Any] | None = None,
    setup_status: dict[str, Any] | None = None,
    teardown_report: str | os.PathLike[str] | None = None,
) -> Path:
    """Generate the repository's bounded, secret-free context snapshot."""
    sandbox.ensure_layout()
    manifest_data = _read_manifest(sandbox, manifest)
    required_keys = _required_env_keys(sandbox)
    existing_path = _context_path(sandbox)
    prior = ""
    if existing_path.is_file():
        try:
            prior = existing_path.read_text(encoding="utf-8")
        except (OSError, UnicodeError):
            prior = ""

    stacks = []
    if _safe_file(sandbox, "pyproject.toml") or _safe_file(sandbox, "requirements.txt"):
        stacks.append("Python")
    if _safe_file(sandbox, "package.json"):
        stacks.append("Node.js")
    persona_packs = []
    scanned_entries = 0
    for current, dirs, filenames in os.walk(sandbox.source, followlinks=False):
        current_path = Path(current)
        dirs[:] = [
            item for item in dirs
            if item.casefold() not in {".git", ".venv", "node_modules"}
            and not (current_path / item).is_symlink()
        ]
        scanned_entries += len(dirs) + len(filenames)
        if "SKILL.md" in filenames:
            persona_packs.append(str((current_path / "SKILL.md").relative_to(sandbox.source)))
        if len(persona_packs) >= 100 or scanned_entries >= 5000:
            break
    if persona_packs:
        stacks.append("Markdown persona packs")

    environment = sandbox.venv
    environment_status = "ready" if sandbox.python.is_file() else "not provisioned"
    setup = dict(manifest_data.get("setup", {}))
    if setup_status is not None:
        setup.update(setup_status)
    for key in ("python_dependencies", "node_dependencies"):
        previous = re.search(
            rf"(?m)^-\s+{key}:\s+command `([^`\r\n]*)`;\s+status `([^`\r\n]*)`$",
            prior,
        )
        current = setup.get(key)
        if (
            previous
            and previous.group(2) in {"failed", "timed_out", "spawn_failed", "unavailable"}
            and not (
                isinstance(current, dict)
                and current.get("status") == "completed"
            )
        ):
            setup[key] = {
                "command": previous.group(1).split(),
                "status": previous.group(2),
            }
    dependency_lines = [
        f"- Python environment: `{environment}` ({environment_status})",
    ]
    setup_data = setup if isinstance(setup, dict) else {}
    install_options = (
        (
            "python_dependencies",
            (
                "python -m pip install -r requirements.txt"
                if _safe_file(sandbox, "requirements.txt")
                else "python -m pip install <repository source>"
            ),
            bool(_safe_file(sandbox, "requirements.txt") or _safe_file(sandbox, "pyproject.toml")),
        ),
        ("node_dependencies", "npm install", bool(_safe_file(sandbox, "package.json"))),
    )
    for key, default_command, applicable in install_options:
        record = setup_data.get(key)
        if isinstance(record, dict):
            command = record.get("command")
            command_text = (
                " ".join(command)
                if isinstance(command, list) and all(isinstance(part, str) for part in command)
                else default_command
            )
            status = str(record.get("status", "unknown"))
            dependency_lines.append(
                f"- {key}: command `{command_text}`; status `{status}`"
            )
        elif applicable:
            dependency_lines.append(
                f"- {key}: command `{default_command}`; status `not attempted`"
            )

    required_cli = []
    if (
        isinstance(manifest_data.get("python"), dict)
        and manifest_data["python"].get("detected") is True
    ) or _safe_file(sandbox, "pyproject.toml") or _safe_file(sandbox, "requirements.txt"):
        required_cli.append("python")
    if (
        isinstance(manifest_data.get("node"), dict)
        and manifest_data["node"].get("detected") is True
    ) or _safe_file(sandbox, "package.json"):
        required_cli.extend(["node", "npm"])
    declared_clis = manifest_data.get("external_clis", [])
    if isinstance(declared_clis, list):
        required_cli.extend(
            item for item in declared_clis
            if isinstance(item, str) and re.fullmatch(r"[A-Za-z0-9._+-]{1,80}", item)
        )
    cli_presence = []
    for name in dict.fromkeys(required_cli):
        present = shutil.which(name) is not None
        cli_presence.append(f"- `{name}`: {'available' if present else 'missing on PATH'}")

    report_paths = []
    for match in re.findall(r"(?m)^\s*-\s+`?([^`\r\n]+\.md)`?\s*$", prior):
        if "work_output" in match.replace("\\", "/").casefold():
            report_paths.append(match.strip())
    if teardown_report is not None:
        report_path = str(teardown_report)
        if report_path not in report_paths:
            report_paths.append(report_path)

    lines = [
        "# Repository Context",
        "",
        f"- Repository: `{sandbox.name}`",
        f"- Source root: `{sandbox.source}`",
        f"- Detected stack: {', '.join(stacks) if stacks else 'undetected'}",
        "",
        "## Environment",
        *dependency_lines,
        "",
        "## Environment Keys",
        "- Required keys from `.env.example` (names only; values are never stored):",
    ]
    lines.extend(f"  - `{key}`" for key in required_keys)
    if not required_keys:
        lines.append("  - None detected.")
    lines.extend([
        "",
        "## CLI Availability",
        *(cli_presence or ["- No external CLI requirement detected."]),
        "",
        "## Verified Entrypoints",
        *(
            [f"- {entry}" for entry in _entrypoints(manifest_data)]
            or ["- None indexed."]
        ),
        "",
        "## Teardown Reports",
        *(
            [f"- `{path}`" for path in sorted(set(report_paths))]
            or ["- None recorded."]
        ),
        "",
        "## Prior Context Notes",
    ])
    notes_match = re.search(r"(?ms)^## Prior Context Notes\s*\n(.*)$", prior)
    lines.append(notes_match.group(1).strip() if notes_match else "No prior notes.")
    content = "\n".join(lines).strip() + "\n"
    if len(content.encode("utf-8")) > _CONTEXT_LIMIT:
        content = content.encode("utf-8")[:_CONTEXT_LIMIT].decode("utf-8", errors="ignore")
    existing_path.parent.mkdir(parents=True, exist_ok=True)
    existing_path.write_text(content, encoding="utf-8", newline="\n")
    return existing_path


def load_context(sandbox: RepoSandbox, *, max_chars: int = _CONTEXT_LIMIT) -> str:
    """Load bounded context before a repo task; missing context is generated."""
    if not isinstance(max_chars, int) or isinstance(max_chars, bool) or not 1 <= max_chars <= _CONTEXT_LIMIT:
        raise ValueError(f"max_chars must be from 1 to {_CONTEXT_LIMIT}.")
    path = _context_path(sandbox)
    if not path.is_file():
        path = update_context(sandbox)
    content = path.read_text(encoding="utf-8")
    if len(content) > max_chars:
        return content[:max_chars]
    return content


def record_setup_status(sandbox: RepoSandbox, setup_status: dict[str, Any]) -> Path:
    """Update context with the latest dependency-install result."""
    return update_context(sandbox, setup_status=setup_status)

"""Approval-gated CLI/MCP execution with output collection under work_output."""

from __future__ import annotations

import json
import re
import shlex
import shutil
from pathlib import Path, PureWindowsPath
from typing import Any

from repo_commander.ingestor import list_capabilities
from repo_commander.mcp_bridge import call_tool, list_tools
from repo_commander.sandbox import RepoSandbox, is_secret_path, sandbox_for

_PATH_KEY_MARKERS = ("path", "file", "directory", "folder", "output", "source", "config")
_SLASH_SWITCH_RE = re.compile(r"^/[A-Za-z][A-Za-z0-9_-]*$")


def _validate_cli_arguments(sandbox: RepoSandbox, args: list[str]) -> None:
    for argument in args:
        if "://" in argument:
            continue
        value = argument.partition("=")[2] if argument.startswith("--") and "=" in argument else argument
        if is_secret_path(value):
            raise PermissionError("CLI arguments cannot reference secret or environment files.")
        components = value.replace("\\", "/").split("/")
        if ".." in components:
            raise PermissionError("CLI argument path traversal is blocked.")
        if _SLASH_SWITCH_RE.fullmatch(value):
            continue
        if Path(value).is_absolute() or PureWindowsPath(value).is_absolute() or PureWindowsPath(value).drive:
            candidate = Path(value).resolve()
            if not RepoSandbox._within(candidate, sandbox.root):
                raise PermissionError("CLI arguments cannot reference paths outside this repository's quarantine.")


def _validate_tool_arguments(sandbox: RepoSandbox, values: Any, key: str = "") -> None:
    if isinstance(values, dict):
        for child_key, child_value in values.items():
            _validate_tool_arguments(sandbox, child_value, str(child_key))
    elif isinstance(values, list):
        for item in values:
            _validate_tool_arguments(sandbox, item, key)
    elif isinstance(values, str) and any(marker in key.casefold() for marker in _PATH_KEY_MARKERS):
        if is_secret_path(values):
            raise PermissionError("MCP arguments cannot reference secret or environment files.")
        if ".." in values.replace("\\", "/").split("/"):
            raise PermissionError("MCP argument path traversal is blocked.")
        if Path(values).is_absolute() or PureWindowsPath(values).is_absolute() or PureWindowsPath(values).drive:
            candidate = Path(values).resolve()
            if not RepoSandbox._within(candidate, sandbox.root):
                raise PermissionError("MCP arguments cannot reference paths outside this repository's quarantine.")


def _read_manifest(sandbox: RepoSandbox) -> dict[str, Any]:
    if not sandbox.manifest.is_file():
        raise FileNotFoundError("Repository has not been indexed; run install_and_index first.")
    return json.loads(sandbox.manifest.read_text(encoding="utf-8"))


def _python_command(sandbox: RepoSandbox, target: str) -> list[str]:
    script = sandbox.resolve_source_path(target)
    if script.suffix.casefold() != ".py":
        raise ValueError("Python entrypoint must point to a .py file.")
    if not sandbox.python.is_file():
        raise RuntimeError("The repository's isolated Python environment is not ready.")
    return [str(sandbox.python), str(script)]


def _python_project_command(sandbox: RepoSandbox, target: str) -> list[str]:
    if not sandbox.python.is_file():
        raise RuntimeError("The repository's isolated Python environment is not ready.")
    module, separator, function = target.partition(":")
    identifier = r"[A-Za-z_][A-Za-z0-9_]*"
    if (
        not separator
        or not all(re.fullmatch(identifier, part) for part in module.split("."))
        or not all(re.fullmatch(identifier, part) for part in function.split("."))
    ):
        raise ValueError(f"Invalid pyproject CLI target {target!r}; expected module:function.")
    code = (
        "import importlib,sys; "
        f"sys.path.insert(0,{str(sandbox.source)!r}); "
        f"entry=importlib.import_module({module!r})"
        + "".join(f".{part}" for part in function.split("."))
        + "; result=entry(); sys.exit(result if isinstance(result,int) else 0)"
    )
    return [str(sandbox.python), "-c", code]


def _entry(manifest: dict[str, Any], language: str, name: str) -> dict[str, str]:
    entries = manifest.get(language, {}).get("entrypoints", [])
    for item in entries:
        if item.get("name") == name:
            return item
    raise ValueError(f"Unknown {language} entrypoint {name!r}; use a listed capability.")


def _node_command(sandbox: RepoSandbox, entry: dict[str, str], args: list[str]) -> list[str]:
    if not shutil.which("node"):
        raise RuntimeError("Node.js is not available on PATH.")
    if entry["kind"] == "npm_script":
        raise ValueError(
            "npm scripts are not directly runnable because npm changes its child "
            "working directory; use an indexed Node bin entrypoint instead."
        )
    target = sandbox.resolve_source_path(entry["target"])
    return [shutil.which("node") or "node", str(target), *args]


def _npx_local_command(sandbox: RepoSandbox, entrypoint: str, args: list[str]) -> list[str]:
    node = shutil.which("node")
    if not node:
        raise RuntimeError("Node.js is not available on PATH.")
    package_name, separator, binary_name = entrypoint.partition("#")
    if not re.fullmatch(r"@?[A-Za-z0-9._-]+(?:/[A-Za-z0-9._-]+)?", package_name):
        raise ValueError("npx entrypoint must be a locally installed package name, optionally package#binary.")
    if separator and not re.fullmatch(r"[A-Za-z0-9._-]+", binary_name):
        raise ValueError("npx binary selector contains unsupported characters.")
    package_json = sandbox.resolve_source_path(
        Path("node_modules") / package_name / "package.json"
    )
    try:
        metadata = json.loads(package_json.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise FileNotFoundError(f"Local npm package is not installed: {package_name}") from exc
    bin_field = metadata.get("bin")
    if isinstance(bin_field, str):
        target = bin_field
    elif isinstance(bin_field, dict) and bin_field:
        selected = binary_name or metadata.get("name", package_name).rsplit("/", 1)[-1]
        if selected not in bin_field:
            if len(bin_field) == 1 and not separator:
                target = next(iter(bin_field.values()))
            else:
                raise ValueError(f"Package {package_name!r} does not expose binary {selected!r}.")
        else:
            target = bin_field[selected]
    else:
        raise ValueError(f"Local npm package {package_name!r} does not declare a CLI binary.")
    if not isinstance(target, str):
        raise TypeError("npm package bin target must be a string.")
    script = sandbox.resolve_source_path(Path("node_modules") / package_name / target)
    if script.suffix.casefold() not in {".js", ".mjs", ".cjs"}:
        raise ValueError("Only JavaScript npm CLI entrypoints can be run with the local npx adapter.")
    return [node, str(script), *args]


def _mcp_command(
    sandbox: RepoSandbox,
    manifest: dict[str, Any],
    entrypoint: str,
) -> list[str]:
    registered = manifest.get("mcp", {}).get("entrypoints", [])
    if entrypoint.startswith("python:"):
        target = entrypoint.split(":", 1)[1]
        if target not in registered:
            raise ValueError(f"Python MCP entrypoint {target!r} is not in the indexed manifest.")
        return _python_command(sandbox, target)
    if entrypoint.startswith("node:"):
        relative = entrypoint.split(":", 1)[1]
        if relative not in registered:
            raise ValueError(f"Node MCP entrypoint {relative!r} is not in the indexed manifest.")
        target = sandbox.resolve_source_path(relative)
        return [shutil.which("node") or "node", str(target)]
    if entrypoint.startswith("npm:"):
        name = entrypoint.split(":", 1)[1]
        if f"package.json:scripts.{name}" not in registered:
            raise ValueError(f"npm MCP entrypoint {name!r} is not in the indexed manifest.")
        package_file = sandbox.resolve_source_path("package.json")
        package = json.loads(package_file.read_text(encoding="utf-8"))
        script = package.get("scripts", {}).get(name)
        if not isinstance(script, str):
            raise ValueError(f"Indexed MCP npm script {name!r} is missing from package.json.")
        parts = shlex.split(script, posix=False)
        if len(parts) != 2 or any(token in script for token in ("&&", "||", ";", "|", ">", "<")):
            raise ValueError("Only a single 'node <file>' or 'python <file>' MCP script is supported.")
        executable = Path(parts[0].strip("\"'")).name.casefold()
        target = parts[1].strip("\"'")
        if executable in {"node", "node.exe"}:
            resolved = sandbox.resolve_source_path(target)
            return [shutil.which("node") or "node", str(resolved)]
        if executable in {"python", "python.exe", "python3"}:
            return _python_command(sandbox, target)
        raise ValueError("MCP npm script must directly launch a Node or Python file.")
    raise ValueError(
        "MCP entrypoint must use python:<script.py>, node:<script.js>, or npm:<script-name>."
    )


def _build_cli_command(
    sandbox: RepoSandbox,
    manifest: dict[str, Any],
    *,
    kind: str,
    entrypoint: str,
    args: list[str],
) -> list[str]:
    if kind == "python":
        entry = _entry(manifest, "python", entrypoint)
        if entry["kind"] == "script":
            return _python_command(sandbox, entry["target"]) + args
        if entry["kind"] == "project_script":
            return _python_project_command(sandbox, entry["target"]) + args
        raise ValueError("Unsupported indexed Python entrypoint kind.")
    if kind == "node":
        entry = _entry(manifest, "node", entrypoint)
        return _node_command(sandbox, entry, args)
    if kind == "npx":
        return _npx_local_command(sandbox, entrypoint, args)
    raise ValueError("Background jobs support indexed python, node, or npx entrypoints.")


def build_cli_command(
    repo_name: str,
    *,
    project_root: str | Path,
    kind: str,
    entrypoint: str,
    args: list[str] | None = None,
) -> tuple[RepoSandbox, list[str]]:
    """Resolve and validate an indexed CLI command without executing it."""
    sandbox = sandbox_for(project_root, repo_name)
    sandbox.ensure_layout()
    manifest = _read_manifest(sandbox)
    arguments = [] if args is None else args
    if not isinstance(arguments, list) or not all(isinstance(item, str) for item in arguments):
        raise ValueError("args must be a list of strings.")
    _validate_cli_arguments(sandbox, arguments)
    return sandbox, _build_cli_command(
        sandbox,
        manifest,
        kind=kind,
        entrypoint=entrypoint,
        args=arguments,
    )


def run_task(
    repo_name: str,
    *,
    project_root: str | Path,
    kind: str,
    entrypoint: str,
    args: list[str] | None = None,
    task: str | None = None,
    tool_name: str | None = None,
    tool_arguments: dict[str, Any] | None = None,
    confirmed: bool = False,
    timeout: int = 300,
    use_cdp: bool = False,
) -> dict[str, Any]:
    sandbox = sandbox_for(project_root, repo_name)
    sandbox.ensure_layout()
    manifest = _read_manifest(sandbox)
    from repo_commander.context_store import load_context

    context_text = load_context(sandbox)
    context_path = sandbox.source / ".jarvis" / "REPO_CONTEXT.md"
    args = args or []
    if not isinstance(args, list) or not all(isinstance(item, str) for item in args):
        raise ValueError("args must be a list of strings.")
    _validate_cli_arguments(sandbox, args)
    cdp_endpoint = None
    if use_cdp:
        from repo_commander.cdp_bridge import get_cdp_endpoint

        cdp_endpoint = get_cdp_endpoint(project_root)

    if kind in {"python", "node", "npx"}:
        command = _build_cli_command(
            sandbox,
            manifest,
            kind=kind,
            entrypoint=entrypoint,
            args=args,
        )
        result = sandbox.run(
            command,
            timeout=timeout,
            confirmed=confirmed,
            cdp_endpoint=cdp_endpoint,
        )
    elif kind in {"mcp_list", "mcp_call"}:
        if confirmed is not True:
            return {
                "status": "awaiting_confirmation",
                "confirmation_required": True,
                "message": "Starting an external MCP server requires explicit confirmation.",
                "output_directory": str(sandbox.output),
                "artifact_paths": [],
            }
        if not task:
            raise ValueError("MCP execution requires the registered entrypoint string.")
        command = _mcp_command(sandbox, manifest, task)
        if kind == "mcp_list":
            result = list_tools(
                repo_name,
                command[0],
                command[1:],
                project_root=project_root,
                confirmed=confirmed,
                cdp_endpoint=cdp_endpoint,
            )
        else:
            arguments = tool_arguments or {}
            _validate_tool_arguments(sandbox, arguments)
            result = call_tool(
                repo_name,
                command[0],
                command[1:],
                tool_name or "",
                arguments,
                project_root=project_root,
                confirmed=confirmed,
                cdp_endpoint=cdp_endpoint,
            )
    else:
        raise ValueError("kind must be python, node, mcp_list, or mcp_call.")

    result["output_directory"] = str(sandbox.output)
    result["artifact_paths"] = [
        str(sandbox.resolve_output_path(path))
        for path in result.get("created_files", [])
    ]
    result["repo_context"] = context_text
    result["context_path"] = str(context_path)
    return result


def repository_status(repo_name: str, *, project_root: str | Path) -> dict[str, Any]:
    sandbox = sandbox_for(project_root, repo_name)
    if not sandbox.root.exists():
        return {"status": "not_installed", "repo_name": repo_name}
    manifest = _read_manifest(sandbox) if sandbox.manifest.is_file() else None
    outputs = []
    if sandbox.output.is_dir():
        outputs = sorted(sandbox._output_files())[:500]
    return {
        "status": "installed" if sandbox.source.is_dir() else "incomplete",
        "repo_name": repo_name,
        "manifest": manifest,
        "output_directory": str(sandbox.output),
        "output_files": outputs,
        "python_environment_ready": sandbox.python.is_file(),
    }


def refresh_capabilities(repo_name: str, *, project_root: str | Path) -> dict[str, Any]:
    return list_capabilities(repo_name, project_root=project_root)

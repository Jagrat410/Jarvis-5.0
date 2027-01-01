"""Bounded Inspect-Act-Verify orchestration for managed repositories."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from core.security_guard import validate_parameter_paths
from repo_commander.context_store import check_prerequisites as _check_prerequisites
from repo_commander.context_store import (
    load_context,
    record_setup_status,
    update_context,
)
from repo_commander.primitives import (
    read_repo_file,
    run_repo_shell,
    search_repo,
    write_repo_file,
)
from repo_commander.sandbox import RepoSandbox, sandbox_for

_MAX_STEPS = 16


def _default_steps(goal: str) -> list[dict[str, Any]]:
    lowered = goal.casefold()
    steps: list[dict[str, Any]] = [
        {"action": "inspect"},
        {"action": "check_prerequisites"},
    ]
    if any(word in lowered for word in ("install", "setup", "dependencies", "dependency")):
        steps.append({"action": "setup"})
    if any(word in lowered for word in ("test", "verify", "check")):
        steps.append({"action": "verify"})
    if len(steps) == 2:
        steps.append({"action": "report_plan"})
    return steps


def _inspect(sandbox: RepoSandbox, context: str) -> dict[str, Any]:
    files = []
    for current, dirs, filenames in os.walk(sandbox.source, followlinks=False):
        current_path = Path(current)
        dirs[:] = [
            name for name in dirs
            if name.casefold() not in {".git", ".venv", "node_modules"}
            and not (current_path / name).is_symlink()
        ]
        for name in filenames:
            path = current_path / name
            if path.is_symlink():
                continue
            files.append(path.relative_to(sandbox.source).as_posix())
            if len(files) >= 300:
                break
        if len(files) >= 300:
            break
    readme = None
    readme_path = sandbox.source / "README.md"
    if readme_path.is_file() and not readme_path.is_symlink():
        try:
            readme = read_repo_file(sandbox.source, "README.md", max_bytes=8000)
        except (OSError, UnicodeError, ValueError, PermissionError):
            readme = None
    return {
        "context": context,
        "files": sorted(files),
        "readme_excerpt": readme,
    }


def _setup_command(sandbox: RepoSandbox) -> list[str] | None:
    if sandbox.resolve_source_path("requirements.txt", must_exist=False).is_file():
        return ["python", "-m", "pip", "install", "-r", "requirements.txt"]
    if sandbox.resolve_source_path("pyproject.toml", must_exist=False).is_file():
        return ["python", "-m", "pip", "install", "-e", "."]
    if sandbox.resolve_source_path("package.json", must_exist=False).is_file():
        return ["npm", "install"]
    return None


def _verify_command(sandbox: RepoSandbox) -> list[str] | None:
    pyproject = sandbox.resolve_source_path("pyproject.toml", must_exist=False).is_file()
    test_dirs = [
        sandbox.resolve_source_path(folder, must_exist=False)
        for folder in ("tests", "test")
    ]
    if pyproject or any(path.is_dir() for path in test_dirs):
        if any(path.is_dir() for path in test_dirs):
            return ["python", "-m", "pytest"]
        return None
    if sandbox.resolve_source_path("package.json", must_exist=False).is_file():
        return ["npm", "test"]
    return None


def _run_step(
    sandbox: RepoSandbox,
    step: dict[str, Any],
    *,
    confirmed: bool,
    timeout: int,
    context: str,
) -> dict[str, Any]:
    action = step.get("action")
    if action == "inspect":
        return {"action": action, "status": "completed", **_inspect(sandbox, context)}
    if action == "check_prerequisites":
        return {
            "action": action,
            "status": "completed",
            **_check_prerequisites(sandbox),
        }
    if action == "read":
        path = step.get("path")
        if not isinstance(path, str):
            raise ValueError("read steps require a relative path.")
        return {"action": action, "status": "completed", "path": path,
                "content": read_repo_file(sandbox.source, path)}
    if action == "search":
        pattern = step.get("pattern")
        if not isinstance(pattern, str):
            raise ValueError("search steps require a pattern.")
        return {
            "action": action,
            "status": "completed",
            "matches": search_repo(
                sandbox.source,
                pattern,
                step.get("glob_pattern", "*"),
            ),
        }
    if action == "write":
        if confirmed is not True:
            return {
                "action": action,
                "status": "awaiting_confirmation",
                "message": "Writing repository files requires confirmed=True.",
            }
        path, content = step.get("path"), step.get("content")
        if not isinstance(path, str) or not isinstance(content, str):
            raise ValueError("write steps require string path and content.")
        return {
            "action": action,
            "status": "completed",
            "path": write_repo_file(sandbox.source, path, content),
        }
    if action == "setup":
        command = _setup_command(sandbox)
        if command is None:
            return {"action": action, "status": "not_applicable",
                    "message": "No supported Python or Node dependency manifest was found."}
        dependency_name = "node_dependencies" if command[0] == "npm" else "python_dependencies"
        failure_statuses = (
            "status `failed`",
            "status `timed_out`",
            "status `spawn_failed`",
            "status `unavailable`",
        )
        prior_failure = any(
            line.startswith(f"- {dependency_name}:")
            and any(status in line for status in failure_statuses)
            for line in context.splitlines()
        )
        if prior_failure and step.get("retry") is not True:
            return {
                "action": action,
                "status": "previous_failure",
                "message": (
                    "A dependency setup attempt previously failed. Review the stored "
                    "REPO_CONTEXT.md diagnostic and set retry=true only after choosing "
                    "to retry explicitly."
                ),
            }
        prerequisites = _check_prerequisites(sandbox)
        missing = []
        if command[0] == "npm":
            missing = [
                item for item in prerequisites["missing_clis"]
                if item in {"node", "npm"}
            ]
        if missing:
            return {
                "action": action,
                "status": "missing_prerequisites",
                "missing_clis": missing,
                "message": "Required external CLI tools are not available on PATH.",
            }
        if not confirmed:
            return {
                "action": action,
                "status": "awaiting_confirmation",
                "command": command,
                "message": "Dependency installation is outbound and requires confirmed=True.",
            }
        result = run_repo_shell(sandbox.source, command, timeout, confirmed=True)
        status = "completed" if result["exit_code"] == 0 else (
            "timed_out" if result["timed_out"] else "failed"
        )
        setup_key = "node_dependencies" if command[0] == "npm" else "python_dependencies"
        record_setup_status(sandbox, {setup_key: {"status": status, "command": command}})
        return {"action": action, "status": status, "command": command, **result}
    if action in {"run", "verify"}:
        command = step.get("command") if action == "run" else _verify_command(sandbox)
        if command is None:
            return {
                "action": action,
                "status": "not_applicable",
                "message": "No test directory or supported verification command was found.",
            }
        if isinstance(command, str):
            command = [command]
        if not isinstance(command, list) or not all(isinstance(item, str) for item in command):
            raise ValueError(f"{action} steps require a command string or string list.")
        if not confirmed:
            return {
                "action": action,
                "status": "awaiting_confirmation",
                "command": command,
                "message": "Repository command execution requires confirmed=True.",
            }
        result = run_repo_shell(sandbox.source, command, timeout, confirmed=True)
        status = "completed" if result["exit_code"] == 0 else (
            "timed_out" if result["timed_out"] else "failed"
        )
        return {"action": action, "status": status, "command": command, **result}
    if action == "report_plan":
        return {
            "action": action,
            "status": "needs_plan",
            "message": (
                "Inspection is complete. Provide explicit read/search/write/run steps "
                "for the requested change; this deterministic orchestrator does not "
                "guess repository-specific CLI flags or modify files from a free-form goal."
            ),
        }
    raise ValueError(f"Unsupported repository task action: {action!r}")


def execute_repo_task(
    repo_name: str,
    goal: str,
    max_steps: int = 8,
    *,
    project_root: str | os.PathLike[str] | None = None,
    steps: list[dict[str, Any]] | None = None,
    confirmed: bool = False,
    timeout: int = 60,
) -> dict[str, Any]:
    """Execute a bounded repository plan using inspect, action, and verification steps."""
    if not isinstance(goal, str) or not goal.strip():
        raise ValueError("goal must be a non-empty string.")
    if not isinstance(max_steps, int) or isinstance(max_steps, bool) or not 1 <= max_steps <= _MAX_STEPS:
        raise ValueError(f"max_steps must be from 1 to {_MAX_STEPS}.")
    if not isinstance(timeout, int) or isinstance(timeout, bool) or not 1 <= timeout <= 600:
        raise ValueError("timeout must be from 1 to 600 seconds.")
    if steps is not None and (
        not isinstance(steps, list) or not all(isinstance(item, dict) for item in steps)
    ):
        raise ValueError("steps must be a list of action objects.")
    validate_parameter_paths(goal)
    if steps is not None:
        validate_parameter_paths(steps)

    root = Path(project_root) if project_root is not None else Path(__file__).resolve().parents[1]
    sandbox = sandbox_for(root, repo_name)
    sandbox.ensure_layout()
    context_path = update_context(sandbox)
    context = load_context(sandbox)
    planned_steps = [{"action": "inspect"}]
    if steps is None:
        planned_steps = _default_steps(goal)
    else:
        planned_steps.extend(steps)
    selected = planned_steps[:max_steps]

    results = []
    status = "completed"
    for step in selected:
        result = _run_step(
            sandbox,
            step,
            confirmed=confirmed,
            timeout=timeout,
            context=context,
        )
        results.append(result)
        if result["status"] in {
            "awaiting_confirmation",
            "failed",
            "timed_out",
            "needs_plan",
            "missing_prerequisites",
            "previous_failure",
        }:
            status = result["status"]
            break
    return {
        "status": status,
        "repo_name": sandbox.name,
        "goal": goal.strip(),
        "steps_completed": len(results),
        "max_steps": max_steps,
        "truncated_plan": len(planned_steps) > len(selected),
        "context_path": str(context_path),
        "results": results,
    }

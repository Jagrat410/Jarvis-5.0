from __future__ import annotations

import sys
from pathlib import Path

import pytest

from repo_commander.agent_loop import execute_repo_task
from repo_commander.context_store import (
    check_prerequisites,
    load_context,
    update_context,
)
from repo_commander.primitives import (
    read_repo_file,
    run_repo_shell,
    search_repo,
    write_repo_file,
)
from repo_commander.sandbox import sandbox_for
from repo_commander.teardown_pipeline import (
    build_from_teardown,
    create_teardown_report,
)


def _sandbox(tmp_path: Path, name: str = "orchestrator-test"):
    sandbox = sandbox_for(tmp_path, name)
    sandbox.ensure_layout()
    sandbox.source.mkdir(parents=True, exist_ok=True)
    return sandbox


def test_repo_primitives_block_traversal_and_keep_writes_inside_source(tmp_path):
    sandbox = _sandbox(tmp_path)
    (sandbox.source / "README.md").write_text("safe content", encoding="utf-8")

    assert read_repo_file(sandbox.source, "README.md") == "safe content"
    with pytest.raises(ValueError, match="relative|traversal"):
        read_repo_file(sandbox.source, "../outside.txt")
    with pytest.raises(ValueError, match="traversal"):
        write_repo_file(sandbox.source, r"..\outside.txt", "nope")

    created = Path(write_repo_file(sandbox.source, "config/helper.txt", "inside"))
    assert created.read_text(encoding="utf-8") == "inside"
    assert not (sandbox.root / "outside.txt").exists()


def test_repo_search_skips_dependency_and_git_directories(tmp_path):
    sandbox = _sandbox(tmp_path)
    (sandbox.source / "app.py").write_text("needle in source\n", encoding="utf-8")
    for folder in (".git", ".venv", "node_modules"):
        ignored = sandbox.source / folder
        ignored.mkdir()
        (ignored / "vendor.txt").write_text("needle ignored\n", encoding="utf-8")

    matches = search_repo(sandbox.source, "needle")
    assert [match["path"] for match in matches] == ["app.py"]


def test_repo_shell_returns_bounded_result_and_gates_outbound_commands(tmp_path):
    sandbox = _sandbox(tmp_path)

    result = run_repo_shell(
        sandbox.source,
        [sys.executable, "-c", "print('ok')"],
        timeout=5,
        confirmed=True,
    )

    assert result == {
        "exit_code": 0,
        "stdout": "ok\n",
        "stderr": "",
        "timed_out": False,
    }
    with pytest.raises(PermissionError, match="confirmed=True"):
        run_repo_shell(sandbox.source, ["git", "push"])


def test_context_is_generated_loaded_and_stores_only_environment_key_names(tmp_path):
    sandbox = _sandbox(tmp_path)
    (sandbox.source / "pyproject.toml").write_text("[project]\nname='sample'\n", encoding="utf-8")
    (sandbox.source / ".env.example").write_text(
        "API_KEY=replace-me\nSERVICE_URL=https://example.invalid\n", encoding="utf-8"
    )
    (sandbox.source / ".env").write_text(
        "API_KEY=never-store-this-secret\nSERVICE_URL=https://private.invalid\n",
        encoding="utf-8",
    )
    manifest = {
        "python": {
            "detected": True,
            "entrypoints": [{"name": "cli", "target": "cli.py"}],
        },
        "mcp": {"entrypoints": ["python:server.py"]},
    }

    path = update_context(
        sandbox,
        manifest=manifest,
        setup_status={"python_dependencies": {"status": "completed"}},
    )
    context = load_context(sandbox)
    prerequisites = check_prerequisites(sandbox, manifest)

    assert path == sandbox.source / ".jarvis" / "REPO_CONTEXT.md"
    assert "Detected stack: Python" in context
    assert str(sandbox.venv) in context
    assert "python: cli" in context
    assert "mcp: python:server.py" in context
    assert "python_dependencies:" in context
    assert "status `completed`" in context
    assert "API_KEY" in context and "SERVICE_URL" in context
    assert "never-store-this-secret" not in context
    assert "https://private.invalid" not in context
    assert prerequisites["required_env_keys"] == ["API_KEY", "SERVICE_URL"]
    assert prerequisites["missing_env_keys"] == []
    (sandbox.source / ".env").unlink()
    missing = check_prerequisites(sandbox, manifest)
    assert missing["missing_env_keys"] == ["API_KEY", "SERVICE_URL"]


def test_repo_task_loop_stops_at_max_steps_without_running_unplanned_actions(tmp_path):
    sandbox = _sandbox(tmp_path)
    steps = [{"action": "check_prerequisites"} for _ in range(10)]

    result = execute_repo_task(
        sandbox.name,
        "inspect this repository",
        max_steps=3,
        project_root=tmp_path,
        steps=steps,
    )

    assert result["steps_completed"] == 3
    assert result["max_steps"] == 3
    assert result["truncated_plan"] is True
    assert [step["action"] for step in result["results"]] == [
        "inspect",
        "check_prerequisites",
        "check_prerequisites",
    ]


def test_agent_loop_requires_confirmation_before_repository_writes(tmp_path):
    sandbox = _sandbox(tmp_path)

    result = execute_repo_task(
        sandbox.name,
        "write a config file",
        project_root=tmp_path,
        steps=[{"action": "write", "path": "config.py", "content": "ready = True\n"}],
    )

    assert result["status"] == "awaiting_confirmation"
    assert not (sandbox.source / "config.py").exists()


def test_agent_loop_remembers_failed_setup_until_explicit_retry(tmp_path):
    sandbox = _sandbox(tmp_path)
    (sandbox.source / "pyproject.toml").write_text("[project]\nname='sample'\n", encoding="utf-8")
    update_context(
        sandbox,
        setup_status={
            "python_dependencies": {
                "status": "failed",
                "command": ["python", "-m", "pip", "install", "-e", "."],
            },
        },
    )

    skipped = execute_repo_task(
        sandbox.name,
        "set up dependencies",
        project_root=tmp_path,
        steps=[{"action": "setup"}],
        confirmed=True,
    )
    retry = execute_repo_task(
        sandbox.name,
        "retry dependency setup",
        project_root=tmp_path,
        steps=[{"action": "setup", "retry": True}],
        confirmed=False,
    )

    assert skipped["status"] == "previous_failure"
    assert retry["status"] == "awaiting_confirmation"


def test_teardown_report_and_original_build_are_created_and_verified(tmp_path):
    sandbox = _sandbox(tmp_path)
    memory_calls = []

    class Memory:
        def record_resolved_path(self, path, kind, label=None):
            memory_calls.append(("path", str(path), kind, label))

        def record_action(self, action, summary):
            memory_calls.append(("action", action, summary))

    report = create_teardown_report(
        sandbox.name,
        "sample-target",
        {
            "Architecture": "A small modular service.",
            "Stack": ["Python", "HTTP"],
            "Evidence": ["README describes a service boundary."],
            "Rebuild Blueprint": "Create a small independent service module.",
        },
        project_root=tmp_path,
        working_memory=Memory(),
    )
    report_path = Path(report["report_path"])

    assert report["status"] == "completed"
    assert all(
        f"## {heading}" in report_path.read_text(encoding="utf-8")
        for heading in ("Architecture", "Stack", "Evidence", "Rebuild Blueprint")
    )
    assert str(report_path) in load_context(sandbox)

    build = build_from_teardown(
        sandbox.name,
        "sample-target",
        project_root=tmp_path,
        confirmed=True,
        working_memory=Memory(),
    )

    assert build["status"] == "completed"
    assert build["output_path"] == str(sandbox.output / "builds" / "sample-target")
    assert {check["name"]: check["status"] for check in build["checks"]} == {
        "syntax": "passed",
        "smoke": "passed",
    }
    assert (Path(build["output_path"]) / "src" / "sample_target" / "app.py").is_file()
    assert any(call[0] == "action" for call in memory_calls)


def test_teardown_can_run_a_confirmed_indexed_inspector(monkeypatch, tmp_path):
    sandbox = _sandbox(tmp_path, "inspection-tool")
    (sandbox.source / "README.md").write_text("inspector repo", encoding="utf-8")
    calls = []

    def fake_run_task(repo_name, **kwargs):
        calls.append((repo_name, kwargs))
        return {
            "status": "completed",
            "stdout": "Observed a modular Python application.",
            "artifact_paths": [],
        }

    monkeypatch.setattr("repo_commander.runner.run_task", fake_run_task)
    result = create_teardown_report(
        sandbox.name,
        "inspected-app",
        {"Architecture": "Evidence-backed summary."},
        project_root=tmp_path,
        inspector={
            "repo_name": sandbox.name,
            "kind": "python",
            "entrypoint": "inspect.py",
            "args": [],
        },
        confirmed=True,
    )

    assert result["status"] == "completed"
    assert calls[0][1]["confirmed"] is True
    assert "Observed a modular Python application." in Path(
        result["report_path"]
    ).read_text(encoding="utf-8")

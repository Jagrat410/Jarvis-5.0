import ast
import json
from pathlib import Path

import pytest

from actions import build_fullstack_app as build_action
from core import output_paths, terminal_executor, workspace_manager
from core.action_loader import discover_actions
from core.stack_architect import build_project_manifest, supported_stacks
from core.terminal_executor import TerminalExecutionError
from core.workspace_manager import WorkspaceManager


@pytest.fixture(autouse=True)
def isolate_test_workspace(monkeypatch, tmp_path):
    source_root = tmp_path / "JARVIS 5.0"
    source_root.mkdir()
    monkeypatch.setattr(output_paths, "EXTERNAL_WORKSPACE_ROOT", tmp_path)
    monkeypatch.setattr(output_paths, "JARVIS_SOURCE_ROOT", source_root)


@pytest.mark.parametrize("stack", supported_stacks())
def test_scaffold_matches_manifest_and_python_sources_parse(stack, tmp_path):
    manifest = build_project_manifest(
        "A small project for tracking team tasks",
        project_name="Team Tasks",
        preferred_stack=stack,
    )

    project_dir = WorkspaceManager(tmp_path).scaffold(manifest)

    assert project_dir.parent == tmp_path.resolve()
    assert set(manifest["directory_structure"]) == {
        path.relative_to(project_dir).as_posix()
        for path in project_dir.rglob("*")
        if path.is_file()
    }
    assert json.loads(
        (project_dir / ".jarvis-project.json").read_text(encoding="utf-8")
    ) == manifest
    for path in project_dir.rglob("*.py"):
        ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    assert "127.0.0.1" in (project_dir / "README.md").read_text(encoding="utf-8")


def test_architect_selects_stack_and_sanitizes_project_name():
    manifest = build_project_manifest(
        "A lightweight React dashboard backed by an API",
        project_name="Café Tasks!",
    )

    assert manifest["project_name"] == "cafe-tasks"
    assert manifest["stack_type"] == "fastapi_react"
    assert manifest["dependencies"]["npm"]["dependencies"]["react"]
    assert "backend/main.py" in manifest["directory_structure"]
    assert "frontend/src/App.jsx" in manifest["directory_structure"]


def test_architect_and_scaffolder_preserve_about_page_and_explicit_style(tmp_path):
    manifest = build_project_manifest(
        "Create an about page for our futuristic technology company with a dark neon aesthetic.",
        project_name="Orbit Labs",
        preferred_stack="fastapi_react",
    )

    project_dir = WorkspaceManager(tmp_path).scaffold(manifest)
    app_module = (project_dir / "frontend" / "src" / "App.jsx").read_text(
        encoding="utf-8",
    )
    index = (project_dir / "frontend" / "index.html").read_text(encoding="utf-8")

    assert manifest["page_type"] == "about"
    assert manifest["style"] == "neon"
    assert "Our mission" in app_module
    assert "The values we work by" in app_module
    assert "Meet the people" in app_module
    assert "Milestones along the way" in app_module
    assert 'bg-zinc-950 text-white' in app_module
    assert 'class="min-h-screen bg-zinc-950 text-white"' in index
    assert "images.unsplash.com" in app_module


def test_architect_rejects_unsupported_stack():
    with pytest.raises(ValueError, match="Unsupported stack_type"):
        build_project_manifest("A project", preferred_stack="arbitrary")


def test_scaffolder_rejects_tampered_manifest_and_does_not_overwrite(tmp_path):
    manager = WorkspaceManager(tmp_path)
    manifest = build_project_manifest("A notes database", project_name="notes")
    tampered = {**manifest, "dependencies": {"pip": ["malicious"], "npm": {}}}

    with pytest.raises(ValueError, match="approved project template"):
        manager.scaffold(tampered)

    project_dir = manager.scaffold(manifest)
    with pytest.raises(FileExistsError):
        manager.scaffold(manifest)
    assert (project_dir / ".jarvis-project.json").is_file()


def test_workspace_manager_rejects_source_tree_as_output(tmp_path):
    with pytest.raises(ValueError, match="cannot be inside the JARVIS source tree"):
        WorkspaceManager(tmp_path / "JARVIS 5.0" / "generated_projects")


def test_workspace_manager_rejects_external_path_escape(tmp_path):
    with pytest.raises(ValueError, match="must be inside the external workspace"):
        WorkspaceManager(tmp_path.parent / "outside")


def test_workspace_manager_default_uses_external_generated_projects(
    monkeypatch, tmp_path,
):
    monkeypatch.setattr(workspace_manager, "EXTERNAL_WORKSPACE_ROOT", tmp_path)
    manifest = build_project_manifest("A starter app", project_name="default-root")

    project_dir = WorkspaceManager().scaffold(manifest)

    assert project_dir == (tmp_path / "generated_projects" / "default-root").resolve()


def test_workspace_manager_rejects_symlink_redirect_into_source_tree(tmp_path):
    redirected_path = tmp_path / "redirected"
    try:
        redirected_path.symlink_to(tmp_path / "JARVIS 5.0", target_is_directory=True)
    except OSError as exc:
        pytest.skip(f"Directory symlinks are unavailable: {exc}")

    with pytest.raises(ValueError, match="cannot be inside the JARVIS source tree"):
        WorkspaceManager(redirected_path / "generated_projects")


def test_dependency_setup_uses_only_validated_template_files(monkeypatch, tmp_path):
    manifest = build_project_manifest(
        "A FastAPI app", project_name="safe-app", preferred_stack="fastapi_vanilla",
    )
    project_dir = WorkspaceManager(tmp_path).scaffold(manifest)
    python_bin = project_dir / ".venv" / "Scripts" / "python.exe"
    python_bin.parent.mkdir(parents=True)
    python_bin.write_text("", encoding="utf-8")
    commands = []
    monkeypatch.setattr(
        terminal_executor,
        "_run_checked",
        lambda command, cwd, timeout: commands.append((command, cwd, timeout)),
    )

    installed = terminal_executor.install_dependencies(project_dir)

    assert installed == {"pip": "installed"}
    assert len(commands) == 1
    assert commands[0][0][1:5] == [
        "-m", "pip", "install", "--disable-pip-version-check",
    ]
    assert commands[0][0][-2:] == ["-r", str(project_dir / "requirements.txt")]
    assert commands[0][0][commands[0][0].index("--cache-dir") + 1] == str(
        project_dir / ".pip-cache"
    )
    assert commands[0][1] == project_dir


def test_npm_install_uses_project_local_cache(monkeypatch, tmp_path):
    manifest = build_project_manifest(
        "React app", project_name="local-cache", preferred_stack="fastapi_react",
    )
    project_dir = WorkspaceManager(tmp_path).scaffold(manifest)
    commands = []
    monkeypatch.setattr(
        terminal_executor, "_run_checked",
        lambda command, cwd, timeout: commands.append((command, cwd, timeout)),
    )
    monkeypatch.setattr(
        terminal_executor, "_npm_command", lambda args: ["npm", *args],
    )

    installed = terminal_executor.install_dependencies(project_dir)

    assert installed == {"pip": "installed", "npm": "installed"}
    npm_command, npm_cwd, _timeout = commands[-1]
    assert npm_cwd == project_dir / "frontend"
    assert npm_command[npm_command.index("--cache") + 1] == str(
        project_dir / "frontend" / ".npm-cache"
    )
    assert npm_command[npm_command.index("--logs-dir") + 1] == str(
        project_dir / "frontend" / ".npm-cache" / "_logs"
    )
    assert "--ignore-scripts" in npm_command


def test_dependency_setup_rejects_modified_npm_manifest_before_running_commands(
    monkeypatch, tmp_path,
):
    manifest = build_project_manifest(
        "React app", project_name="safe-app", preferred_stack="fastapi_react",
    )
    project_dir = WorkspaceManager(tmp_path).scaffold(manifest)
    package_path = project_dir / "frontend" / "package.json"
    package = json.loads(package_path.read_text(encoding="utf-8"))
    package["scripts"]["dev"] = "node arbitrary.js"
    package_path.write_text(json.dumps(package), encoding="utf-8")
    monkeypatch.setattr(
        terminal_executor,
        "_run_checked",
        lambda *args, **kwargs: pytest.fail("modified manifest must not run"),
    )

    with pytest.raises(TerminalExecutionError, match="differs from its approved template"):
        terminal_executor.install_dependencies(project_dir)


def test_dependency_setup_rejects_non_object_project_marker(tmp_path):
    project_dir = tmp_path / "not-a-project"
    project_dir.mkdir()
    (project_dir / ".jarvis-project.json").write_text("[]", encoding="utf-8")

    with pytest.raises(TerminalExecutionError, match="must be a JSON object"):
        terminal_executor.install_dependencies(project_dir)


def test_dependency_setup_rejects_npm_directory_symlink_into_source_tree(tmp_path):
    manifest = build_project_manifest(
        "React app", project_name="linked-npm", preferred_stack="fastapi_react",
    )
    project_dir = WorkspaceManager(tmp_path).scaffold(manifest)
    node_modules = project_dir / "frontend" / "node_modules"
    try:
        node_modules.symlink_to(tmp_path / "JARVIS 5.0", target_is_directory=True)
    except OSError as exc:
        pytest.skip(f"Directory symlinks are unavailable: {exc}")

    with pytest.raises(ValueError, match="cannot be inside the JARVIS source tree"):
        terminal_executor.install_dependencies(project_dir)


class _FakeProcess:
    def __init__(self, pid):
        self.pid = pid
        self.returncode = None

    def poll(self):
        return self.returncode

    def terminate(self):
        self.returncode = 0

    def wait(self, timeout=None):
        return self.returncode

    def kill(self):
        self.returncode = -9


def test_react_preview_starts_loopback_servers_and_stops_them(
    monkeypatch, tmp_path,
):
    manifest = build_project_manifest(
        "React app", project_name="preview-app", preferred_stack="fastapi_react",
    )
    project_dir = WorkspaceManager(tmp_path).scaffold(manifest)
    processes = []
    commands = []
    ports = iter([5011, 5012])

    def spawn(command, *, cwd, env):
        commands.append((command, cwd, env))
        process = _FakeProcess(len(processes) + 1)
        processes.append(process)
        return process

    monkeypatch.setattr(terminal_executor, "_free_port", lambda: next(ports))
    monkeypatch.setattr(terminal_executor, "_spawn", spawn)
    monkeypatch.setattr(terminal_executor, "_wait_ready", lambda *_args: None)
    monkeypatch.setattr(terminal_executor, "_npm_command", lambda args: ["npm", *args])

    result = terminal_executor.start_preview(project_dir, open_browser=False)

    assert result["preview_url"] == "http://127.0.0.1:5012"
    assert result["servers"][0]["url"] == "http://127.0.0.1:5011"
    assert commands[0][0][commands[0][0].index("--host") + 1] == "127.0.0.1"
    assert commands[1][0][-5:] == [
        "--host", "127.0.0.1", "--port", "5012", "--strictPort",
    ]
    assert commands[1][2]["JARVIS_BACKEND_PORT"] == "5011"
    assert commands[1][2]["npm_config_cache"] == str(
        project_dir / "frontend" / ".npm-cache"
    )
    assert terminal_executor.stop_preview(project_dir)
    assert [process.returncode for process in processes] == [0, 0]


def test_preview_failure_terminates_already_started_server(monkeypatch, tmp_path):
    manifest = build_project_manifest(
        "React app", project_name="failed-preview", preferred_stack="fastapi_react",
    )
    project_dir = WorkspaceManager(tmp_path).scaffold(manifest)
    processes = []

    def spawn(_command, *, cwd, env):
        process = _FakeProcess(len(processes) + 1)
        processes.append(process)
        return process

    def wait_ready(process, _url):
        if process.pid == 2:
            raise TerminalExecutionError("frontend did not become ready")

    monkeypatch.setattr(terminal_executor, "_free_port", iter([5021, 5022]).__next__)
    monkeypatch.setattr(terminal_executor, "_spawn", spawn)
    monkeypatch.setattr(terminal_executor, "_wait_ready", wait_ready)
    monkeypatch.setattr(terminal_executor, "_npm_command", lambda args: ["npm", *args])

    with pytest.raises(TerminalExecutionError, match="frontend did not become ready"):
        terminal_executor.start_preview(project_dir, open_browser=False)

    assert [process.returncode for process in processes] == [0, 0]


def test_build_action_scaffolds_installs_and_reports_verified_preview(
    monkeypatch, tmp_path,
):
    monkeypatch.setattr(build_action, "_PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(
        build_action, "install_dependencies", lambda _path: {"pip": "installed"},
    )
    monkeypatch.setattr(
        build_action,
        "start_preview",
        lambda path: {
            "preview_url": "http://127.0.0.1:5030",
            "servers": [{"name": "web", "port": 5030}],
            "project_dir": str(path),
        },
    )

    result = build_action.build_fullstack_app({
        "app_description": "A task board with a SQLite database",
        "project_name": "Task Board",
    })

    assert result.startswith("status=done action=build_fullstack_app")
    assert "stack=flask_sqlite" in result
    assert "preview_url=http://127.0.0.1:5030" in result
    assert "ports=5030" in result
    assert (tmp_path / "task-board" / "backend" / "main.py").is_file()


def test_build_action_returns_failure_when_install_fails(monkeypatch, tmp_path):
    monkeypatch.setattr(build_action, "_PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(
        build_action,
        "install_dependencies",
        lambda _path: (_ for _ in ()).throw(TerminalExecutionError("npm missing")),
    )

    result = build_action.build_fullstack_app({
        "app_description": "A React application",
        "project_name": "Missing npm",
    })

    assert result.startswith("status=failed action=build_fullstack_app")
    assert "npm missing" in result
    assert "status=done" not in result


def test_build_fullstack_action_is_discovered():
    actions_dir = Path(__file__).resolve().parents[1] / "actions"

    registry = discover_actions(actions_dir, logger=lambda _message: None)

    assert registry.has("build_fullstack_app")

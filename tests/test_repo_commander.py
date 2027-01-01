from __future__ import annotations

import io
import json
import urllib.request
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from repo_commander.ingestor import (
    _extract_zipball,
    _run_git,
    check_github_access,
    detect_capabilities,
    install_and_index,
    list_capabilities,
    parse_github_source,
)
from repo_commander.job_manager import job_status, list_jobs, start_job, stop_job
from repo_commander.runner import run_task
from repo_commander.sandbox import RepoSandbox, sandbox_for
from repo_commander.skill_translator import load_specialists, select_specialists


def _write_skill(path: Path, name: str, description: str, body: str = "## Instructions\nDo the work.\n"):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        f"---\nname: {name}\ndescription: {description}\ncompatibility: Python\n"
        f"allowed-tools: [read, run]\n---\n\n{body}",
        encoding="utf-8",
    )


def test_sandbox_layout_and_outputs_stay_inside_external_repo(tmp_path, monkeypatch):
    sandbox = sandbox_for(tmp_path, "sample-repo")
    sandbox.ensure_layout()
    (sandbox.source / "cli.py").parent.mkdir(parents=True, exist_ok=True)
    (sandbox.source / "cli.py").write_text("print('ok')\n", encoding="utf-8")
    sandbox.manifest.write_text(
        json.dumps({
            "python": {
                "entrypoints": [
                    {"name": "cli.py", "target": "cli.py", "kind": "script"},
                ],
            },
        }),
        encoding="utf-8",
    )
    sandbox.venv.mkdir(parents=True, exist_ok=True)
    sandbox.python.parent.mkdir(parents=True, exist_ok=True)
    sandbox.python.write_text("", encoding="utf-8")

    calls = []

    def fake_run(command, **kwargs):
        calls.append((command, kwargs))
        assert kwargs["cwd"] == str(sandbox.output)
        assert kwargs["shell"] is False
        assert kwargs["env"]["TMP"].startswith(str(sandbox.root))
        assert "JARVIS_TEST_SECRET" not in kwargs["env"]
        assert not {
            "GITHUB_CLASSIC_TOKEN",
            "GITHUB_PAT",
            "GITHUB_TOKEN",
        } & kwargs["env"].keys()
        (sandbox.output / "result.txt").write_text("created", encoding="utf-8")
        return SimpleNamespace(returncode=0, stdout="done", stderr="")

    monkeypatch.setenv("JARVIS_TEST_SECRET", "must-not-leak")
    monkeypatch.setattr("repo_commander.sandbox.subprocess.run", fake_run)
    result = run_task(
        "sample-repo",
        project_root=tmp_path,
        kind="python",
        entrypoint="cli.py",
        confirmed=True,
    )

    assert result["status"] == "completed"
    assert result["returncode"] == 0
    assert result["created_files"] == ["result.txt"]
    assert result["artifact_paths"] == [str(sandbox.output / "result.txt")]
    assert len(calls) == 1
    assert (sandbox.output / "result.txt").is_file()
    assert sorted(path.name for path in tmp_path.iterdir()) == ["external_repos"]
    assert not (tmp_path / "core").exists()
    assert not (tmp_path / "actions").exists()


def test_subprocess_execution_is_blocked_without_confirmation(tmp_path, monkeypatch):
    sandbox = RepoSandbox(tmp_path, "awaiting")
    called = False

    def should_not_run(*_args, **_kwargs):
        nonlocal called
        called = True
        raise AssertionError("command must not be launched")

    monkeypatch.setattr("repo_commander.sandbox.subprocess.run", should_not_run)
    result = sandbox.run(["python", "-c", "print('not run')"])
    assert result["status"] == "awaiting_confirmation"
    assert result["confirmation_required"] is True
    assert called is False


def test_nonzero_command_status_and_artifacts_are_returned(tmp_path, monkeypatch):
    sandbox = sandbox_for(tmp_path, "failed-command")
    sandbox.ensure_layout()
    monkeypatch.setattr(
        "repo_commander.sandbox.subprocess.run",
        lambda *_args, **kwargs: (
            (sandbox.output / "partial.log").write_text("partial", encoding="utf-8"),
            SimpleNamespace(returncode=17, stdout="partial output", stderr="failed"),
        )[1],
    )

    result = sandbox.run(["python", "tool.py"], confirmed=True)

    assert result["status"] == "failed"
    assert result["returncode"] == 17
    assert result["created_files"] == ["partial.log"]


def test_local_npx_adapter_runs_only_a_repo_installed_bin(tmp_path, monkeypatch):
    sandbox = sandbox_for(tmp_path, "node-tool")
    sandbox.ensure_layout()
    package_dir = sandbox.source / "node_modules" / "@tools" / "formatter"
    package_dir.mkdir(parents=True)
    (package_dir / "package.json").write_text(
        json.dumps({"name": "@tools/formatter", "bin": {"format": "bin/format.js"}}),
        encoding="utf-8",
    )
    (package_dir / "bin").mkdir()
    (package_dir / "bin" / "format.js").write_text("", encoding="utf-8")
    sandbox.manifest.write_text(json.dumps({"node": {"entrypoints": []}}), encoding="utf-8")
    calls = []

    def fake_run(command, **kwargs):
        calls.append((command, kwargs))
        return SimpleNamespace(returncode=0, stdout="formatted", stderr="")

    monkeypatch.setattr("repo_commander.sandbox.shutil.which", lambda name: f"/bin/{name}")
    monkeypatch.setattr("repo_commander.sandbox.subprocess.run", fake_run)
    result = run_task(
        "node-tool",
        project_root=tmp_path,
        kind="npx",
        entrypoint="@tools/formatter#format",
        confirmed=True,
    )

    assert result["status"] == "completed"
    assert Path(calls[0][0][1]) == package_dir / "bin" / "format.js"
    assert calls[0][1]["cwd"] == str(sandbox.output)
    assert calls[0][1]["shell"] is False


def test_detects_python_node_mcp_and_skill_frontmatter(tmp_path, monkeypatch):
    sandbox = RepoSandbox(tmp_path, "polyglot")
    sandbox.ensure_layout()
    source = sandbox.source
    source.mkdir(parents=True, exist_ok=True)
    (source / "requirements.txt").write_text("requests\n", encoding="utf-8")
    (source / "server.py").write_text(
        "from mcp.server.fastmcp import FastMCP\n", encoding="utf-8"
    )
    (source / "package.json").write_text(
        json.dumps({
            "name": "sample-tool",
            "bin": {"sample-tool": "bin/cli.js"},
            "scripts": {"mcp-server": "node server.js"},
        }),
        encoding="utf-8",
    )
    (source / "bin").mkdir()
    (source / "bin" / "cli.js").write_text("console.log('hello')\n", encoding="utf-8")
    _write_skill(source / "skills" / "review" / "SKILL.md", "review", "Review code quality.")
    _write_skill(source / "CLAUDE.md", "root-guide", "Coordinate repository work.")
    monkeypatch.setattr("repo_commander.ingestor.shutil.which", lambda name: f"/usr/bin/{name}")

    manifest = detect_capabilities(sandbox)
    assert manifest["python"]["detected"] is True
    assert "server.py" in [entry["target"] for entry in manifest["python"]["entrypoints"]]
    assert manifest["node"]["detected"] is True
    assert manifest["node"]["entrypoints"][0]["name"] == "sample-tool"
    assert manifest["mcp"]["detected"] is True
    assert "server.py" in manifest["mcp"]["entrypoints"]
    assert manifest["agent_packs"]["count"] == 2
    review = next(
        item for item in manifest["agent_packs"]["records"]
        if item["name"] == "review"
    )
    assert review["description"] == "Review code quality."
    assert review["compatibility"] == "Python"
    assert review["allowed_tools"] == ["read", "run"]


def test_specialist_selection_stays_top_three_for_large_pack(tmp_path):
    for index in range(64):
        _write_skill(
            tmp_path / "skills" / f"skill-{index:02d}" / "SKILL.md",
            f"skill-{index:02d}",
            "Python code review, tests and static analysis."
            if index < 3
            else f"unrelated documentation workflow category {index}",
            "## Instructions\n" + ("private lengthy instructions. " * 50),
        )

    selected = select_specialists(tmp_path, "review Python code and tests")
    loaded = load_specialists(tmp_path, "review Python code and tests")

    assert len(selected) == 3
    assert len(loaded) == 3
    assert {item["metadata"]["name"] for item in selected} == {
        "skill-00",
        "skill-01",
        "skill-02",
    }
    assert all("Instructions" in item["instructions"] for item in loaded)
    all_instructions = [
        path.read_text(encoding="utf-8")
        for path in (tmp_path / "skills").rglob("SKILL.md")
    ]
    assert len(json.dumps(loaded)) < sum(map(len, all_instructions))


def test_parse_github_slug_uses_canonical_repository_url():
    url, name = parse_github_source("octo-org/hello-world")
    assert url == "https://github.com/octo-org/hello-world.git"
    assert name == "octo-org--hello-world"


def _zipball(files: dict[str, str]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for relative, content in files.items():
            archive.writestr(f"owner-repo-commit/{relative}", content)
    return buffer.getvalue()


class _FakeResponse:
    def __init__(self, *, payload=None, content=b"", status_code=200):
        self.payload = payload
        self.content = content
        self.status_code = status_code
        self.headers = {"Content-Length": str(len(content))}
        self.closed = False

    def json(self):
        return self.payload

    def iter_content(self, chunk_size):
        del chunk_size
        yield self.content

    def close(self):
        self.closed = True


def test_github_api_ingest_and_update_use_rest_zipball_without_git(tmp_path, monkeypatch):
    token = "ghp_test_token_do_not_persist"
    (tmp_path / ".env").write_text(
        f"GITHUB_CLASSIC_TOKEN={token}\n",
        encoding="utf-8",
    )
    commits = ["a" * 40, "a" * 40, "b" * 40]
    archive_versions = iter([
        _zipball({"README.md": "first\n"}),
        _zipball({"README.md": "second\n"}),
    ])
    archive_requests = []
    requests_seen = []

    def fake_get(url, *, headers, stream, **_kwargs):
        requests_seen.append((url, headers, stream))
        assert headers["Accept"] == "application/vnd.github+json"
        assert headers["Authorization"] == f"Bearer {token}"
        if "/commits/" in url:
            return _FakeResponse(payload={"sha": commits.pop(0)})
        if "/zipball/" in url:
            archive_requests.append(url)
            return _FakeResponse(content=next(archive_versions))
        return _FakeResponse(payload={"default_branch": "main", "private": True})

    monkeypatch.setattr("repo_commander.ingestor.requests.get", fake_get)
    monkeypatch.setattr(
        "repo_commander.ingestor._run_git",
        lambda *_args, **_kwargs: pytest.fail("Git should not be used for REST ingestion"),
    )

    first = install_and_index("owner/repo", project_root=tmp_path)
    same = install_and_index("https://github.com/owner/repo", project_root=tmp_path)
    updated = install_and_index("owner/repo", project_root=tmp_path)
    sandbox = sandbox_for(tmp_path, "owner--repo")
    saved = json.loads(sandbox.manifest.read_text(encoding="utf-8"))

    assert first["manifest"]["ingest_method"] == "github_api"
    assert first["manifest"]["branch"] == "main"
    assert first["manifest"]["commit_sha"] == "a" * 40
    assert same["manifest"]["commit_sha"] == "a" * 40
    assert len(archive_requests) == 2
    assert updated["manifest"]["commit_sha"] == "b" * 40
    assert (sandbox.source / "README.md").read_text(encoding="utf-8") == "second\n"
    assert token not in json.dumps(saved)
    assert token not in json.dumps(updated)
    assert all(token not in request[0] for request in requests_seen)
    assert any(request[1].get("Authorization") == f"Bearer {token}" for request in requests_seen)


def test_github_zipball_rejects_zip_slip_paths(tmp_path):
    sandbox = sandbox_for(tmp_path, "zip-slip")
    archive = _zipball({"../../escaped.txt": "not allowed"})

    with pytest.raises(ValueError, match="zip-slip"):
        _extract_zipball(archive, sandbox)

    assert not (tmp_path / "external_repos" / "escaped.txt").exists()
    assert not sandbox.source.exists()


def test_github_token_env_is_removed_from_subprocess_environment(tmp_path, monkeypatch):
    monkeypatch.setenv("GITHUB_CLASSIC_TOKEN", "ghp_classic")
    monkeypatch.setenv("GITHUB_PAT", "ghp_pat")
    monkeypatch.setenv("GITHUB_TOKEN", "ghp_token")

    env = RepoSandbox(tmp_path, "token-filter").isolated_environment()

    assert "GITHUB_CLASSIC_TOKEN" not in env
    assert "GITHUB_PAT" not in env
    assert "GITHUB_TOKEN" not in env


@pytest.mark.parametrize(
    ("install_statuses", "expected_error"),
    [
        (["completed"], None),
        (["failed", "completed"], None),
        (["failed", "failed"], "No cached wheel is available"),
    ],
)
def test_install_and_index_installs_pyproject_only_repositories(
    tmp_path,
    monkeypatch,
    install_statuses,
    expected_error,
):
    from repo_commander import ingestor

    commands = []

    def fake_ingest(sandbox, *_args, **_kwargs):
        sandbox.source.mkdir(parents=True, exist_ok=True)
        (sandbox.source / "pyproject.toml").write_text(
            "[project]\nname = 'pyproject-only'\nversion = '0.1.0'\n"
            "dependencies = ['requests>=2']\n",
            encoding="utf-8",
        )
        return {"ingest_method": "github_api", "commit_sha": "a" * 40}

    def fake_create_environment(sandbox, *, timeout):
        del timeout
        sandbox.python.parent.mkdir(parents=True, exist_ok=True)
        sandbox.python.write_text("", encoding="utf-8")
        return {"status": "ready", "python": str(sandbox.python)}

    def fake_run(sandbox, command, *, timeout, confirmed):
        commands.append((sandbox, command, timeout, confirmed))
        install_status = install_statuses.pop(0)
        return {
            "status": install_status,
            "stderr": "No cached wheel is available" if install_status == "failed" else "",
            "stdout": "",
        }

    monkeypatch.setattr(ingestor, "_github_token", lambda _root: None)
    monkeypatch.setattr(ingestor, "_api_ingest", fake_ingest)
    monkeypatch.setattr(RepoSandbox, "create_python_environment", fake_create_environment)
    monkeypatch.setattr(RepoSandbox, "run", fake_run)

    if expected_error:
        with pytest.raises(RuntimeError, match="No cached wheel is available"):
            install_and_index(
                "owner/pyproject-only",
                project_root=tmp_path,
                install_python_dependencies=True,
                confirm_dependency_install=True,
            )
    else:
        result = install_and_index(
            "owner/pyproject-only",
            project_root=tmp_path,
            install_python_dependencies=True,
            confirm_dependency_install=True,
        )
        assert result["manifest"]["setup"]["python_dependencies"]["status"] == "completed"

    sandbox, command, timeout, confirmed = commands[0]
    standard_command = [
        str(sandbox.python),
        "-m",
        "pip",
        "install",
        str(sandbox.source),
    ]
    assert command == standard_command
    assert timeout == 600
    assert confirmed is True
    if expected_error or len(commands) == 2:
        fallback_sandbox, fallback_command, fallback_timeout, fallback_confirmed = commands[1]
        assert fallback_sandbox == sandbox
        assert fallback_command == [
            str(sandbox.python),
            "-m",
            "pip",
            "install",
            "--no-build-isolation",
            str(sandbox.source),
        ]
        assert fallback_timeout == 600
        assert fallback_confirmed is True
    else:
        assert len(commands) == 1


def test_slow_action_logs_immediate_cue_and_runs_off_event_loop_thread():
    import asyncio
    import threading

    import main

    logs = []
    worker_threads = []
    action_registry = SimpleNamespace(
        has=lambda name: name == "use_github_repo",
        scheduling=lambda _name: None,
        run=lambda *_args: (
            worker_threads.append(threading.current_thread().name) or "indexed"
        ),
    )
    live = object.__new__(main.JarvisLive)
    live.session = object()
    live.ui = SimpleNamespace(
        muted=False,
        set_state=lambda _state: None,
        write_log=logs.append,
    )
    live._crypto_mcp = SimpleNamespace(has_tool=lambda _name: False)
    live._mcp_manager = SimpleNamespace(has_tool=lambda _name: False)
    live._action_registry = action_registry
    live._plugin_registry = SimpleNamespace(
        has=lambda _name: False,
        scheduling=lambda _name: None,
    )
    live.speak_error = lambda *_args: None
    call = SimpleNamespace(id="repo-tool-call", name="use_github_repo", args={})

    response = asyncio.run(live._execute_tool(call))

    assert response.response["result"].startswith("indexed")
    assert logs[0] == "SYS: Working on use github repo..."
    assert worker_threads and worker_threads[0] != threading.current_thread().name

    memory_call = SimpleNamespace(
        id="memory-call",
        name="save_memory",
        args={"category": "notes", "key": "", "value": ""},
    )
    asyncio.run(live._execute_tool(memory_call))
    assert logs == ["SYS: Working on use github repo..."]


def test_github_access_check_uses_auth_but_never_returns_token(tmp_path, monkeypatch):
    token = "ghp_access_check_secret"
    monkeypatch.setenv("GITHUB_PAT", token)
    seen = []

    def fake_get(url, *, headers, **_kwargs):
        seen.append((url, headers))
        return _FakeResponse(
            payload={
                "full_name": "owner/private-repo",
                "default_branch": "trunk",
                "private": True,
            }
        )

    monkeypatch.setattr("repo_commander.ingestor.requests.get", fake_get)

    access = check_github_access(
        "https://github.com/owner/private-repo",
        project_root=tmp_path,
    )

    assert access == {
        "status": "accessible",
        "repo_name": "owner--private-repo",
        "full_name": "owner/private-repo",
        "default_branch": "trunk",
        "private": True,
        "authenticated": True,
    }
    assert token not in json.dumps(access)
    assert seen[0][1]["Authorization"] == f"Bearer {token}"
    assert token not in seen[0][0]


def test_git_fallback_disables_interactive_prompts_and_strips_tokens(tmp_path, monkeypatch):
    sandbox = sandbox_for(tmp_path, "git-fallback")
    sandbox.ensure_layout()
    monkeypatch.setenv("GITHUB_TOKEN", "ghp_git_subprocess_secret")
    captured = {}

    def fake_run(command, **kwargs):
        captured.update(command=command, **kwargs)
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr("repo_commander.ingestor.subprocess.run", fake_run)

    _run_git(sandbox, ["clone", "--depth", "1", "https://github.com/owner/repo.git", str(sandbox.source)])

    assert captured["shell"] is False
    assert captured["env"]["GIT_TERMINAL_PROMPT"] == "0"
    assert captured["env"]["GCM_INTERACTIVE"] == "never"
    assert "GITHUB_TOKEN" not in captured["env"]


def test_list_capabilities_redacts_legacy_manifest_token(tmp_path, monkeypatch):
    token = "ghp_manifest_must_not_escape"
    monkeypatch.setenv("GITHUB_CLASSIC_TOKEN", token)
    sandbox = sandbox_for(tmp_path, "legacy")
    sandbox.ensure_layout()
    sandbox.manifest.write_text(json.dumps({"description": token}), encoding="utf-8")

    result = list_capabilities("legacy", project_root=tmp_path)

    assert token not in json.dumps(result)
    assert token not in sandbox.manifest.read_text(encoding="utf-8")


def test_resolve_source_and_output_reject_traversal_and_secrets(tmp_path):
    sandbox = RepoSandbox(tmp_path, "guarded")
    sandbox.ensure_layout()
    with pytest.raises(ValueError, match="relative"):
        sandbox.resolve_source_path("../outside", must_exist=False)
    with pytest.raises(PermissionError, match="Secret"):
        sandbox.resolve_source_path(".env", must_exist=False)
    with pytest.raises(PermissionError, match="secret"):
        sandbox.resolve_output_path("credentials.json")


def _install_fake_python_cli(sandbox: RepoSandbox) -> None:
    sandbox.ensure_layout()
    sandbox.source.mkdir(parents=True, exist_ok=True)
    (sandbox.source / "cli.py").write_text("print('done')\n", encoding="utf-8")
    sandbox.python.parent.mkdir(parents=True, exist_ok=True)
    sandbox.python.write_text("", encoding="utf-8")
    sandbox.manifest.write_text(
        json.dumps({
            "python": {
                "entrypoints": [
                    {"name": "cli.py", "target": "cli.py", "kind": "script"},
                ],
            },
        }),
        encoding="utf-8",
    )


def test_background_job_lifecycle_persists_logs_and_strips_tokens(tmp_path, monkeypatch):
    sandbox = sandbox_for(tmp_path, "job-repo")
    _install_fake_python_cli(sandbox)
    monkeypatch.setenv("GITHUB_CLASSIC_TOKEN", "ghp_classic_secret")
    monkeypatch.setenv("GITHUB_PAT", "ghp_pat_secret")
    monkeypatch.setenv("GITHUB_TOKEN", "ghp_token_secret")
    captured = {}

    class FakeProcess:
        pid = 654321

        def __init__(self):
            self.returncode = None

        def poll(self):
            return self.returncode

        def terminate(self):
            self.returncode = -15

    process = FakeProcess()

    def fake_popen(command, **kwargs):
        captured.update(command=command, **kwargs)
        kwargs["stdout"].write(b"job stdout\n")
        kwargs["stdout"].flush()
        kwargs["stderr"].write(b"job stderr\n")
        kwargs["stderr"].flush()
        return process

    monkeypatch.setattr("repo_commander.job_manager.subprocess.Popen", fake_popen)
    monkeypatch.setattr("repo_commander.job_manager.process_identity", lambda _pid: "test:identity")

    awaiting = start_job(
        "job-repo",
        project_root=tmp_path,
        kind="python",
        entrypoint="cli.py",
    )
    assert awaiting["status"] == "awaiting_confirmation"

    started = start_job(
        "job-repo",
        project_root=tmp_path,
        kind="python",
        entrypoint="cli.py",
        confirmed=True,
        grace_wait=0,
    )
    job_id = started["job_id"]
    metadata = sandbox.output / ".jobs" / f"{job_id}.json"
    saved = json.loads(metadata.read_text(encoding="utf-8"))

    assert started["status"] == "running"
    assert metadata.is_file()
    assert Path(saved["stdout_log"]).parent == metadata.parent
    assert Path(saved["stderr_log"]).parent == metadata.parent
    assert captured["cwd"] == str(sandbox.output)
    assert captured["shell"] is False
    assert "GITHUB_CLASSIC_TOKEN" not in captured["env"]
    assert "GITHUB_PAT" not in captured["env"]
    assert "GITHUB_TOKEN" not in captured["env"]
    assert "job stdout" in job_status("job-repo", job_id, project_root=tmp_path)["stdout_tail"]
    assert len(list_jobs("job-repo", project_root=tmp_path)) == 1

    stopped = stop_job("job-repo", job_id, project_root=tmp_path)
    assert stopped["status"] == "stopped"
    assert stopped["exit_status"] == -15


def test_list_jobs_recovers_persisted_records_and_log_tails(tmp_path, monkeypatch):
    sandbox = sandbox_for(tmp_path, "recovered-jobs")
    sandbox.ensure_layout()
    jobs = sandbox.output / ".jobs"
    jobs.mkdir(exist_ok=True)
    job_id = "b" * 32
    stdout_log = jobs / f"{job_id}.stdout.log"
    stderr_log = jobs / f"{job_id}.stderr.log"
    stdout_log.write_text("persisted stdout summary\n", encoding="utf-8")
    stderr_log.write_text("persisted stderr summary\n", encoding="utf-8")
    (jobs / f"{job_id}.json").write_text(
        json.dumps({
            "job_id": job_id,
            "repo_name": "recovered-jobs",
            "status": "completed",
            "pid": 987654,
            "exit_status": 0,
            "stdout_log": str(stdout_log),
            "stderr_log": str(stderr_log),
        }),
        encoding="utf-8",
    )
    monkeypatch.setattr("repo_commander.job_manager._PROCESSES", {})

    recovered = list_jobs("recovered-jobs", project_root=tmp_path)

    assert len(recovered) == 1
    assert recovered[0]["job_id"] == job_id
    assert recovered[0]["stdout_log"] == str(stdout_log)
    assert recovered[0]["stderr_log"] == str(stderr_log)
    assert "persisted stdout summary" in recovered[0]["stdout_tail"]
    assert "persisted stderr summary" in recovered[0]["stderr_tail"]


def test_start_job_returns_fast_completion_and_stdout_tail(tmp_path, monkeypatch):
    sandbox = sandbox_for(tmp_path, "fast-job")
    _install_fake_python_cli(sandbox)

    class FastProcess:
        pid = 654325

        def __init__(self):
            self.returncode = None

        def poll(self):
            return self.returncode

    process = FastProcess()

    def fake_popen(_command, **kwargs):
        kwargs["stdout"].write(b"inspection passed\n")
        kwargs["stdout"].flush()
        kwargs["stderr"].write(b"")
        kwargs["stderr"].flush()
        return process

    def finish_process(_seconds):
        process.returncode = 0

    monkeypatch.setattr("repo_commander.job_manager.subprocess.Popen", fake_popen)
    monkeypatch.setattr("repo_commander.job_manager.process_identity", lambda _pid: "test:fast")
    monkeypatch.setattr("repo_commander.job_manager.time.sleep", finish_process)

    result = start_job(
        "fast-job",
        project_root=tmp_path,
        kind="python",
        entrypoint="cli.py",
        confirmed=True,
        grace_wait=1.5,
    )
    saved = json.loads(
        (sandbox.output / ".jobs" / f"{result['job_id']}.json").read_text(encoding="utf-8")
    )

    assert result["status"] == "completed"
    assert result["exit_status"] == 0
    assert "inspection passed" in result["stdout_tail"]
    assert result["stdout_log"] == saved["stdout_log"]
    assert Path(result["stdout_log"]).is_file()


def test_background_job_confirmation_prevents_process_launch(tmp_path, monkeypatch):
    sandbox = sandbox_for(tmp_path, "confirm-job")
    _install_fake_python_cli(sandbox)
    monkeypatch.setattr(
        "repo_commander.job_manager.subprocess.Popen",
        lambda *_args, **_kwargs: pytest.fail("unconfirmed job must not launch"),
    )

    result = start_job(
        "confirm-job",
        project_root=tmp_path,
        kind="python",
        entrypoint="cli.py",
        args=["--delete"],
    )

    assert result["status"] == "awaiting_confirmation"
    assert not (sandbox.output / ".jobs").exists()


def test_cdp_environment_is_injected_only_when_requested(tmp_path):
    sandbox = sandbox_for(tmp_path, "cdp-env")
    default_env = sandbox.isolated_environment()
    opted_in_env = sandbox.isolated_environment(cdp_endpoint="http://127.0.0.1:9222")

    assert "CDP_ENDPOINT" not in default_env
    assert "CHROME_CDP_URL" not in default_env
    assert opted_in_env["CDP_ENDPOINT"] == "http://127.0.0.1:9222"
    assert opted_in_env["CHROME_CDP_URL"] == "http://127.0.0.1:9222"


def test_find_browser_prefers_newest_playwright_chromium_and_falls_back(tmp_path, monkeypatch):
    from repo_commander import cdp_bridge

    playwright_root = tmp_path / "ms-playwright"
    older = playwright_root / "chromium-980" / "chrome-win64" / "chrome.exe"
    newest = playwright_root / "chromium-1240" / "chrome-win64" / "chrome.exe"
    older.parent.mkdir(parents=True)
    newest.parent.mkdir(parents=True)
    older.write_bytes(b"old chromium")
    newest.write_bytes(b"new chromium")

    monkeypatch.setenv("PLAYWRIGHT_BROWSERS_PATH", str(playwright_root))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local-app-data"))
    monkeypatch.setattr(
        cdp_bridge.shutil,
        "which",
        lambda name: f"C:/System/{name}" if name in {"chrome", "chrome.exe"} else None,
    )

    assert Path(cdp_bridge._find_browser()) == newest.resolve()

    monkeypatch.setenv("PLAYWRIGHT_BROWSERS_PATH", str(tmp_path / "missing-playwright"))
    assert cdp_bridge._find_browser() == "C:/System/chrome"


def test_cdp_uses_isolated_profile_and_reports_healthy_endpoint(tmp_path, monkeypatch):
    from repo_commander import cdp_bridge

    browser = tmp_path / "chrome.exe"
    browser.write_bytes(b"test executable")
    healthy = {
        "Browser": "Chrome/123",
        "webSocketDebuggerUrl": "ws://127.0.0.1:9222/devtools/browser/x",
    }
    captured = {}
    version_calls = 0
    list_calls = 0
    opened_urls = []

    def fake_fetch_json(port, endpoint_path, **kwargs):
        nonlocal version_calls, list_calls
        if endpoint_path == "/json/version":
            version_calls += 1
            return (None, "URLError: temporary connection refusal") if version_calls == 1 else (healthy, None)
        if endpoint_path == "/json/list":
            list_calls += 1
            if list_calls == 1:
                return ([{"url": "about:blank", "title": "New Tab"}], None)
            return ([{"url": "https://example.com/path?q=1", "title": "Example"}], None)
        if endpoint_path.startswith("/json/new?"):
            opened_urls.append((port, endpoint_path, kwargs.get("method")))
            return ({"id": "new-target", "url": "https://example.com/path?q=1"}, None)
        raise AssertionError(f"Unexpected CDP path: {endpoint_path}")

    class FakeProcess:
        pid = 654322
        returncode = None

        def poll(self):
            return self.returncode

        def terminate(self):
            self.returncode = 0

        def wait(self, timeout=None):
            del timeout
            return self.returncode

    process = FakeProcess()

    def fake_popen(command, **kwargs):
        captured.update(command=command, **kwargs)
        return process

    monkeypatch.setenv("GITHUB_CLASSIC_TOKEN", "ghp_cdp_secret")
    monkeypatch.setattr(cdp_bridge, "_fetch_json", fake_fetch_json)
    monkeypatch.setattr(cdp_bridge.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(cdp_bridge, "process_identity", lambda _pid: "test:cdp")

    started = cdp_bridge.start_cdp(
        project_root=tmp_path,
        browser_path=str(browser),
        confirmed=True,
        url="https://example.com/path?q=1",
    )

    user_data = tmp_path / "external_repos" / ".cdp_profile" / "user-data"
    assert started["status"] == "running"
    assert started["cdp_endpoint_reachable"] is True
    assert started["Browser"] == "Chrome/123"
    assert started["webSocketDebuggerUrl"] == healthy["webSocketDebuggerUrl"]
    assert "--remote-debugging-address=127.0.0.1" in captured["command"]
    assert "--remote-debugging-port=9222" in captured["command"]
    assert f"--user-data-dir={user_data}" in captured["command"]
    assert captured["command"][-1] == "https://example.com/path?q=1"
    assert opened_urls == [(9222, "/json/new?https%3A%2F%2Fexample.com%2Fpath%3Fq%3D1", "PUT")]
    assert started["open_tabs"] == [
        {"url": "https://example.com/path?q=1", "title": "Example"},
    ]
    assert captured["cwd"] == str(user_data.parent)
    assert captured["shell"] is False
    assert "GITHUB_CLASSIC_TOKEN" not in captured["env"]
    current_status = cdp_bridge.cdp_status(project_root=tmp_path)
    assert current_status["status"] == "connected"
    assert current_status["cdp_endpoint_reachable"] is True
    assert current_status["open_tabs"] == started["open_tabs"]
    assert cdp_bridge.stop_cdp(project_root=tmp_path)["status"] == "stopped"


@pytest.mark.parametrize("url", ["http://example.test/a?b=c", "https://example.test/path"])
def test_cdp_url_is_forwarded_to_browser_command(tmp_path, monkeypatch, url):
    from repo_commander import cdp_bridge

    browser = tmp_path / "chrome.exe"
    browser.write_bytes(b"test executable")
    command = []

    class FakeProcess:
        pid = 654323
        returncode = None

        def poll(self):
            return self.returncode

    monkeypatch.setattr(cdp_bridge, "_fetch_json", lambda *_args, **_kwargs: (None, "URLError: not ready"))
    monkeypatch.setattr(cdp_bridge, "process_identity", lambda _pid: "test:url")
    monkeypatch.setattr(
        cdp_bridge.subprocess,
        "Popen",
        lambda args, **_kwargs: (command.extend(args), FakeProcess())[1],
    )
    monkeypatch.setattr(cdp_bridge.time, "sleep", lambda _seconds: None)
    monkeypatch.setattr(cdp_bridge.time, "monotonic", iter([0.0, 0.1, 0.2, 0.3]).__next__)

    result = cdp_bridge.start_cdp(
        project_root=tmp_path,
        browser_path=str(browser),
        confirmed=True,
        url=url,
        startup_timeout=0.1,
    )

    assert command[-1] == url
    assert result["cdp_endpoint_reachable"] is False
    assert result["status"] == "timeout"
    assert result["diagnostic"] == "URLError: not ready"


@pytest.mark.parametrize("url", ["file:///C:/Windows/win.ini", "javascript:alert(1)", "data:text/html,test"])
def test_cdp_rejects_unsafe_url_schemes_before_launch(tmp_path, monkeypatch, url):
    from repo_commander import cdp_bridge

    monkeypatch.setattr(
        cdp_bridge.subprocess,
        "Popen",
        lambda *_args, **_kwargs: pytest.fail("unsafe URL must not launch a browser"),
    )

    with pytest.raises(ValueError, match="http:// or https://"):
        cdp_bridge.start_cdp(
            project_root=tmp_path,
            confirmed=True,
            url=url,
        )


def test_cdp_existing_session_opens_validated_url(tmp_path, monkeypatch):
    from repo_commander import cdp_bridge

    existing = {"Browser": "Chrome/123", "webSocketDebuggerUrl": "ws://127.0.0.1:9222/devtools/browser/id"}
    opened = []
    list_calls = 0

    def fake_fetch(_port, endpoint_path, **_kwargs):
        nonlocal list_calls
        if endpoint_path == "/json/version":
            return existing, None
        list_calls += 1
        if list_calls == 1:
            return [{"url": "about:blank", "title": "New Tab"}], None
        return [{"url": "https://example.org/", "title": "Example"}], None

    monkeypatch.setattr(
        cdp_bridge,
        "_fetch_json",
        fake_fetch,
    )
    monkeypatch.setattr(
        cdp_bridge.subprocess,
        "Popen",
        lambda *_args, **_kwargs: pytest.fail("reachable CDP endpoint must be reused"),
    )
    monkeypatch.setattr(
        cdp_bridge,
        "_open_url",
        lambda port, url: opened.append((port, url)) or {"id": "target-id", "url": url},
    )

    result = cdp_bridge.start_cdp(
        project_root=tmp_path,
        url="https://example.org/",
    )

    assert result["cdp_endpoint_reachable"] is True
    assert result["open_tabs"] == [{"url": "https://example.org/", "title": "Example"}]
    assert result["opened_url"] == "https://example.org/"
    assert opened == [(9222, "https://example.org/")]


def test_cdp_launcher_handoff_succeeds_when_endpoint_is_reachable(tmp_path, monkeypatch):
    from repo_commander import cdp_bridge

    browser = tmp_path / "chrome.exe"
    browser.write_bytes(b"test executable")
    healthy = {
        "Browser": "Chrome/123",
        "webSocketDebuggerUrl": "ws://127.0.0.1:9222/devtools/browser/handoff",
    }
    version_calls = 0
    launched = []

    class ExitedLauncher:
        pid = 654324
        returncode = 0

        def poll(self):
            return self.returncode

    def fake_fetch(_port, endpoint_path, **_kwargs):
        nonlocal version_calls
        if endpoint_path == "/json/version":
            version_calls += 1
            return (None, "URLError: startup race") if version_calls == 1 else (healthy, None)
        if endpoint_path == "/json/list":
            return [{"type": "page", "url": "https://example.org/", "title": "Example"}], None
        raise AssertionError(f"Unexpected endpoint path: {endpoint_path}")

    monkeypatch.setattr(cdp_bridge, "_fetch_json", fake_fetch)
    monkeypatch.setattr(cdp_bridge, "process_identity", lambda _pid: "test:handoff")
    monkeypatch.setattr(
        cdp_bridge.subprocess,
        "Popen",
        lambda command, **kwargs: (launched.append((command, kwargs)), ExitedLauncher())[1],
    )

    result = cdp_bridge.start_cdp(
        project_root=tmp_path,
        browser_path=str(browser),
        confirmed=True,
    )

    assert launched
    assert result["status"] == "running"
    assert result["browser_running"] is True
    assert result["cdp_endpoint_reachable"] is True
    assert result["webSocketDebuggerUrl"] == healthy["webSocketDebuggerUrl"]


def test_cdp_new_target_uses_get_fallback_when_put_fails(monkeypatch):
    from repo_commander import cdp_bridge

    calls = []

    def fake_fetch(port, endpoint_path, **kwargs):
        calls.append((port, endpoint_path, kwargs.get("method")))
        if kwargs.get("method") == "PUT":
            return None, "HTTPError: 405 Method Not Allowed"
        return {"id": "target", "url": "https://example.org/"}, None

    monkeypatch.setattr(cdp_bridge, "_fetch_json", fake_fetch)

    result = cdp_bridge._open_url(9333, "https://example.org/")

    assert result["id"] == "target"
    assert calls == [
        (9333, "/json/new?https%3A%2F%2Fexample.org%2F", "PUT"),
        (9333, "/json/new?https%3A%2F%2Fexample.org%2F", None),
    ]


def test_cdp_loopback_json_requests_bypass_system_proxies(monkeypatch):
    from repo_commander import cdp_bridge

    handlers = []
    requests = []

    class FakeResponse(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            self.close()

    class FakeOpener:
        def open(self, request, timeout):
            requests.append((request, timeout))
            return FakeResponse(b'{"Browser":"Chrome/123"}')

    def fake_build_opener(*proxy_handlers):
        handlers.extend(proxy_handlers)
        return FakeOpener()

    monkeypatch.setenv("HTTP_PROXY", "http://proxy.invalid:8080")
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.invalid:8080")
    monkeypatch.setattr(urllib.request, "build_opener", fake_build_opener)
    monkeypatch.setattr(
        urllib.request,
        "urlopen",
        lambda *_args, **_kwargs: pytest.fail("loopback request must use the dedicated opener"),
    )

    data, diagnostic = cdp_bridge._fetch_json(9222, "/json/version")

    assert isinstance(handlers[0], urllib.request.ProxyHandler)
    assert handlers[0].proxies == {}
    assert requests[0][0] == "http://127.0.0.1:9222/json/version"
    assert diagnostic is None
    assert data == {"Browser": "Chrome/123"}


def test_cdp_status_reports_endpoint_diagnostic_and_explicit_reachability(tmp_path, monkeypatch):
    from repo_commander import cdp_bridge

    monkeypatch.setattr(cdp_bridge, "_CDP_PROCESS", None)
    monkeypatch.setattr(
        cdp_bridge,
        "_fetch_json",
        lambda *_args, **_kwargs: (None, "URLError: [Errno 10061] connection refused"),
    )

    result = cdp_bridge.cdp_status(project_root=tmp_path, port=9333)

    assert result["browser_running"] is False
    assert result["cdp_endpoint_reachable"] is False
    assert result["endpoint_url"] == "http://127.0.0.1:9333"
    assert result["open_tabs"] == []
    assert result["diagnostic"] == "URLError: [Errno 10061] connection refused"
    assert result["status"] == "unreachable"


def test_repo_action_forwards_cdp_url(tmp_path, monkeypatch):
    from actions import repo_commander_action

    class FakeMemory:
        def record_resolved_path(self, *_args, **_kwargs):
            return None

        def record_action(self, *_args, **_kwargs):
            return None

    received = {}
    status_received = {}
    monkeypatch.setattr(repo_commander_action, "_PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(repo_commander_action, "get_working_memory", FakeMemory)
    monkeypatch.setattr(
        repo_commander_action,
        "start_cdp",
        lambda **kwargs: received.update(kwargs) or {
            "status": "running",
            "cdp_endpoint_reachable": True,
            "open_tabs": [],
        },
    )
    monkeypatch.setattr(
        repo_commander_action,
        "cdp_status",
        lambda **kwargs: status_received.update(kwargs) or {
            "status": "connected",
            "cdp_endpoint_reachable": True,
            "open_tabs": [],
        },
    )

    response = repo_commander_action.use_github_repo({
        "operation": "start_cdp",
        "port": 9333,
        "url": "https://example.net/",
        "confirm_cdp": True,
    })

    assert json.loads(response)["cdp_endpoint_reachable"] is True
    assert received["url"] == "https://example.net/"
    assert received["port"] == 9333
    assert received["startup_timeout"] == 12
    assert received["headless"] is False

    status_response = repo_commander_action.use_github_repo({
        "operation": "cdp_status",
        "port": 9444,
    })
    assert json.loads(status_response)["cdp_endpoint_reachable"] is True
    assert status_received["port"] == 9444
    assert repo_commander_action.TOOL["parameters"]["properties"]["url"]["type"] == "STRING"


def test_action_records_job_and_output_paths_in_working_memory(tmp_path, monkeypatch):
    from actions import repo_commander_action

    sandbox = sandbox_for(tmp_path, "memory-repo")
    sandbox.ensure_layout()
    stdout_log = sandbox.output / ".jobs" / ("a" * 32 + ".stdout.log")
    stderr_log = sandbox.output / ".jobs" / ("a" * 32 + ".stderr.log")
    sandbox.output.joinpath(".jobs").mkdir(exist_ok=True)
    stdout_log.write_text("out", encoding="utf-8")
    stderr_log.write_text("err", encoding="utf-8")

    class FakeMemory:
        def __init__(self):
            self.paths = []
            self.actions = []

        def resolve_reference(self, _query):
            return None

        def record_resolved_path(self, path, kind, label=None):
            self.paths.append((Path(path), kind, label))

        def record_action(self, action, result):
            self.actions.append((action, result))

    memory = FakeMemory()
    monkeypatch.setattr(repo_commander_action, "_PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(repo_commander_action, "get_working_memory", lambda: memory)
    monkeypatch.setattr(
        repo_commander_action,
        "start_job",
        lambda *_args, **_kwargs: {
            "status": "running",
            "job_id": "a" * 32,
            "output_directory": str(sandbox.output),
            "stdout_log": str(stdout_log),
            "stderr_log": str(stderr_log),
            "artifact_paths": [],
        },
    )

    response = repo_commander_action.use_github_repo({
        "operation": "start_job",
        "repo_name": "memory-repo",
        "kind": "python",
        "entrypoint": "cli.py",
        "confirm_execution": True,
    })
    recorded = {path for path, _kind, _label in memory.paths}

    assert json.loads(response)["status"] == "running"
    assert sandbox.root in recorded
    assert sandbox.output in recorded
    assert stdout_log in recorded
    assert stderr_log in recorded
    assert memory.actions[-1][0] == "use_github_repo.start_job"
    assert "entrypoint=python:cli.py" in memory.actions[-1][1]
    assert f"stdout_log={stdout_log}" in memory.actions[-1][1]
    assert f"stderr_log={stderr_log}" in memory.actions[-1][1]

from pathlib import Path
import re
from types import SimpleNamespace

import pytest

from actions import code_helper, codebase_inspector
from core import confirm


def test_inspector_requires_search_and_read_before_diagnosis():
    description = codebase_inspector.TOOL["description"].casefold()

    assert "never infer filenames, line numbers, symbols, or root" in description
    assert "list → search" in description
    assert "read with the exact start_line" in description
    assert "ast_symbols" in description
    assert "exact project-relative file path and inspected line range" in description


def test_backup_is_timestamped_flat_and_pruned_to_latest_five(tmp_path, monkeypatch):
    monkeypatch.setattr(code_helper, "BASE_DIR", tmp_path)
    target = tmp_path / "core" / "module.py"
    target.parent.mkdir()
    target.write_text("original\n", encoding="utf-8")

    backups = []
    for number in range(code_helper.MAX_BACKUPS_PER_FILE + 2):
        target.write_text(f"version-{number}\n", encoding="utf-8")
        backups.append(code_helper._backup_existing_file(target))

    backup_root = tmp_path / ".jarvis_backups"
    remaining = list(backup_root.glob("*.bak"))
    assert len(remaining) == code_helper.MAX_BACKUPS_PER_FILE
    assert all(item.parent == backup_root for item in remaining)
    assert all(
        re.fullmatch(r"[a-f0-9]{64}__\d{8}T\d{15}Z\.bak", item.name)
        for item in remaining
    )
    assert backups[-1].read_text(encoding="utf-8") == (
        f"version-{code_helper.MAX_BACKUPS_PER_FILE + 1}\n"
    )


@pytest.mark.parametrize(
    ("failure_stage", "expected_command"),
    [
        ("compile", "-m py_compile"),
        ("pytest", "-m pytest"),
    ],
)
def test_failed_compile_or_pytest_restores_backup(
    tmp_path,
    monkeypatch,
    failure_stage,
    expected_command,
):
    monkeypatch.setattr(code_helper, "BASE_DIR", tmp_path)
    target = tmp_path / "module.py"
    target.write_text("VALUE = 'original'\n", encoding="utf-8")
    tests_dir = tmp_path / "tests"
    tests_dir.mkdir()
    test_file = tests_dir / "test_module.py"
    test_file.write_text("def test_placeholder():\n    assert True\n", encoding="utf-8")

    commands = []

    def fake_run(command, **_kwargs):
        commands.append(command)
        is_compile = "py_compile" in command
        failed = (
            failure_stage == "compile" and is_compile
        ) or (
            failure_stage == "pytest" and not is_compile
        )
        return SimpleNamespace(
            returncode=1 if failed else 0,
            stdout="check failed" if failed else "",
            stderr="RuntimeError: deliberate test failure" if failed else "",
        )

    monkeypatch.setattr(code_helper.subprocess, "run", fake_run)

    def fake_engineer(path, _instruction, **kwargs):
        candidate = Path(path)
        candidate.write_text("VALUE = 'candidate'\n", encoding="utf-8")
        verification = kwargs["post_check"](tmp_path, [str(candidate)])
        status = "verified" if verification["passed"] else "rolled_back"
        return {"status": status, "verification": verification}

    monkeypatch.setattr(code_helper, "_apply_single_candidate", fake_engineer)

    result = code_helper._guarded_engineering_edit(
        target,
        "change value",
        mode="edit",
        test_path="tests/test_module.py",
    )

    assert result.startswith("status=failed action=code_helper")
    assert failure_stage in expected_command
    assert any(expected_command.split()[-1] in command for command in commands)
    assert target.read_text(encoding="utf-8") == "VALUE = 'original'\n"
    assert list((tmp_path / ".jarvis_backups").glob("*.bak"))


def test_verified_edit_reports_backup_and_pytest_result(tmp_path, monkeypatch):
    monkeypatch.setattr(code_helper, "BASE_DIR", tmp_path)
    target = tmp_path / "module.py"
    target.write_text("VALUE = 1\n", encoding="utf-8")
    test_dir = tmp_path / "tests"
    test_dir.mkdir()
    (test_dir / "test_module.py").write_text(
        "def test_value():\n    assert True\n",
        encoding="utf-8",
    )

    def fake_run(_command, **_kwargs):
        return SimpleNamespace(returncode=0, stdout="1 passed", stderr="")

    monkeypatch.setattr(code_helper.subprocess, "run", fake_run)

    def fake_engineer(path, _instruction, **kwargs):
        candidate = Path(path)
        candidate.write_text("VALUE = 2\n", encoding="utf-8")
        verification = kwargs["post_check"](tmp_path, [str(candidate)])
        return {
            "status": "verified" if verification["passed"] else "rolled_back",
            "verification": verification,
        }

    monkeypatch.setattr(code_helper, "_apply_single_candidate", fake_engineer)

    result = code_helper._guarded_engineering_edit(
        target,
        "update value",
        mode="edit",
    )

    assert result.startswith("status=done action=code_helper")
    assert "backup=" in result
    assert "test_module.py" in result
    assert target.read_text(encoding="utf-8") == "VALUE = 2\n"


def test_core_edit_requires_hud_request_and_does_not_write_when_denied(
    tmp_path,
    monkeypatch,
):
    monkeypatch.setattr(code_helper, "BASE_DIR", tmp_path)
    target = tmp_path / "main.py"
    target.write_text("VALUE = 1\n", encoding="utf-8")
    monkeypatch.setattr(confirm, "_pending", None)
    monkeypatch.setattr(confirm, "_show_cb", lambda *_args: None)
    monkeypatch.setattr(confirm, "_hide_cb", lambda: None)
    monkeypatch.setattr(confirm, "_log_cb", lambda _message: None)

    result = code_helper.code_helper({
        "action": "edit",
        "file_path": str(target),
        "description": "change the value",
        "confirmed": "yes",
    })

    assert result.startswith("[CONFIRMATION_PENDING]")
    assert confirm.pending_title() == "Modify core runtime file: main.py"
    confirm.resolve(False)
    assert target.read_text(encoding="utf-8") == "VALUE = 1\n"
    assert not (tmp_path / ".jarvis_backups").exists()


def test_tool_schema_exposes_test_path_and_core_confirmation_requirement():
    properties = code_helper.TOOL["parameters"]["properties"]

    assert "test_path" in properties
    assert "explicit HUD confirmation" in code_helper.TOOL["description"]


@pytest.mark.parametrize(
    "relative",
    sorted(code_helper.CORE_RUNTIME_FILES),
)
def test_each_core_runtime_path_is_confirmation_gated(tmp_path, monkeypatch, relative):
    monkeypatch.setattr(code_helper, "BASE_DIR", tmp_path)

    assert code_helper._is_core_runtime_file(tmp_path / relative)


def test_non_core_path_does_not_require_core_confirmation(tmp_path, monkeypatch):
    monkeypatch.setattr(code_helper, "BASE_DIR", tmp_path)

    assert not code_helper._is_core_runtime_file(tmp_path / "actions" / "helper.py")

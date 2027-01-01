from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from code_engineer import verifier
from code_engineer.ast_indexer import index_symbols
from code_engineer.patcher import PatchError, apply_patch, apply_verified_changes
from code_engineer.snapshots import create_snapshot, rollback_snapshot


def _passing_check(_root, *, changed_files, timeout):
    return {
        "passed": True,
        "ruff": {"passed": True, "returncode": 0},
        "pytest": {"passed": True, "returncode": 0, "passed_count": 1, "failed_count": 0},
    }


def test_ast_indexer_indexes_symbols_and_cross_file_usages(tmp_path):
    (tmp_path / "module_a.py").write_text(
        "class Service:\n"
        "    def execute(self, value: str) -> str:\n"
        "        return value\n\n"
        "def launch(item: str) -> str:\n"
        "    return Service().execute(item)\n",
        encoding="utf-8",
    )
    (tmp_path / "module_b.py").write_text(
        "from module_a import launch\n\n"
        "def run() -> str:\n"
        "    return launch('ready')\n",
        encoding="utf-8",
    )

    report = index_symbols(tmp_path, "module_a.py", query="launch")

    assert report["indexed_files"] == 2
    assert len(report["symbols"]) == 1
    assert report["symbols"][0]["signature"] == "launch(item: str) -> str"
    assert any(
        reference["path"] == "module_b.py"
        for reference in report["symbols"][0]["references"]
    )


def test_python_syntax_error_is_rejected_before_any_write(tmp_path):
    target = tmp_path / "new_module.py"

    result = apply_verified_changes(
        tmp_path,
        {"new_module.py": "def broken(:\n"},
        expected_new={"new_module.py"},
        verifier=_passing_check,
        snapshot_dir=tmp_path / "snapshots",
    )

    assert result["status"] == "rejected"
    assert "SyntaxError" in result["verification"]["syntax_error"]
    assert not target.exists()
    assert not (tmp_path / "snapshots").exists()


def test_syntax_diagnostic_is_repaired_before_snapshot_and_verification(tmp_path):
    seen = []

    def repair(_current, verification, attempt):
        seen.append((verification["syntax_error"], attempt))
        return {"new_module.py": "VALUE = 1\n"}

    result = apply_verified_changes(
        tmp_path,
        {"new_module.py": "def broken(:\n"},
        expected_new={"new_module.py"},
        verifier=_passing_check,
        repair_callback=repair,
        snapshot_dir=tmp_path / "snapshots",
    )

    assert result["status"] == "verified"
    assert seen and "SyntaxError" in seen[0][0]
    assert seen[0][1] == 1
    assert (tmp_path / "new_module.py").read_text(encoding="utf-8") == "VALUE = 1\n"


def test_snapshot_rollback_restores_pre_edit_content(tmp_path):
    target = tmp_path / "module.py"
    target.write_text("VALUE = 'before'\n", encoding="utf-8")
    snapshot_root = tmp_path / "snapshots"
    snapshot_id = create_snapshot(
        tmp_path,
        ["module.py"],
        snapshot_dir=snapshot_root,
    )
    target.write_text("VALUE = 'after'\n", encoding="utf-8")

    result = rollback_snapshot(
        snapshot_id,
        tmp_path,
        snapshot_dir=snapshot_root,
    )

    assert result["restored"] == ["module.py"]
    assert target.read_text(encoding="utf-8") == "VALUE = 'before'\n"


def test_failed_verification_rolls_back_live_transaction(tmp_path):
    target = tmp_path / "module.py"
    target.write_text("VALUE = 'before'\n", encoding="utf-8")

    result = apply_verified_changes(
        tmp_path,
        {"module.py": "VALUE = 'after'\n"},
        verifier=lambda *_args, **_kwargs: {
            "passed": False,
            "ruff": {"passed": True, "returncode": 0},
            "pytest": {"passed": False, "returncode": 1, "failed": 1},
        },
        snapshot_dir=tmp_path / "snapshots",
    )

    assert result["status"] == "rolled_back"
    assert target.read_text(encoding="utf-8") == "VALUE = 'before'\n"


def test_protected_runtime_file_is_staged_and_live_copy_is_untouched(tmp_path):
    (tmp_path / "main.py").write_text("VALUE = 1\n", encoding="utf-8")
    stage_dir = tmp_path / "code_engineer" / ".staged"

    result = apply_verified_changes(
        tmp_path,
        {"main.py": "VALUE = 2\n"},
        verifier=_passing_check,
        snapshot_dir=tmp_path / "snapshots",
        staged_dir=stage_dir,
    )

    assert result["status"] == "staged_for_approval"
    assert result["files_staged"] == ["main.py"]
    assert (tmp_path / "main.py").read_text(encoding="utf-8") == "VALUE = 1\n"
    assert (Path(result["staged_path"]) / "main.py").read_text(encoding="utf-8") == "VALUE = 2\n"
    assert result["ruff"]["returncode"] == 0
    assert result["pytest"]["returncode"] == 0


def test_ruff_and_pytest_require_explicit_zero_return_codes(tmp_path, monkeypatch):
    completed = iter([
        SimpleNamespace(returncode=1, stdout="F401 unused import\n", stderr=""),
        SimpleNamespace(returncode=0, stdout="2 passed in 0.1s\n", stderr=""),
    ])
    commands = []

    def fake_run(command, **kwargs):
        commands.append((command, kwargs))
        return next(completed)

    monkeypatch.setattr(verifier.subprocess, "run", fake_run)

    result = verifier.run_checks(tmp_path, ["module.py"])

    assert result["passed"] is False
    assert result["ruff"]["passed"] is False
    assert result["ruff"]["returncode"] == 1
    assert result["pytest"]["passed"] is True
    assert result["pytest"]["passed_count"] == 2
    assert result["pytest"]["failed_count"] == 0
    assert all(command[0][0] == verifier.sys.executable for command in commands)
    assert all(kwargs["shell"] is False for _, kwargs in commands)


def test_verification_repair_loop_is_bounded_and_rolls_back(tmp_path):
    target = tmp_path / "module.py"
    target.write_text("VALUE = 1\n", encoding="utf-8")
    checks = []
    repairs = []

    def always_fail(_root, *, changed_files, timeout):
        checks.append(tuple(changed_files))
        return {"passed": False, "pytest": {"returncode": 1, "failed": 1}}

    def repair(current, _verification, attempt):
        repairs.append(attempt)
        return {"module.py": f"VALUE = {attempt + 2}\n"}

    result = apply_verified_changes(
        tmp_path,
        {"module.py": "VALUE = 2\n"},
        verifier=always_fail,
        repair_callback=repair,
        snapshot_dir=tmp_path / "snapshots",
    )

    assert result["status"] == "rolled_back"
    assert len(checks) == 4
    assert repairs == [1, 2, 3]
    assert target.read_text(encoding="utf-8") == "VALUE = 1\n"


def test_targeted_search_replace_uses_transactional_verification(tmp_path):
    target = tmp_path / "module.py"
    target.write_text("VALUE = 1\n", encoding="utf-8")

    result = apply_patch(
        tmp_path,
        "module.py",
        {
            "operation": "search_replace",
            "search": "VALUE = 1",
            "replace": "VALUE = 2",
        },
        verifier=_passing_check,
        snapshot_dir=tmp_path / "snapshots",
    )

    assert result["status"] == "verified"
    assert target.read_text(encoding="utf-8") == "VALUE = 2\n"


def test_secret_paths_are_rejected(tmp_path):
    with pytest.raises(PatchError, match="secret"):
        apply_patch(
            tmp_path,
            ".env",
            {"operation": "create", "content": "TOKEN=not-for-write"},
            verifier=_passing_check,
            snapshot_dir=tmp_path / "snapshots",
        )

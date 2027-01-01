from pathlib import Path

import pytest

from core.action_loader import discover_actions

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def inspector_root(tmp_path, monkeypatch):
    import actions.codebase_inspector as inspector

    monkeypatch.setattr(inspector, "_PROJECT_ROOT", tmp_path.resolve())
    return tmp_path


def test_inspector_is_auto_discovered():
    registry = discover_actions(ROOT / "actions", logger=lambda _message: None)
    assert registry.has("inspect_codebase")
    declaration = next(
        item
        for item in registry.get_tool_declarations()
        if item["name"] == "inspect_codebase"
    )
    assert "cannot create, modify, or delete files" in declaration["description"]


def test_read_returns_only_requested_bounded_line_range(inspector_root):
    import actions.codebase_inspector as inspector

    (inspector_root / "sample.py").write_text(
        "first\nsecond\nthird\nfourth\n", encoding="utf-8"
    )
    result = inspector.inspect_codebase({
        "operation": "read",
        "path": "sample.py",
        "start_line": 2,
        "max_lines": 2,
    })
    assert "2: second" in result
    assert "3: third" in result
    assert "1: first" not in result
    assert "4: fourth" not in result


def test_read_caps_requested_lines_at_200(inspector_root):
    import actions.codebase_inspector as inspector

    source = inspector_root / "many.py"
    source.write_text("\n".join(f"line-{number}" for number in range(1, 251)))
    result = inspector.inspect_codebase({
        "operation": "read",
        "path": "many.py",
        "max_lines": 5000,
    })
    assert "returned_lines=200" in result
    assert "200: line-200" in result
    assert "201: line-201" not in result


def test_list_and_search_skip_excluded_directories(inspector_root):
    import actions.codebase_inspector as inspector

    (inspector_root / "actions").mkdir()
    (inspector_root / "actions" / "visible.py").write_text(
        "def safe_symbol():\n    return 'visible'\n", encoding="utf-8"
    )
    blocked = inspector_root / "venv"
    blocked.mkdir()
    (blocked / "hidden.py").write_text("safe_symbol\n", encoding="utf-8")
    backups = inspector_root / ".jarvis_backups"
    backups.mkdir()
    (backups / "backup.py").write_text("safe_symbol\n", encoding="utf-8")

    listing = inspector.inspect_codebase({"operation": "list"})
    search = inspector.inspect_codebase({
        "operation": "search",
        "query": "safe_symbol",
    })
    assert "actions/" in listing
    assert "venv/" not in listing
    assert ".jarvis_backups/" not in listing
    assert "actions/visible.py:1" in search
    assert "venv/hidden.py" not in search
    assert ".jarvis_backups/backup.py" not in search


@pytest.mark.parametrize(
    "relative_path",
    [
        "config/api_keys.json",
        "memory/long_term.json",
        ".env",
        "../outside.py",
        "..\\outside.py",
        "C:\\Windows\\win.ini",
        "jarvis-mvp/core.py",
        "generated_projects/output.py",
    ],
)
def test_sensitive_excluded_and_traversal_paths_are_blocked(
    inspector_root, relative_path
):
    import actions.codebase_inspector as inspector

    result = inspector.inspect_codebase({
        "operation": "read",
        "path": relative_path,
    })
    assert result.startswith("status=failed action=inspect_codebase")


def test_search_redacts_secret_values_from_source_lines(inspector_root):
    import actions.codebase_inspector as inspector

    source = inspector_root / "settings.py"
    source.write_text('api_key = "actual secret value"\n', encoding="utf-8")
    result = inspector.inspect_codebase({
        "operation": "search",
        "query": "api_key",
    })
    assert "actual secret value" not in result
    assert "[REDACTED]" in result


def test_search_single_file_returns_exact_source_line():
    import actions.codebase_inspector as inspector

    source = ROOT / "actions" / "browser_control.py"
    expected_line, expected_text = next(
        (number, line.strip())
        for number, line in enumerate(
            source.read_text(encoding="utf-8").splitlines(), start=1
        )
        if "def close_browser(" in line
    )
    result = inspector.inspect_codebase({
        "operation": "search",
        "path": "actions/browser_control.py",
        "query": "def close_browser",
        "case_sensitive": True,
    })
    assert f"actions/browser_control.py:{expected_line}: {expected_text}" in result


def test_prompt_routes_code_questions_to_read_only_inspection():
    prompt = (ROOT / "core" / "prompt.txt").read_text(encoding="utf-8")
    assert "[CODEBASE INSPECTION]" in prompt
    assert "read-only inspect_codebase action" in prompt

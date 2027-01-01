from pathlib import Path

import pytest

from actions.file_controller import _is_safe_path, read_file
from actions.file_processor import _validate_archive_members, file_processor
from core.action_loader import ActionRecord, ActionRegistry
from core import durable_memory, plugin_loader
from core.output_paths import validate_safe_output_path
from core.plugin_loader import PluginRecord, PluginRegistry
from core.security_guard import (
    PRIVATE_BLOCKLIST_ROOT,
    SecurityError,
    validate_command_not_private,
    validate_not_private,
)


@pytest.mark.parametrize(
    "target",
    [
        PRIVATE_BLOCKLIST_ROOT,
        PRIVATE_BLOCKLIST_ROOT / "notes.txt",
        Path(r"e:/series/our folder/notes.txt"),
        Path(r"E:\Series\Other\..\Our Folder\notes.txt"),
    ],
)
def test_validate_not_private_rejects_private_root_and_descendants(target):
    with pytest.raises(SecurityError):
        validate_not_private(target)


def test_validate_not_private_allows_sibling_with_similar_name():
    sibling = PRIVATE_BLOCKLIST_ROOT.parent / "Our Folder Archive"
    assert validate_not_private(sibling) == sibling.resolve()


def test_file_controller_allows_paths_outside_the_user_home():
    filesystem_root = Path(Path.home().anchor)
    assert _is_safe_path(filesystem_root)


def test_validate_not_private_rejects_symlink_alias(tmp_path):
    alias = tmp_path / "private-link"
    try:
        alias.symlink_to(PRIVATE_BLOCKLIST_ROOT, target_is_directory=True)
    except OSError as exc:
        pytest.skip(f"Directory symlinks are unavailable: {exc}")

    with pytest.raises(SecurityError):
        validate_not_private(alias / "notes.txt")


@pytest.mark.parametrize(
    "command",
    [
        r"type E:\Series\Our Folder\notes.txt",
        [r"python", r"E:/Series/Our Folder/script.py"],
    ],
)
def test_validate_command_rejects_literal_private_path(command):
    with pytest.raises(SecurityError):
        validate_command_not_private(command)


def test_action_registry_blocks_private_path_before_handler_runs():
    called = False

    def handler(parameters):
        nonlocal called
        called = True
        return "unexpected"

    registry = ActionRegistry(
        {"read": ActionRecord(name="read", handler=handler, valid=True)},
        logger=lambda _message: None,
    )

    result = registry.run(
        "read",
        {"file_path": str(PRIVATE_BLOCKLIST_ROOT / "notes.txt")},
    )

    assert result.startswith("Access denied:")
    assert not called


def test_plugin_registry_blocks_private_path_before_handler_runs(monkeypatch):
    called = False

    def handler(parameters, player=None, session_memory=None):
        nonlocal called
        called = True
        return "unexpected"

    monkeypatch.setattr(plugin_loader, "get_plugin_enabled", lambda _name: True)
    registry = PluginRegistry(
        {"read": PluginRecord(name="read", run=handler, valid=True)},
        logger=lambda _message: None,
    )

    result = registry.run(
        "read",
        {"path": str(PRIVATE_BLOCKLIST_ROOT / "notes.txt")},
    )

    assert result.startswith("Access denied:")
    assert not called


def test_file_tools_reject_private_target_without_reading_it(monkeypatch):
    def forbidden(*_args, **_kwargs):
        pytest.fail("A private target must be blocked before filesystem access.")

    monkeypatch.setattr(Path, "exists", forbidden)

    assert "Access denied" in read_file(str(PRIVATE_BLOCKLIST_ROOT / "notes.txt"))
    assert "Access denied" in file_processor({
        "file_path": str(PRIVATE_BLOCKLIST_ROOT / "notes.txt"),
    })


def test_safe_output_path_rejects_private_target():
    with pytest.raises(SecurityError):
        validate_safe_output_path(PRIVATE_BLOCKLIST_ROOT / "generated.txt")


def test_durable_memory_rejects_private_state_directory(monkeypatch):
    monkeypatch.setenv("JARVIS_STATE_DIR", str(PRIVATE_BLOCKLIST_ROOT))
    with pytest.raises(SecurityError):
        durable_memory.default_state_dir()


def test_archive_extraction_rejects_private_absolute_member(tmp_path):
    with pytest.raises(PermissionError):
        _validate_archive_members(
            tmp_path,
            [str(PRIVATE_BLOCKLIST_ROOT / "secret.txt")],
        )

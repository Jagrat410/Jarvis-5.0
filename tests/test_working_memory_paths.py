from __future__ import annotations

import os
from pathlib import Path

import pytest

from actions import file_controller
from core.security_guard import SecurityError, validate_not_private
from core.session_checkpoint import (
    load_active_path_snapshot,
    save_session_checkpoint,
)
from core.working_memory import get_working_memory


@pytest.fixture(autouse=True)
def reset_path_memory():
    memory = get_working_memory()
    memory.active_folder = None
    memory.active_file = None
    memory.active_repo = None
    memory.recent_paths = []
    yield
    memory.active_folder = None
    memory.active_file = None
    memory.active_repo = None
    memory.recent_paths = []


def test_find_folder_records_active_path_and_resolves_that_folder_outside_cwd(tmp_path, monkeypatch):
    project = tmp_path / "JARVIS 5.0"
    project.mkdir()
    target = tmp_path / "Downloads" / "Release Folder"
    target.mkdir(parents=True)
    monkeypatch.setattr(file_controller, "_PROJECT_ROOT", project)
    monkeypatch.setattr(file_controller, "_get_downloads", lambda: tmp_path / "Downloads")
    monkeypatch.setattr(file_controller, "_get_desktop", lambda: tmp_path / "Desktop")
    monkeypatch.setattr(file_controller, "_get_documents", lambda: tmp_path / "Documents")
    monkeypatch.chdir(tmp_path)

    result = file_controller.find_files(name="", path=str(target), max_results=5)
    resolved = file_controller._resolve_path("that folder")

    assert "Release Folder" in result or "No files found" in result
    assert resolved == target.resolve(strict=False)
    assert get_working_memory().active_folder == str(target.resolve(strict=False))
    assert get_working_memory().resolve_reference("Release Folder") == str(target.resolve(strict=False))
    assert get_working_memory().resolve_reference("that folder") == str(target.resolve(strict=False))


def test_bare_external_repo_folder_resolves_by_owner_repo_suffix(tmp_path, monkeypatch):
    project = tmp_path / "JARVIS 5.0"
    external = project / "external_repos"
    source = external / "Gathin23--cleanyourtv" / "source"
    source.mkdir(parents=True)
    monkeypatch.setattr(file_controller, "_PROJECT_ROOT", project)
    monkeypatch.setattr(file_controller, "_get_downloads", lambda: tmp_path / "Downloads")
    monkeypatch.setattr(file_controller, "_get_desktop", lambda: tmp_path / "Desktop")
    monkeypatch.setattr(file_controller, "_get_documents", lambda: tmp_path / "Documents")
    monkeypatch.chdir(tmp_path)

    resolved = file_controller._resolve_path("cleanyourtv")

    assert resolved == source.resolve(strict=False)


def test_bare_downloads_name_resolves_despite_cwd(tmp_path, monkeypatch):
    project = tmp_path / "JARVIS 5.0"
    project.mkdir()
    downloads = tmp_path / "Downloads"
    target = downloads / "Quarterly Report"
    target.mkdir(parents=True)
    monkeypatch.setattr(file_controller, "_PROJECT_ROOT", project)
    monkeypatch.setattr(file_controller, "_get_downloads", lambda: downloads)
    monkeypatch.setattr(file_controller, "_get_desktop", lambda: tmp_path / "Desktop")
    monkeypatch.setattr(file_controller, "_get_documents", lambda: tmp_path / "Documents")
    monkeypatch.chdir(tmp_path / "elsewhere" if (tmp_path / "elsewhere").exists() else tmp_path)

    resolved = file_controller._resolve_path("Quarterly Report")

    assert resolved == target.resolve(strict=False)
    assert get_working_memory().resolve_reference("quarterly report") == str(target.resolve(strict=False))


def test_security_guard_private_blocklist_remains_enforced():
    private = Path(r"E:\Series\Our Folder")
    if os.name == "nt":
        with pytest.raises(SecurityError):
            validate_not_private(private / "secret.txt")


def test_active_path_snapshot_round_trip():
    memory = get_working_memory()
    target = Path.cwd() / "recent-folder"
    normalized = memory.record_resolved_path(target, "folder", "Recent Folder")
    snapshot = memory.active_path_snapshot()
    memory.active_folder = None
    memory.recent_paths = []
    memory.restore_active_paths(snapshot)

    assert normalized is not None
    assert memory.active_folder == normalized
    assert memory.resolve_reference("that folder") == normalized


def test_session_checkpoint_preserves_active_path_snapshot(tmp_path):
    checkpoint = tmp_path / "session.json"
    memory = get_working_memory()
    target = Path.cwd() / "checkpoint-folder"
    normalized = memory.record_resolved_path(target, "folder", "Checkpoint Folder")

    save_session_checkpoint(
        ["User: locate checkpoint folder", "JARVIS: located"],
        path=checkpoint,
        active_paths=memory.active_path_snapshot(),
    )
    memory.active_folder = None
    memory.recent_paths = []
    memory.restore_active_paths(load_active_path_snapshot(checkpoint))

    assert normalized is not None
    assert memory.active_folder == normalized

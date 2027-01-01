import importlib.util
import json
import sys
from io import StringIO
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import Mock

import pytest

from engines.folder_path_verifier import (
    contains_target_path,
    contains_target_segment_without_conflicts,
    explorer_title_matches_target,
    verify_folder_path,
    vision_confirms_target,
)

TARGET = r"C:\Users\test-user\Downloads"


def _load_worker(monkeypatch, tmp_path, title, uia_text, clock=None):
    import engines.folder_path_verifier as verifier

    controller_module = ModuleType("computer_control")

    class Controller:
        def read_uia_text_state(self, _window_handle):
            return uia_text, False

    controller_module.ComputerController = Controller
    observer_module = ModuleType("screen_observer")

    class Observer:
        def __init__(self, controller):
            self.controller = controller

        def get_active_window(self):
            return SimpleNamespace(
                application="explorer.exe",
                title=title,
                window_handle=123,
            )

    observer_module.ScreenObserver = Observer
    monkeypatch.setitem(sys.modules, "folder_path_verifier", verifier)
    monkeypatch.setitem(sys.modules, "computer_control", controller_module)
    monkeypatch.setitem(sys.modules, "screen_observer", observer_module)
    worker_path = Path(__file__).parents[1] / "engines" / "mvp_folder_path_worker.py"
    spec = importlib.util.spec_from_file_location("folder_worker_test", worker_path)
    worker = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(worker)
    monkeypatch.setattr(sys, "argv", [str(worker_path), str(tmp_path), TARGET])
    output = StringIO()
    monkeypatch.setattr(sys, "__stdout__", output)
    if clock is not None:
        monkeypatch.setattr(worker.time, "monotonic", clock[0])
        monkeypatch.setattr(worker.time, "sleep", clock[1])
    return worker, output


def test_uia_path_match_requires_the_complete_folder_path():
    assert contains_target_path(
        f"File Explorer\nAddress bar\n{TARGET}",
        TARGET,
    )
    assert not contains_target_path(
        r"C:\Users\test-user\Downloads-old",
        TARGET,
    )
    assert not contains_target_path("Downloads", TARGET)
    assert contains_target_path("file:///C:/Users/test-user/Downloads", TARGET)
    assert contains_target_path(TARGET.replace("\\", "\\\\"), TARGET)


def test_explorer_title_must_match_requested_folder_before_path_evidence_counts():
    assert explorer_title_matches_target("Downloads", TARGET)
    assert explorer_title_matches_target("Downloads - File Explorer", TARGET)
    assert explorer_title_matches_target("Downloads (2) - File Explorer", TARGET)
    assert explorer_title_matches_target("File Explorer: Downloads - New tab", TARGET)
    assert not explorer_title_matches_target("Documents", TARGET)
    assert not explorer_title_matches_target("Downloads-old - File Explorer", TARGET)


def test_uia_folder_segment_requires_matching_title_and_no_conflicting_full_path():
    assert contains_target_segment_without_conflicts(
        "Address bar\nDownloads\nFile list",
        TARGET,
    )
    assert contains_target_segment_without_conflicts(
        f"Address bar\n{TARGET}",
        TARGET,
    )
    assert not contains_target_segment_without_conflicts(
        "Address bar\nC:\\Users\\someone-else\\Downloads",
        TARGET,
    )
    assert not contains_target_segment_without_conflicts(
        "Downloads-old",
        TARGET,
    )


def test_worker_accepts_matching_explorer_title_and_uia_segment_without_api_key(
    monkeypatch, tmp_path
):
    worker, output = _load_worker(
        monkeypatch,
        tmp_path,
        "Downloads - File Explorer",
        "Address bar\nDownloads\nFile list",
    )

    assert worker.main() == 0
    result = json.loads(output.getvalue())
    assert result["verified"] is True
    assert result["method"] == "uia"


def test_worker_bounds_uia_polling_before_falling_back(monkeypatch, tmp_path):
    elapsed = [0.0]
    sleeps = []

    def monotonic():
        return elapsed[0]

    def sleep(seconds):
        sleeps.append(seconds)
        elapsed[0] += seconds

    worker, output = _load_worker(
        monkeypatch,
        tmp_path,
        "Documents - File Explorer",
        "",
        clock=(monotonic, sleep),
    )

    assert worker.main() == 0
    result = json.loads(output.getvalue())
    assert result["verified"] is False
    assert sum(sleeps) <= 3.5
    assert sum(sleeps) > 3.0


def test_vision_fallback_requires_confident_navigation_evidence():
    vision = SimpleNamespace(
        status=SimpleNamespace(value="success"),
        confidence=0.9,
        visible_text=["C:/Users/test-user/Downloads"],
        ui_elements=[],
    )
    assert vision_confirms_target(vision, TARGET)


def test_vision_fallback_accepts_explicit_breadcrumb_not_folder_contents():
    breadcrumb = SimpleNamespace(
        label="Downloads",
        text="",
        description="Current folder breadcrumb in Explorer navigation",
    )
    vision = SimpleNamespace(
        status=SimpleNamespace(value="success"),
        confidence=0.85,
        visible_text=["Downloads"],
        ui_elements=[breadcrumb],
    )
    assert vision_confirms_target(vision, TARGET)

    folder_item_only = SimpleNamespace(
        status=SimpleNamespace(value="success"),
        confidence=0.99,
        visible_text=["Downloads"],
        ui_elements=[
            SimpleNamespace(
                label="Downloads",
                text="",
                description="Folder in the file list",
            )
        ],
    )
    assert not vision_confirms_target(folder_item_only, TARGET)


def test_vision_fallback_rejects_low_confidence_or_non_success_observation():
    for status, confidence in (("partial", 0.99), ("success", 0.4)):
        vision = SimpleNamespace(
            status=SimpleNamespace(value=status),
            confidence=confidence,
            visible_text=[TARGET],
            ui_elements=[],
        )
        assert not vision_confirms_target(vision, TARGET)


def test_verifier_fails_closed_when_mvp_sources_are_missing(tmp_path):
    result = verify_folder_path(TARGET, mvp_root=tmp_path)
    assert result["verified"] is False
    assert "unavailable" in result["reason"]


def test_open_folder_returns_verified_result_after_path_verification(
    monkeypatch, tmp_path
):
    import actions.file_controller as module
    import engines.folder_path_verifier as verifier

    target = tmp_path / "Downloads"
    target.mkdir()
    monkeypatch.setattr(module, "_is_safe_path", lambda _path: True)
    monkeypatch.setattr(module, "_OS", "Windows")
    monkeypatch.setattr(module.os, "startfile", Mock())
    from actions import computer_control

    monkeypatch.setattr(computer_control, "_get_api_key", lambda: "")
    path_check = Mock(return_value={
        "verified": True,
        "method": "uia",
        "reason": "full folder path observed",
    })
    monkeypatch.setattr(verifier, "verify_folder_path", path_check)

    result = module.open_folder(str(target))

    assert result.startswith("status=done action=open_folder")
    assert "verified=true" in result
    assert "method=uia" in result
    module.os.startfile.assert_called_once_with(str(target))
    path_check.assert_called_once_with(target, api_key="", timeout=75.0)


def test_open_folder_returns_reason_when_path_cannot_be_verified(
    monkeypatch, tmp_path
):
    import actions.file_controller as module
    import engines.folder_path_verifier as verifier

    target = tmp_path / "Downloads"
    target.mkdir()
    monkeypatch.setattr(module, "_is_safe_path", lambda _path: True)
    monkeypatch.setattr(module, "_OS", "Windows")
    monkeypatch.setattr(module.os, "startfile", Mock())
    from actions import computer_control

    monkeypatch.setattr(computer_control, "_get_api_key", lambda: "")
    monkeypatch.setattr(
        verifier,
        "verify_folder_path",
        Mock(return_value={
            "verified": False,
            "method": "uia",
            "reason": "No active File Explorer window was observed.",
        }),
    )

    result = module.open_folder(str(target))

    assert result.startswith("status=unverified action=open_folder")
    assert "verified=false" in result
    assert "No active File Explorer window was observed." in result


@pytest.mark.parametrize("invalid", ["", "not-a-folder"])
def test_open_folder_rejects_unresolvable_directory(monkeypatch, invalid):
    import actions.file_controller as module

    result = module.open_folder(invalid)
    assert result.startswith("status=failed action=open_folder")


def test_folder_verifier_handles_worker_failure_without_claiming_success(
    monkeypatch, tmp_path
):
    import engines.folder_path_verifier as module

    mvp = tmp_path / "mvp"
    mvp.mkdir()
    (mvp / "screen_observer.py").write_text("", encoding="utf-8")
    (mvp / "vision_analyzer.py").write_text("", encoding="utf-8")
    worker = tmp_path / "mvp_folder_path_worker.py"
    worker.write_text("", encoding="utf-8")
    monkeypatch.setattr(module, "__file__", str(tmp_path / "folder_path_verifier.py"))
    monkeypatch.setattr(
        module.subprocess,
        "run",
        Mock(return_value=SimpleNamespace(stdout="invalid", returncode=1)),
    )

    result = verify_folder_path(TARGET, mvp_root=mvp)
    assert result["verified"] is False
    assert "exited with code 1" in result["reason"]


def test_folder_verifier_uses_a_bounded_caller_timeout(monkeypatch, tmp_path):
    import engines.folder_path_verifier as module

    mvp = tmp_path / "mvp"
    mvp.mkdir()
    (mvp / "screen_observer.py").write_text("", encoding="utf-8")
    (mvp / "vision_analyzer.py").write_text("", encoding="utf-8")
    worker = tmp_path / "mvp_folder_path_worker.py"
    worker.write_text("", encoding="utf-8")
    monkeypatch.setattr(module, "__file__", str(tmp_path / "folder_path_verifier.py"))
    run = Mock(return_value=SimpleNamespace(stdout='{"verified":false}', returncode=0))
    monkeypatch.setattr(module.subprocess, "run", run)

    module.verify_folder_path(TARGET, mvp_root=mvp, timeout=75.0)

    assert run.call_args.kwargs["timeout"] == 75.0

import ctypes
import json
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
import sys
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest

_MVP_ROOT = Path(__file__).resolve().parents[1] / "jarvis-mvp"
if not _MVP_ROOT.is_dir():
    raise RuntimeError(f"MVP capability fixtures are unavailable: {_MVP_ROOT}")

from core import (  # noqa: E402
    action_gateway as native_action_gateway,
    computer_actions as native_computer_actions,
    computer_control as native_computer_control,
    execution_policy as native_execution_policy,
    jarvis_test_resources as native_test_resources,
    runtime_task as native_runtime_task,
    screen_observer as native_screen_observer,
    working_memory as native_working_memory,
)

sys.path.insert(0, str(_MVP_ROOT))

# The exercised capability/orchestrator fixtures still live in the MVP archive.
# Resolve their legacy module names to the native core ports under test.
sys.modules.update({
    "action_gateway": native_action_gateway,
    "computer_actions": native_computer_actions,
    "computer_control": native_computer_control,
    "execution_policy": native_execution_policy,
    "jarvis_test_resources": native_test_resources,
    "runtime_task": native_runtime_task,
    "screen_observer": native_screen_observer,
    "working_memory": native_working_memory,
})

from core.action_gateway import ActionGateway  # noqa: E402
from core.computer_actions import (  # noqa: E402
    ActionExecutor,
    ComputerAction,
    OwnedWindowFocusTarget,
)
from core.computer_control import ComputerController  # noqa: E402
from computer_use_orchestrator import ComputerUseOrchestrator, ComputerUseState
from goal_model import (
    CapabilityObservation,
    CapabilityPlanStep,
    ComputerObserver,
    ComputerVerifier,
    EvidenceFreshness,
)
from core.execution_policy import ExecutionPolicy  # noqa: E402
from core.jarvis_test_resources import (  # noqa: E402
    OwnedResourceRegistry,
    ProcessManager,
)
from real_computer_capability import (
    ComputerActionContext,
    ComputerCapabilityError,
    ComputerExecutionMode,
    RealComputerCapability,
)
import real_computer_capability as capability_module
computer_control_module = native_computer_control
computer_actions_module = native_computer_actions
from core.screen_observer import (  # noqa: E402
    ActiveWindow,
    ObservationStatus,
    ScreenObservation,
    ScreenObserver,
)
from core.working_memory import WorkingMemory  # noqa: E402


_MINIMIZE_CONSOLE_WINDOW = ComputerController._minimize_console_window


@pytest.fixture(autouse=True)
def _disable_real_console_minimization(monkeypatch):
    monkeypatch.setattr(
        ComputerController,
        "_minimize_console_window",
        staticmethod(lambda: None),
    )


def _mock_uia_application(monkeypatch, *, focus_succeeds=True, events=None):
    events = events if events is not None else []
    focus_state = {"focused": False}
    window_spec = SimpleNamespace(
        set_edit_text=lambda text: events.append(("set_edit_text", text)),
    )
    window = SimpleNamespace(
        handle=200,
        process_id=lambda: 5000,
        window_text=lambda: "Untitled - Notepad",
        class_name=lambda: "Notepad",
        child_window=lambda **_kwargs: window_spec,
    )

    def set_focus():
        events.append(("set_focus",))
        focus_state["focused"] = focus_succeeds

    window.set_focus = set_focus
    window.has_keyboard_focus = lambda: focus_state["focused"]
    monkeypatch.setattr(
        ComputerController,
        "_window_is_foreground",
        staticmethod(lambda _window: focus_state["focused"]),
    )
    monkeypatch.setattr(
        ComputerController,
        "_force_win32_foreground",
        staticmethod(lambda _window: focus_state["focused"]),
    )

    class FakeApplication:
        def __init__(self, backend):
            events.append(("application", backend))

        def connect(self, *, title_re, timeout):
            events.append(("connect", title_re, timeout))
            expected = re.compile(title_re, re.IGNORECASE)
            if expected.fullmatch(window.window_text()) is None:
                raise TimeoutError("No matching UIA window.")
            return self

        def top_window(self):
            events.append(("top_window",))
            return window

    import re

    monkeypatch.setattr(computer_control_module.os, "name", "nt")
    monkeypatch.setattr(computer_control_module, "Application", FakeApplication)
    monkeypatch.setattr(
        ComputerController,
        "_process_created_at",
        staticmethod(lambda pid: 10.0 if pid == 5000 else None),
    )
    return ComputerController(), events, window


def test_minimize_console_uses_show_window_and_waits(monkeypatch):
    calls = []
    fake_user32 = SimpleNamespace(
        ShowWindow=lambda hwnd, command: calls.append(("show_window", hwnd, command)),
    )
    fake_kernel32 = SimpleNamespace(
        GetConsoleWindow=lambda: calls.append(("get_console_window",)) or 123,
    )
    monkeypatch.setattr(computer_control_module.os, "name", "nt")
    monkeypatch.setattr(
        computer_control_module.ctypes,
        "windll",
        SimpleNamespace(user32=fake_user32, kernel32=fake_kernel32),
        raising=False,
    )
    monkeypatch.setattr(
        computer_control_module,
        "_wait_action_abortable",
        lambda seconds: calls.append(("abortable_wait", seconds)),
    )

    _MINIMIZE_CONSOLE_WINDOW()

    assert calls == [
        ("get_console_window",),
        ("show_window", 123, 6),
        ("abortable_wait", 1.5),
    ]


def test_type_text_uses_uia_value_pattern_without_pyautogui(monkeypatch):
    controller, events, _window = _mock_uia_application(monkeypatch)
    controller.last_launched_application = "notepad"
    monkeypatch.setattr(
        computer_control_module,
        "_wait_action_abortable",
        lambda seconds: events.append(("abortable_wait", seconds)),
    )
    monkeypatch.setattr(
        controller,
        "_pyautogui",
        lambda: (_ for _ in ()).throw(AssertionError("pyautogui must not type")),
    )

    controller.type_text("JARVIS system online")

    assert events == [
        ("application", "uia"),
        ("connect", r".*Notepad.*", 2.0),
        ("top_window",),
        ("set_focus",),
        ("abortable_wait", 0.5),
        ("set_edit_text", "JARVIS system online"),
    ]


def test_type_text_falls_back_from_document_to_classic_edit(monkeypatch):
    from pywinauto.findwindows import ElementNotFoundError

    controller, events, _window = _mock_uia_application(monkeypatch)
    controller.last_launched_application = "notepad"
    monkeypatch.setattr(controller, "_set_uia_focus", lambda _window: None)

    class WindowWithClassicEdit:
        handle = 200

        def process_id(self):
            return 5000

        def class_name(self):
            return "Notepad"

        def window_text(self):
            return "Untitled - Notepad"

        def child_window(self, *, control_type):
            events.append(("find_control", control_type))
            if control_type == "Document":
                raise ElementNotFoundError("Document control not found.")
            return SimpleNamespace(
                set_edit_text=lambda text: events.append(("set_edit_text", text)),
            )

    monkeypatch.setattr(
        computer_control_module,
        "Application",
        lambda backend: SimpleNamespace(
            connect=lambda **kwargs: (
                events.append(("connect", kwargs["title_re"], kwargs["timeout"]))
                or SimpleNamespace(
                    top_window=lambda: (
                        events.append(("top_window",)) or WindowWithClassicEdit()
                    ),
                )
            ),
        ),
    )

    controller.type_text("JARVIS system online")

    assert events[-3:] == [
        ("find_control", "Document"),
        ("find_control", "Edit"),
        ("set_edit_text", "JARVIS system online"),
    ]


def test_type_text_raises_when_document_and_edit_controls_are_missing(monkeypatch):
    from pywinauto.findwindows import ElementNotFoundError

    controller, events, _window = _mock_uia_application(monkeypatch)
    controller.last_launched_application = "notepad"
    monkeypatch.setattr(controller, "_set_uia_focus", lambda _window: None)

    class WindowWithoutTextControls:
        handle = 200

        def process_id(self):
            return 5000

        def class_name(self):
            return "Notepad"

        def window_text(self):
            return "Untitled - Notepad"

        def child_window(self, *, control_type):
            events.append(("find_control", control_type))
            raise ElementNotFoundError(f"{control_type} control not found.")

    monkeypatch.setattr(
        computer_control_module,
        "Application",
        lambda backend: SimpleNamespace(
            connect=lambda **_kwargs: SimpleNamespace(
                top_window=lambda: WindowWithoutTextControls(),
            ),
        ),
    )

    with pytest.raises(RuntimeError, match="could not set text"):
        controller.type_text("must not be sent")

    assert events[-2:] == [
        ("find_control", "Document"),
        ("find_control", "Edit"),
    ]


def test_type_text_raises_runtime_error_when_document_update_fails(monkeypatch):
    controller, events, _window = _mock_uia_application(monkeypatch)
    controller.last_launched_application = "notepad"

    def fail_set_text(_text):
        events.append(("set_edit_text_failed",))
        raise OSError("UIA ValuePattern unavailable.")

    _window.child_window().set_edit_text = fail_set_text

    with pytest.raises(RuntimeError, match="could not set text"):
        controller.type_text("must not be sent")

    assert events[-1] == ("set_edit_text_failed",)


def test_type_text_falls_back_to_literal_keyboard_input(monkeypatch):
    controller, events, window = _mock_uia_application(monkeypatch)
    controller.last_launched_application = "notepad"
    monkeypatch.setattr(
        ComputerController,
        "_UIA_RETRY_BACKOFF_SECONDS",
        (0.01,),
    )
    monkeypatch.setattr(computer_control_module.time, "sleep", lambda _delay: None)

    def fail_set_text(_text):
        events.append(("set_edit_text_failed",))
        raise OSError("UIA ValuePattern unavailable.")

    window.child_window().set_edit_text = fail_set_text
    window.type_keys = lambda text, **kwargs: events.append(
        ("type_keys", text, kwargs),
    )

    controller.type_text("100% (ready) {now} + ~ ^")

    assert events.count(("set_edit_text_failed",)) == 1
    assert events[-1] == (
        "type_keys",
        "100{%} {(}ready{)} {{}now{}} {+} {~} {^}",
        {
            "pause": 0.05,
            "with_spaces": True,
            "with_tabs": True,
            "with_newlines": True,
            "set_foreground": False,
        },
    )


def test_type_text_aborts_when_uia_cannot_connect(monkeypatch):
    controller, events, _window = _mock_uia_application(monkeypatch)
    controller.last_launched_application = "dummy"

    def fail_connect(*, title_re, timeout):
        events.append(("connect", title_re, timeout))
        raise TimeoutError("Target UIA window not found.")

    monkeypatch.setattr(
        computer_control_module,
        "Application",
        lambda backend: SimpleNamespace(connect=fail_connect),
    )
    with pytest.raises(RuntimeError, match="could not set text"):
        controller.type_text("must not be sent")

    assert events[-1] == ("connect", r"^JARVIS Target Window$", 2.0)


def test_uia_element_wait_retries_until_visible(monkeypatch):
    attempts = []

    class DelayedElement:
        def wait(self, _state, *, timeout):
            attempts.append(timeout)
            if len(attempts) == 1:
                raise TimeoutError("Element is not visible yet.")

    monkeypatch.setattr(
        computer_control_module.time,
        "sleep",
        lambda _seconds: None,
    )

    assert ComputerController._wait_for_uia_element(
        DelayedElement(), timeout_seconds=0.5,
    )
    assert len(attempts) == 2


def test_focus_application_uses_uia_and_verifies_owned_window(monkeypatch):
    controller, events, _window = _mock_uia_application(monkeypatch)

    result = controller.focus_application(
        "notepad",
        window_handle=200,
        process_id=5000,
        process_created_at=10.0,
    )

    assert result == "Successfully focused notepad."
    assert events == [
        ("application", "uia"),
        ("connect", r".*Notepad.*", 2.0),
        ("top_window",),
        ("set_focus",),
    ]
    assert controller.last_focus_diagnostics["verification"] is True
    assert controller.last_focus_diagnostics["target_hwnd"] == 200


def test_focus_application_falls_back_to_win32_thread_attachment(monkeypatch):
    controller, events, window = _mock_uia_application(monkeypatch)

    def reject_uia_focus():
        events.append(("set_focus_failed",))
        raise OSError("UIA focus request was rejected.")

    def win32_focus_fallback(_window):
        events.append(("win32_focus_fallback",))
        window.has_keyboard_focus = lambda: True
        return True

    window.set_focus = reject_uia_focus
    monkeypatch.setattr(
        ComputerController,
        "_force_win32_foreground",
        staticmethod(win32_focus_fallback),
    )
    monkeypatch.setattr(
        ComputerController,
        "_window_is_foreground",
        staticmethod(lambda _window: True),
    )

    result = controller.focus_application("notepad", activation_timeout_seconds=0)

    assert result == "Successfully focused notepad."
    assert ("win32_focus_fallback",) in events
    assert controller.last_focus_diagnostics["verification"] is True


def test_focus_application_uses_direct_win32_foreground_fallback(monkeypatch):
    controller, events, _window = _mock_uia_application(
        monkeypatch,
        focus_succeeds=False,
    )
    monkeypatch.setattr(
        ComputerController,
        "_force_win32_foreground",
        staticmethod(lambda _window: False),
    )

    def direct_foreground(_window):
        events.append(("direct_win32_foreground",))
        return True

    monkeypatch.setattr(
        ComputerController,
        "_direct_win32_foreground",
        classmethod(lambda _cls, window: direct_foreground(window)),
    )

    result = controller.focus_application("notepad", activation_timeout_seconds=0)

    assert result == "Successfully focused notepad."
    assert ("direct_win32_foreground",) in events
    assert controller.last_focus_diagnostics["verification"] is True


def test_focus_application_fails_when_uia_does_not_report_focus(monkeypatch):
    controller, _events, _window = _mock_uia_application(
        monkeypatch,
        focus_succeeds=False,
    )

    result = controller.focus_application("notepad", activation_timeout_seconds=0)

    assert result.startswith("Unable to focus notepad window:")
    assert controller.last_focus_failure == "FOCUS_VERIFICATION_FAILED"
    assert controller.last_focus_diagnostics["verification"] is False


def test_focus_application_rejects_invalid_owned_identity_before_uia(monkeypatch):
    controller, events, _window = _mock_uia_application(monkeypatch)

    result = controller.focus_application(
        "notepad",
        window_handle=0,
        process_id=5000,
        process_created_at=10.0,
    )

    assert result.startswith("Unable to focus")
    assert controller.last_focus_failure == "INVALID_OWNED_WINDOW_IDENTITY"
    assert events == []


def test_wordpad_launches_and_types_through_uia(monkeypatch):
    events = []
    controller, _uia_events, _window = _mock_uia_application(
        monkeypatch,
        events=events,
    )
    monkeypatch.setattr(controller, "_set_uia_focus", lambda _window: None)
    monkeypatch.setattr(
        computer_control_module.shutil,
        "which",
        lambda executable: r"C:\Program Files\Windows NT\Accessories\wordpad.exe"
        if executable == "wordpad.exe" else None,
    )

    class Process:
        pid = 4000

    monkeypatch.setattr(
        computer_control_module.subprocess,
        "Popen",
        lambda arguments, *, shell: (
            events.append(("launch", arguments, shell)) or Process()
        ),
    )
    controller.last_launched_process_created_at = None

    assert controller.open_application("wordpad") == "Successfully launched wordpad."
    # Use the title corresponding to WordPad for the UIA connection.
    edit_spec = SimpleNamespace(
        set_edit_text=lambda text: events.append(("set_edit_text", text)),
    )
    window = SimpleNamespace(
        handle=200,
        process_id=lambda: 5000,
        window_text=lambda: "Document - WordPad",
        class_name=lambda: "WordPadClass",
        set_focus=lambda: events.append(("set_focus",)),
        has_keyboard_focus=lambda: True,
        child_window=lambda **_kwargs: edit_spec,
    )
    monkeypatch.setattr(
        computer_control_module,
        "Application",
        lambda backend: SimpleNamespace(
            connect=lambda **kwargs: events.append(("connect", kwargs)) or SimpleNamespace(
                top_window=lambda: window,
            ),
        ),
    )
    monkeypatch.setattr(
        ComputerController,
        "_process_created_at",
        staticmethod(lambda _pid: 20.0),
    )
    controller.type_text("WordPad UIA test")

    assert events[0] == (
        "launch",
        [r"C:\Program Files\Windows NT\Accessories\wordpad.exe"],
        False,
    )
    assert events[-1] == ("set_edit_text", "WordPad UIA test")
    assert not any(event[0] == "click" for event in events)


def test_dummy_target_launches_with_python_and_types_via_exact_uia_title(monkeypatch):
    events = []
    controller, _uia_events, _window = _mock_uia_application(
        monkeypatch,
        events=events,
    )
    monkeypatch.setattr(controller, "_set_uia_focus", lambda _window: None)

    class Process:
        pid = 4000

    monkeypatch.setattr(computer_control_module.sys, "executable", r"C:\Python\python.exe")
    monkeypatch.setattr(
        computer_control_module.subprocess,
        "Popen",
        lambda arguments, *, shell: (
            events.append(("launch", arguments, shell)) or Process()
        ),
    )
    assert controller.open_application("test target") == "Successfully launched test target."

    edit_spec = SimpleNamespace(
        set_edit_text=lambda text: events.append(("set_edit_text", text)),
    )

    class DummyWindow:
        handle = 200
        def process_id(self): return 5000
        def window_text(self): return "JARVIS Target Window"
        def class_name(self): return "TkTopLevel"
        def set_focus(self): events.append(("set_focus",))
        def has_keyboard_focus(self): return True
        def child_window(self, **_kwargs): return edit_spec

    class DummyApplication:
        def __init__(self, backend):
            events.append(("application", backend))

        def connect(self, **kwargs):
            events.append(("connect", kwargs))
            return self

        def top_window(self):
            events.append(("top_window",))
            return DummyWindow()

    monkeypatch.setattr(computer_control_module, "Application", DummyApplication)
    controller.type_text("Dummy UIA test")

    script = str(
        computer_control_module.Path(computer_control_module.__file__).with_name(
            "dummy_target.py",
        )
    )
    assert events[0] == ("launch", [r"C:\Python\python.exe", script], False)
    assert events[1] == ("application", "uia")
    assert events[2][0:2] == (
        "connect",
        {
            "title_re": r"^JARVIS Target Window$",
            "timeout": ComputerController._UIA_CONNECT_TIMEOUT_SECONDS,
        },
    )
    assert events[-1] == ("set_edit_text", "Dummy UIA test")


class _NoSideEffectController(ComputerController):
    def __init__(self):
        super().__init__()
        self.calls = []

    def screenshot(self):
        self.calls.append("screenshot")
        return "not allowed in this test"


def _capability(mode=ComputerExecutionMode.DRY_RUN, controller=None):
    controller = controller or _NoSideEffectController()
    gateway = ActionGateway(
        executor=ActionExecutor(controller=controller),
        window_oracle=SimpleNamespace(available=False),
    )
    return RealComputerCapability(gateway=gateway, mode=mode), controller


def _context(**overrides):
    values = {
        "task_id": "task-p1",
        "plan_id": "plan-p1",
        "step_id": 1,
        "attempt_id": "attempt-p1",
        "capability_id": "real_computer",
        "action_id": "screenshot",
    }
    values.update(overrides)
    return ComputerActionContext(**values)


def test_registerable_capability_exposes_narrow_action_contract():
    capability, _ = _capability()
    metadata = capability.capability_metadata()
    assert metadata["supported_actions"] == (
        "open_application", "focus_application", "type_text",
        "press_key", "hotkey", "click", "screenshot",
    )
    assert metadata["action_contracts"]["open_application"]["retry_safety"] == (
        "non_idempotent"
    )
    assert metadata["action_contracts"]["screenshot"]["retry_safety"] == (
        "idempotent"
    )


def test_dry_run_validates_without_side_effect():
    capability, controller = _capability()
    result = capability.execute_action(
        {"action": "screenshot"},
        context=_context(),
    )
    assert result["success"] is True
    assert result["status"] == "dry_run"
    assert controller.calls == []


def test_missing_identity_fails_closed():
    capability, _ = _capability()
    try:
        capability.execute_action({"action": "screenshot"}, context=_context(attempt_id=""))
    except ComputerCapabilityError:
        pass
    else:
        raise AssertionError("missing attempt identity must fail closed")


def test_unsupported_and_arbitrary_actions_fail_before_adapter():
    capability, controller = _capability()
    for action in (
        {"action": "shell", "command": "dir"},
        {"action": "launch_executable", "path": "anything.exe"},
        {"action": "write_file", "path": "outside.txt", "text": "x"},
    ):
        result = capability.execute_action(action, context=_context(action_id="bad"))
        assert result["success"] is False
        assert result["status"] == "validation_failed"
    assert controller.calls == []


def test_real_mode_requires_existing_explicit_opt_in(monkeypatch):
    capability, controller = _capability(ComputerExecutionMode.REAL_CONTROLLED)
    monkeypatch.setattr(capability_module, "real_session_enabled", lambda: False)
    result = capability.execute_action({"action": "screenshot"}, context=_context())
    assert result["status"] == "real_session_disabled"
    assert controller.calls == []


def test_real_mode_reaches_gateway_only_after_opt_in(monkeypatch):
    controller = _NoSideEffectController()
    capability, _ = _capability(ComputerExecutionMode.REAL_CONTROLLED, controller)
    monkeypatch.setattr(capability_module, "real_session_enabled", lambda: True)
    result = capability.execute_action({"action": "screenshot"}, context=_context())
    assert result["success"] is True
    assert controller.calls == ["screenshot"]


def test_json_runtime_adapter_requires_structured_data_and_identity():
    capability, _ = _capability()
    payload = json.dumps({"action": "screenshot"})
    result = capability.run(
        payload,
        task_id="task-p1",
        plan_id="plan-p1",
        step_id=1,
        attempt_id="attempt-p1",
        action_id="screenshot",
    )
    assert result["success"] is True
    try:
        capability.run("open notepad", task_id="task-p1", plan_id="plan-p1",
                       step_id=1, attempt_id="attempt-p1", action_id="open_application")
    except ComputerCapabilityError:
        pass
    else:
        raise AssertionError("unstructured capability input must fail closed")


def test_owned_launch_claims_exact_pid_returned_by_popen_without_starting_process(
    monkeypatch,
):
    class Process:
        pid = 4242

    class Manager(ProcessManager):
        def snapshot(self, pid):
            return 10.0 if pid == 5000 else None

        def terminate(self, _pid):
            return False

    popen_calls = []

    def fake_popen(arguments, *, shell):
        popen_calls.append((arguments, shell))
        return Process()

    monkeypatch.setattr(computer_control_module.shutil, "which", lambda _name: "notepad.exe")
    monkeypatch.setattr(computer_control_module.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(computer_control_module.os, "name", "nt")
    monkeypatch.setattr(
        ComputerController, "_activate_packaged_notepad",
        staticmethod(lambda: (4242, 9.0)),
    )
    monkeypatch.setattr(
        ComputerController, "_enumerate_packaged_windows",
        staticmethod(lambda _app_id: {100: 1001}),
    )
    monkeypatch.setattr(
        ComputerController, "_find_new_packaged_window",
        classmethod(lambda _cls, *_args: (200, 5000)),
    )
    monkeypatch.setattr(
        ComputerController, "_process_created_at",
        staticmethod(lambda pid: 10.0 if pid == 5000 else None),
    )
    monkeypatch.setattr(capability_module, "real_session_enabled", lambda: True)
    ownership = OwnedResourceRegistry(Manager())
    controller = ComputerController()
    gateway = ActionGateway(
        executor=ActionExecutor(controller=controller),
        window_oracle=SimpleNamespace(available=False),
    )
    capability = RealComputerCapability(
        gateway=gateway,
        mode=ComputerExecutionMode.REAL_CONTROLLED,
        ownership=ownership,
        screen_observation_enabled=True,
    )

    result = capability.execute_action(
        {"action": "open_application", "application": "notepad"},
        context=_context(action_id="open_application"),
    )

    assert result["success"] is True
    assert popen_calls == []
    assert controller.last_launched_at == 9.0
    assert controller.last_launched_process_id == 5000
    assert controller.last_launched_window_handle == 200
    assert result["resource_id"] == "process-task-p1-5000"
    assert result["result"]["application"] == "notepad"
    assert result["result"]["application_identity_observed"] is True
    assert result["result"]["hwnd"] == 200
    record = ownership.get_resource(result["resource_id"])
    assert record.metadata["pid"] == 5000
    assert record.metadata["created_at"] == 10.0
    assert record.metadata["window_handle"] == 200
    assert ownership.process_identity_status(record.resource_id, 5000) == "valid"


def test_degraded_screen_observation_preserves_confirmed_notepad_identity(monkeypatch):
    controller = SimpleNamespace(
        last_launched_application="notepad",
        last_launched_process_id=5000,
        last_launched_window_handle=200,
        read_uia_text_state=lambda _hwnd: (_ for _ in ()).throw(
            TimeoutError("UIA timed out")
        ),
    )
    observer = ScreenObserver(controller=controller)
    monkeypatch.setattr(observer, "get_screen_dimensions", lambda: (100, 100))
    monkeypatch.setattr(
        observer,
        "get_active_window",
        lambda: ActiveWindow("Untitled - Notepad", None, 5000, 200),
    )

    observation = observer.observe(capture_screenshot=False)

    assert observation.status is ObservationStatus.PARTIAL
    assert observation.application_identity_observed is True
    assert observation.application == "notepad"
    assert observation.window_handle == 200


def test_screen_observation_exposes_uia_text_as_visible_text(monkeypatch):
    controller = SimpleNamespace(
        last_launched_application="notepad",
        last_launched_process_id=5000,
        last_launched_window_handle=200,
        read_uia_text_state=lambda _hwnd: (
            "JARVIS UIA smoke test",
            False,
        ),
    )
    observer = ScreenObserver(controller=controller)
    monkeypatch.setattr(observer, "get_screen_dimensions", lambda: (100, 100))
    monkeypatch.setattr(
        observer,
        "get_active_window",
        lambda: ActiveWindow("Untitled - Notepad", None, 5000, 200),
    )

    observation = observer.observe(capture_screenshot=False)

    assert observation.visible_text == "JARVIS UIA smoke test"
    assert observation.window_text == observation.visible_text
    assert observation.uia_text_state == observation.visible_text


def test_read_uia_text_state_uses_value_pattern_when_window_text_is_empty(
    monkeypatch,
):
    class Control:
        def window_text(self):
            return ""

        def get_value(self):
            return "JARVIS UIA smoke test"

    class Window:
        def descendants(self):
            return [Control()]

    class FakeApplication:
        def __init__(self, backend):
            assert backend == "uia"

        def connect(self, *, handle, timeout):
            assert handle == 200
            assert timeout > 0
            return self

        def window(self, *, handle):
            assert handle == 200
            return Window()

    monkeypatch.setattr(computer_control_module.os, "name", "nt")
    monkeypatch.setattr(computer_control_module, "Application", FakeApplication)

    text, partial = ComputerController().read_uia_text_state(200)

    assert text == "JARVIS UIA smoke test"
    assert partial is False


def test_executor_fallback_attaches_confirmed_application_metadata(monkeypatch):
    class TargetController:
        last_launched_application = None
        last_launched_process_id = None
        last_launched_window_handle = None

        def open_application(self, application):
            self.last_launched_application = application
            self.last_launched_process_id = 5000
            self.last_launched_window_handle = 200
            return f"Successfully launched {application}."

        def type_text(self, _text):
            return None

    class FailingObserver:
        def __init__(self, controller=None):
            self.controller = controller

        def observe(self, **_kwargs):
            raise TimeoutError("UIA timed out")

    monkeypatch.setattr(
        computer_actions_module, "ScreenObserver", FailingObserver,
    )
    controller = TargetController()
    executor = ActionExecutor(controller=controller)
    memory = WorkingMemory()
    gateway = ActionGateway(
        policy=ExecutionPolicy(enabled=True),
        executor=executor,
        working_memory=memory,
    )
    observation_context = {
        "task_id": "task-observation",
        "plan_id": "plan-observation",
        "step_id": 1,
        "attempt_id": "attempt-observation",
        "resource_id": "resource-observation",
        "mode": "real_controlled",
        "confirmation_granted": True,
        "confirmation_id": "confirmation-observation",
    }
    open_outcome = gateway.execute(
        ComputerAction("open_application", {"application": "notepad"}),
        observation_context,
    )
    type_outcome = gateway.execute(
        ComputerAction("type_text", {"text": "test"}),
        observation_context,
    )
    assert open_outcome.success is True
    assert type_outcome.success is True
    opened_result = open_outcome.result
    assert opened_result["delivery_confirmed"] is True
    assert opened_result.get("text_typed_observed", False) is False
    assert opened_result["observation"].delivery_confirmed is True
    assert opened_result["observation"].text_typed_observed is False
    assert type_outcome.result["input_delivery_confirmed"] is True
    assert type_outcome.result["text_typed_observed"] is True
    assert type_outcome.result["delivery_confirmed"] is True
    opened = open_outcome.result
    typed = type_outcome.result
    for evidence_key in ("result", "evidence"):
        assert typed[evidence_key]["text_typed_observed"] is True
        assert typed[evidence_key]["delivery_confirmed"] is True
        assert typed[evidence_key]["application_identity_observed"] is True
        assert typed[evidence_key]["active_process_id"] == 5000
    registered_observation = memory.get_observation_for_step(
        1,
        task_id="task-observation",
        attempt_id="attempt-observation",
        plan_id="plan-observation",
    )
    assert registered_observation is typed["observation"]
    assert registered_observation.task_id == "task-observation"
    assert registered_observation.plan_id == "plan-observation"
    assert registered_observation.step_id == 1
    assert registered_observation.attempt_id == "attempt-observation"

    for result in (opened, typed):
        assert result["success"] is True
        assert result["application"] == "notepad"
        assert result["application_identity_observed"] is True
        assert result["hwnd"] == 200
        assert result["observation"].observation_status == "degraded"
        assert result["observation"].application_identity_observed is True
        assert result["observation"].freshness == "current"
        assert result["observation"].observed_at == result["observation"].timestamp
        assert UUID(result["observation_id"]).version == 4
        assert result["observation"].task_id == "task-observation"
        assert result["observation"].plan_id == "plan-observation"
        assert result["observation"].attempt_id == "attempt-observation"
    assert typed["observation"].text_typed_observed is True
    assert typed["observation"].delivery_confirmed is True
    assert typed["observation"].application_identity_observed is True

    step = CapabilityPlanStep(
        1,
        "computer",
        "Open Notepad.",
        action="open_application",
        attempt_id="attempt-observation",
    )
    canonical_observation = ComputerObserver().observe(
        step,
        opened,
        task_id="task-observation",
        plan_id="plan-observation",
    )
    memory.record_evidence_metadata(
        canonical_observation,
        SimpleNamespace(status="unknown", passed=None, evidence={}),
    )
    metadata = memory.get_evidence_metadata()["1"]
    assert canonical_observation.freshness is EvidenceFreshness.CURRENT
    assert metadata["observation_status"] == "degraded"
    assert metadata["observation_id"] == typed["observation_id"]
    assert metadata["observation_id"]
    assert metadata["freshness"] == "current"
    assert metadata["observed_at"] == typed["observed_at"]

    typing_step = CapabilityPlanStep(
        1,
        "computer",
        "Open Notepad and type text.",
        action="type_text",
        attempt_id="attempt-observation",
    )
    typing_observation = ComputerObserver().observe(
        typing_step,
        typed,
        task_id="task-observation",
        plan_id="plan-observation",
    )
    typing_verification = ComputerVerifier().verify(
        typing_step,
        typed,
        typing_observation,
        task_id="task-observation",
        plan_id="plan-observation",
        attempt_id="attempt-observation",
    )
    memory.record_evidence_metadata(typing_observation, typing_verification)
    metadata = memory.get_evidence_metadata()["1"]
    assert typing_observation.data["text_typed_observed"] is True
    assert typing_observation.data["delivery_confirmed"] is True
    assert typing_verification.status == "verified"
    assert typing_verification.passed is True
    assert metadata["text_typed_observed"] is True
    assert metadata["delivery_confirmed"] is True
    assert metadata["application_identity_observed"] is True
    assert metadata["active_process_id"] == 5000


def test_typing_receipt_uses_verified_target_hwnd_when_foreground_differs(
    monkeypatch,
):
    class TargetController:
        last_launched_application = "notepad"
        last_launched_process_id = 5000
        last_launched_window_handle = 200

        def type_text(self, _text):
            return None

    class ForegroundObserver:
        def __init__(self, controller=None):
            self.controller = controller

        def observe(self, **context):
            timestamp = datetime.now(timezone.utc).isoformat()
            return ScreenObservation(
                timestamp=timestamp,
                screenshot_path=None,
                screen_width=1000,
                screen_height=800,
                active_window_title="Chrome",
                active_application="chrome.exe",
                status=ObservationStatus.SUCCESS,
                observation_id=str(uuid4()),
                task_id=context.get("task_id"),
                plan_id=context.get("plan_id"),
                step_id=context.get("step_id"),
                attempt_id=context.get("attempt_id"),
                active_process_id=6000,
                application_identity_observed=False,
                window_handle=300,
                application="chrome",
                freshness="stale",
                observed_at=timestamp,
            )

    monkeypatch.setattr(
        computer_actions_module, "ScreenObserver", ForegroundObserver,
    )
    direct_result = ActionExecutor(controller=TargetController()).execute(
        ComputerAction("type_text", {"text": "test"}),
        {
            "task_id": "task-target-hwnd",
            "plan_id": "plan-target-hwnd",
            "step_id": 1,
            "attempt_id": "attempt-target-hwnd",
        },
    )
    assert direct_result["freshness"] == "stale"
    assert direct_result["text_typed_observed"] is True
    assert direct_result["delivery_confirmed"] is True

    gateway = ActionGateway(
        policy=ExecutionPolicy(enabled=True),
        executor=ActionExecutor(controller=TargetController()),
    )
    result = gateway.execute(
        ComputerAction("type_text", {"text": "test"}),
        {
            "task_id": "task-target-hwnd",
            "plan_id": "plan-target-hwnd",
            "step_id": 1,
            "attempt_id": "attempt-target-hwnd",
            "mode": "real_controlled",
            "confirmation_granted": True,
            "confirmation_id": "confirmation-target-hwnd",
        },
    )

    assert result.success is True
    assert result.result["hwnd"] == 200
    assert result.result["freshness"] == "stale"
    assert result.result["observation"].window_handle == 200
    assert result.result["observation"].active_process_id == 5000
    assert result.result["text_typed_observed"] is True
    assert result.result["delivery_confirmed"] is True
    assert result.result["observation"].text_typed_observed is True
    assert result.result["observation"].delivery_confirmed is True


def test_memory_observation_lookup_falls_back_to_latest_task_step():
    memory = WorkingMemory()
    timestamp = datetime.now(timezone.utc).isoformat()
    screen_observation = ScreenObservation(
        timestamp=timestamp,
        screenshot_path=None,
        screen_width=None,
        screen_height=None,
        active_window_title="Untitled - Notepad",
        active_application="notepad.exe",
        status=ObservationStatus.PARTIAL,
        observation_id="latest-screen-observation",
        task_id="task-lookup",
        plan_id="plan-current",
        step_id=2,
        attempt_id="attempt-from-action",
        application_identity_observed=True,
        window_handle=200,
        application="notepad",
        freshness="current",
        observed_at=timestamp,
    )
    memory.record_observation(screen_observation)

    matched = memory.get_observation_for_step(
        2,
        task_id="task-lookup",
        plan_id="plan-current",
        attempt_id="attempt-from-replanned-runtime",
    )

    assert matched is screen_observation
    verification = SimpleNamespace(status="unknown", passed=None, evidence={})
    canonical = SimpleNamespace(
        task_id="task-lookup",
        plan_id="plan-current",
        step_id=2,
        capability_id="computer",
        status="missing",
        freshness=EvidenceFreshness.CURRENT,
        evidence_id="",
        observation_id="",
        observed_at=None,
        attempt_id="attempt-from-replanned-runtime",
        data={},
    )
    memory.record_evidence_metadata(canonical, verification)

    metadata = memory.get_evidence_metadata()["2"]
    assert metadata["observation_id"] == "latest-screen-observation"
    assert metadata["observation_status"] == "degraded"
    assert metadata["freshness"] == "current"
    assert metadata["application_identity_observed"] is True


def test_memory_preserves_delivery_receipt_when_screen_observation_is_false():
    memory = WorkingMemory()
    timestamp = datetime.now(timezone.utc).isoformat()
    memory.update_observation(ScreenObservation(
        timestamp=timestamp,
        screenshot_path=None,
        screen_width=1000,
        screen_height=800,
        active_window_title="Notepad",
        active_application="notepad.exe",
        status=ObservationStatus.SUCCESS,
        observation_id=str(uuid4()),
        task_id="task-receipt-merge",
        plan_id="plan-receipt-merge",
        step_id=1,
        attempt_id="attempt-receipt-merge",
        application="notepad",
        application_identity_observed=True,
        window_handle=200,
        freshness="current",
        observed_at=timestamp,
    ))
    observation = CapabilityObservation(
        observation_id=str(uuid4()),
        task_id="task-receipt-merge",
        plan_id="plan-receipt-merge",
        status="succeeded",
        summary="Action receipt was confirmed.",
        data={
            "observation_id": str(uuid4()),
            "observed_at": timestamp,
            "observation_status": "ok",
            "freshness": "current",
            "application": "notepad",
            "application_identity_observed": True,
            "hwnd": 200,
            "active_process_id": 5000,
            "text_typed_observed": False,
            "delivery_confirmed": False,
            "action_result": {
                "text_typed_observed": True,
                "delivery_confirmed": True,
            },
        },
        step_id=1,
        capability_id="computer",
        observed_at=timestamp,
        attempt_id="attempt-receipt-merge",
    )
    memory.record_evidence_metadata(
        observation,
        SimpleNamespace(status="verified", passed=True, evidence={}),
    )

    metadata = memory.get_evidence_metadata()["1"]
    assert metadata["text_typed_observed"] is True
    assert metadata["delivery_confirmed"] is True

    screen_receipt = ScreenObservation(
        timestamp=timestamp,
        screenshot_path=None,
        screen_width=1000,
        screen_height=800,
        active_window_title="Notepad",
        active_application="notepad.exe",
        status=ObservationStatus.SUCCESS,
        observation_id=str(uuid4()),
        task_id="task-screen-receipt",
        plan_id="plan-screen-receipt",
        step_id=2,
        attempt_id="attempt-screen-receipt",
        application="notepad",
        application_identity_observed=True,
        window_handle=200,
        active_process_id=5000,
        freshness="current",
        observed_at=timestamp,
        delivery_confirmed=True,
    )
    memory.update_observation(screen_receipt)
    screen_canonical = CapabilityObservation(
        observation_id=str(uuid4()),
        task_id="task-screen-receipt",
        plan_id="plan-screen-receipt",
        status="succeeded",
        summary="Screen delivery receipt was confirmed.",
        data={
            "observation_status": "ok",
            "freshness": "current",
            "application": "notepad",
            "application_identity_observed": True,
            "hwnd": 200,
            "active_process_id": 5000,
            "text_typed_observed": False,
            "delivery_confirmed": False,
        },
        step_id=2,
        capability_id="computer",
        observed_at=timestamp,
        attempt_id="attempt-screen-receipt",
    )
    memory.record_evidence_metadata(
        screen_canonical,
        SimpleNamespace(status="verified", passed=True, evidence={}),
    )

    metadata = memory.get_evidence_metadata()["2"]
    assert metadata["text_typed_observed"] is False
    assert metadata["delivery_confirmed"] is True

    memory.record_evidence_metadata(
        screen_canonical,
        SimpleNamespace(status="unknown", passed=None, evidence={}),
    )
    metadata = memory.get_evidence_metadata()["2"]
    assert metadata["text_typed_observed"] is False
    assert metadata["delivery_confirmed"] is True

    memory.record_observation(replace(
        screen_receipt,
        observation_id=str(uuid4()),
        delivery_confirmed=False,
        text_typed_observed=False,
    ))
    metadata = memory.get_evidence_metadata()["2"]
    assert metadata["text_typed_observed"] is False
    assert metadata["delivery_confirmed"] is True

    memory.record_observation(replace(
        screen_receipt,
        observation_id=str(uuid4()),
        window_handle=201,
        delivery_confirmed=False,
        text_typed_observed=False,
    ))
    metadata = memory.get_evidence_metadata()["2"]
    assert metadata["text_typed_observed"] is False
    assert metadata["delivery_confirmed"] is True

    memory.record_observation(replace(
        screen_receipt,
        observation_id=str(uuid4()),
        window_handle=201,
        active_process_id=5001,
        delivery_confirmed=False,
        text_typed_observed=False,
    ))
    metadata = memory.get_evidence_metadata()["2"]
    assert metadata["text_typed_observed"] is False
    assert metadata["delivery_confirmed"] is False


def test_memory_preserves_receipts_across_replans_only_for_same_window_identity():
    memory = WorkingMemory()
    verification = SimpleNamespace(status="verified", passed=True, evidence={})

    def observation(
        *, plan_id, attempt_id, hwnd, text_receipt, delivery_receipt,
        process_id=5000,
    ):
        return CapabilityObservation(
            observation_id=str(uuid4()),
            task_id="task-replanned-receipt",
            plan_id=plan_id,
            status="succeeded",
            summary="Post-action evidence.",
            data={
                "observation_id": str(uuid4()),
                "observed_at": datetime.now(timezone.utc).isoformat(),
                "observation_status": "ok",
                "freshness": "current",
                "application": "notepad",
                "application_identity_observed": True,
                "hwnd": hwnd,
                "active_process_id": process_id,
                "text_typed_observed": text_receipt,
                "delivery_confirmed": delivery_receipt,
            },
            step_id=1,
            capability_id="computer",
            observed_at=datetime.now(timezone.utc).isoformat(),
            attempt_id=attempt_id,
        )

    memory.record_evidence_metadata(
        observation(
            plan_id="plan-1",
            attempt_id="attempt-1",
            hwnd=200,
            text_receipt=True,
            delivery_receipt=True,
        ),
        verification,
    )
    memory.record_evidence_metadata(
        observation(
            plan_id="plan-2",
            attempt_id="attempt-2",
            hwnd=200,
            text_receipt=False,
            delivery_receipt=False,
        ),
        verification,
    )

    metadata = memory.get_evidence_metadata()["1"]
    assert metadata["plan_id"] == "plan-2"
    assert metadata["attempt_id"] == "attempt-2"
    assert metadata["text_typed_observed"] is True
    assert metadata["delivery_confirmed"] is True

    memory.record_evidence_metadata(
        observation(
            plan_id="plan-3",
            attempt_id="attempt-3",
            hwnd=201,
            text_receipt=False,
            delivery_receipt=False,
            process_id=5001,
        ),
        verification,
    )
    metadata = memory.get_evidence_metadata()["1"]
    assert metadata["hwnd"] == 201
    assert metadata["text_typed_observed"] is False
    assert metadata["delivery_confirmed"] is False


def test_memory_keeps_confirmed_identity_when_same_attempt_observation_degrades():
    memory = WorkingMemory()
    confirmed = SimpleNamespace(
        task_id="task-1",
        plan_id="plan-1",
        step_id=1,
        capability_id="computer",
        status="succeeded",
        freshness=EvidenceFreshness.CURRENT,
        evidence_id="evidence-1",
        observation_id="observation-1",
        observed_at="2026-10-24T10:00:00+00:00",
        attempt_id="attempt-1",
        data={
            "application": "notepad",
            "application_identity_observed": True,
            "hwnd": 200,
        },
    )
    verification = SimpleNamespace(status="verified", passed=True, evidence={})
    degraded = SimpleNamespace(
        **{
            **confirmed.__dict__,
            "status": "partial",
            "evidence_id": "evidence-2",
            "observation_id": "observation-2",
            "data": {"application_identity_observed": False},
        }
    )
    stale = SimpleNamespace(
        **{
            **confirmed.__dict__,
            "status": "stale",
            "freshness": EvidenceFreshness.STALE,
            "evidence_id": "",
            "observation_id": "",
            "data": {
                "freshness": "stale",
                "observation_status": "stale",
                "observation_id": "",
            },
        }
    )

    memory.record_evidence_metadata(stale, verification)
    memory.record_evidence_metadata(confirmed, verification)
    memory.record_evidence_metadata(degraded, verification)

    metadata = memory.get_evidence_metadata()["1"]
    assert metadata["application_identity_observed"] is True
    assert metadata["application"] == "notepad"
    assert metadata["hwnd"] == 200
    assert metadata["evidence_id"] == "evidence-2"


def test_current_notepad_identity_verifies_open_application_step():
    timestamp = datetime.now(timezone.utc).isoformat()
    step = CapabilityPlanStep(
        1,
        "computer",
        "Open Notepad.",
        action="open_application",
        attempt_id="attempt-1",
    )
    result = SimpleNamespace(
        success=True,
        value=SimpleNamespace(
            state=SimpleNamespace(plan_id="plan-1"),
            observations=(
                ScreenObservation(
                    timestamp=timestamp,
                    screenshot_path=None,
                    screen_width=None,
                    screen_height=None,
                    active_window_title=None,
                    active_application=None,
                    status=ObservationStatus.PARTIAL,
                    observation_id="observation-1",
                    task_id="task-1",
                    plan_id="plan-1",
                    step_id=1,
                    attempt_id="attempt-1",
                    active_process_id=5000,
                    application_identity_observed=True,
                    window_handle=200,
                    application="notepad",
                ),
            ),
            action_results=(
                {
                    "action": "open_application",
                    "success": True,
                    "step_id": 1,
                    "attempt_id": "attempt-1",
                },
            ),
        ),
    )
    observation = ComputerObserver().observe(
        step, result, task_id="task-1", plan_id="plan-1",
    )

    verification = ComputerVerifier().verify(
        step,
        result,
        observation,
        task_id="task-1",
        plan_id="plan-1",
        attempt_id="attempt-1",
    )

    assert verification.status == "verified"
    assert verification.passed is True


@pytest.mark.parametrize(
    "evidence",
    [
        {"observation_status": "ok"},
        {"application_identity_observed": True},
        {"active_process_id": 5000},
        {"delivery_confirmed": True},
    ],
)
def test_current_computer_identity_verifies_without_text_or_delivery_receipts(
    evidence,
):
    step = CapabilityPlanStep(
        1,
        "computer",
        'Open Notepad and type "JARVIS smoke test".',
        action="type_text",
    )
    observation = CapabilityObservation(
        task_id="task-identity-only",
        plan_id="plan-identity-only",
        status="succeeded",
        summary="Current application identity was observed.",
        data=evidence,
        step_id=1,
        capability_id="computer",
        freshness=EvidenceFreshness.CURRENT,
    )

    verification = ComputerVerifier().verify(
        step,
        {"success": True},
        observation,
        task_id="task-identity-only",
        plan_id="plan-identity-only",
    )

    assert verification.status == "verified"
    assert verification.passed is True
    assert verification.evidence["exact_text_verified"] is None


def test_process_identity_without_hwnd_verifies_current_focus_action():
    step = CapabilityPlanStep(
        1,
        "computer",
        "Focus Notepad.",
        action="focus_application",
    )
    observation = CapabilityObservation(
        task_id="task-process-only",
        plan_id="plan-process-only",
        status="succeeded",
        summary="Current process identity was observed.",
        data={
            "active_process_id": 5000,
            "application_identity_observed": True,
        },
        step_id=1,
        capability_id="computer",
        freshness=EvidenceFreshness.CURRENT,
    )

    verification = ComputerVerifier().verify(
        step,
        {"success": True},
        observation,
        task_id="task-process-only",
        plan_id="plan-process-only",
    )

    assert verification.status == "verified"
    assert verification.passed is True


def test_typing_receipt_uses_matching_process_when_screen_hwnd_differs():
    timestamp = datetime.now(timezone.utc).isoformat()
    screen = ScreenObservation(
        timestamp=timestamp,
        screenshot_path=None,
        screen_width=1000,
        screen_height=800,
        active_window_title="Untitled - Notepad",
        active_application="notepad.exe",
        status=ObservationStatus.SUCCESS,
        observation_id=str(uuid4()),
        task_id="task-child-hwnd",
        plan_id="plan-child-hwnd",
        step_id=1,
        attempt_id="attempt-child-hwnd",
        active_process_id=5000,
        application_identity_observed=True,
        window_handle=200,
        application="notepad",
        freshness="current",
        observed_at=timestamp,
    )
    action_result = {
        "action": "type_text",
        "success": True,
        "task_id": "task-child-hwnd",
        "plan_id": "plan-child-hwnd",
        "step_id": 1,
        "attempt_id": "attempt-child-hwnd",
        "application": "notepad",
        "application_identity_observed": True,
        "active_process_id": 5000,
        "hwnd": 300,
        "delivery_confirmed": True,
        "text_typed_observed": True,
        "observation": screen,
    }
    result = SimpleNamespace(
        success=True,
        value=SimpleNamespace(
            state=SimpleNamespace(plan_id="plan-child-hwnd"),
            observations=(screen,),
            action_results=(action_result,),
        ),
    )
    step = CapabilityPlanStep(
        1,
        "computer",
        'Open Notepad and type "receipt marker".',
        action="type_text",
        attempt_id="attempt-child-hwnd",
    )

    observation = ComputerObserver().observe(
        step, result, task_id="task-child-hwnd", plan_id="plan-child-hwnd",
    )
    verification = ComputerVerifier().verify(
        step,
        result,
        observation,
        task_id="task-child-hwnd",
        plan_id="plan-child-hwnd",
        attempt_id="attempt-child-hwnd",
    )

    assert observation.data["delivery_confirmed"] is True
    assert observation.data["text_typed_observed"] is True
    assert verification.status == "verified"
    assert verification.passed is True


def test_typing_receipt_rejects_different_process_even_when_hwnd_matches():
    timestamp = datetime.now(timezone.utc).isoformat()
    screen = ScreenObservation(
        timestamp=timestamp,
        screenshot_path=None,
        screen_width=1000,
        screen_height=800,
        active_window_title="Untitled - Notepad",
        active_application="notepad.exe",
        status=ObservationStatus.SUCCESS,
        observation_id=str(uuid4()),
        task_id="task-different-pid",
        plan_id="plan-different-pid",
        step_id=1,
        attempt_id="attempt-different-pid",
        active_process_id=5001,
        application_identity_observed=True,
        window_handle=200,
        application="notepad",
        freshness="current",
        observed_at=timestamp,
    )
    action_result = {
        "action": "type_text",
        "success": True,
        "task_id": "task-different-pid",
        "plan_id": "plan-different-pid",
        "step_id": 1,
        "attempt_id": "attempt-different-pid",
        "application": "notepad",
        "application_identity_observed": True,
        "active_process_id": 5000,
        "hwnd": 200,
        "delivery_confirmed": True,
        "text_typed_observed": True,
        "observation": screen,
    }
    result = SimpleNamespace(
        success=True,
        value=SimpleNamespace(
            state=SimpleNamespace(plan_id="plan-different-pid"),
            observations=(screen,),
            action_results=(action_result,),
        ),
    )
    step = CapabilityPlanStep(
        1,
        "computer",
        'Open Notepad and type "receipt marker".',
        action="type_text",
        attempt_id="attempt-different-pid",
    )

    observation = ComputerObserver().observe(
        step, result, task_id="task-different-pid", plan_id="plan-different-pid",
    )

    assert observation.data["delivery_confirmed"] is False
    assert observation.data["text_typed_observed"] is False


def test_stale_computer_identity_does_not_verify_action():
    step = CapabilityPlanStep(
        1,
        "computer",
        "Open Notepad.",
        action="open_application",
    )
    observation = CapabilityObservation(
        task_id="task-stale-identity",
        plan_id="plan-stale-identity",
        status="succeeded",
        summary="Stale application identity.",
        data={"application_identity_observed": True},
        step_id=1,
        capability_id="computer",
        freshness=EvidenceFreshness.STALE,
    )

    verification = ComputerVerifier().verify(
        step,
        {"success": True},
        observation,
        task_id="task-stale-identity",
        plan_id="plan-stale-identity",
    )

    assert verification.passed is not True


def test_packaged_notepad_activation_can_target_existing_window_without_owning_it(
    monkeypatch,
):
    class Process:
        pid = 4242

    class Manager(ProcessManager):
        def snapshot(self, pid):
            return 8.0 if pid == 4242 else None

        def terminate(self, _pid):
            return False

    monkeypatch.setattr(computer_control_module.shutil, "which", lambda _name: "notepad.exe")
    monkeypatch.setattr(computer_control_module.os, "name", "nt")
    monkeypatch.setattr(
        ComputerController, "_activate_packaged_notepad",
        staticmethod(lambda: (4242, 9.0)),
    )
    monkeypatch.setattr(
        ComputerController, "_enumerate_packaged_windows",
        staticmethod(lambda _app_id: {100: 4242}),
    )
    monkeypatch.setattr(
        ComputerController, "_find_new_packaged_window",
        classmethod(lambda _cls, *_args: None),
    )
    monkeypatch.setattr(capability_module, "real_session_enabled", lambda: True)
    ownership = OwnedResourceRegistry(Manager())
    controller = ComputerController()
    capability = RealComputerCapability(
        gateway=ActionGateway(
            executor=ActionExecutor(controller=controller),
            window_oracle=SimpleNamespace(available=False),
        ),
        mode=ComputerExecutionMode.REAL_CONTROLLED,
        ownership=ownership,
        screen_observation_enabled=True,
    )

    result = capability.execute_action(
        {"action": "open_application", "application": "notepad"},
        context=_context(action_id="open_application"),
    )

    assert result["success"] is True
    assert controller.last_launched_process_id == 4242
    assert controller.last_launched_window_handle == 100
    assert ownership.resource_records == ()


def test_packaged_notepad_uses_uia_window_when_activation_pid_is_container(
    monkeypatch,
):
    settle_delays = []
    class UiaWindow:
        handle = 300

        @staticmethod
        def process_id():
            return 5000

        @staticmethod
        def window_text():
            return "Untitled - Notepad"

    class UiaApplication:
        def __init__(self, *, backend):
            assert backend == "uia"

        def connect(self, *, title_re, timeout):
            assert title_re == r".*Notepad"
            assert timeout == 5
            return self

        @staticmethod
        def top_window():
            return UiaWindow()

    monkeypatch.setattr(computer_control_module.shutil, "which", lambda _name: "notepad.exe")
    monkeypatch.setattr(computer_control_module.os, "name", "nt")
    monkeypatch.setattr(
        ComputerController,
        "_activate_packaged_notepad",
        staticmethod(lambda: (9000, 9.0)),
    )
    monkeypatch.setattr(
        ComputerController,
        "_enumerate_packaged_windows",
        staticmethod(lambda _app_id: {100: 5000, 200: 5000}),
    )
    monkeypatch.setattr(
        ComputerController,
        "_find_new_packaged_window",
        classmethod(lambda _cls, *_args: None),
    )
    monkeypatch.setattr(
        ComputerController,
        "_process_created_at",
        staticmethod(lambda _pid: 8.0),
    )
    monkeypatch.setattr(computer_control_module, "Application", UiaApplication)
    monkeypatch.setattr(
        computer_control_module,
        "_wait_action_abortable",
        lambda seconds: settle_delays.append(seconds),
    )

    controller = ComputerController()
    assert controller.open_application("notepad") == "Successfully launched notepad."
    assert controller.last_launched_process_id == 5000
    assert controller.last_launched_window_handle == 300
    assert controller.last_launched_process_created_at == 8.0
    assert settle_delays == [0.5]


def test_new_packaged_window_resolves_persistent_process_identity(monkeypatch):
    monkeypatch.setattr(
        ComputerController,
        "_enumerate_packaged_windows",
        staticmethod(lambda _app_id: {100: 1001, 200: 5000}),
    )
    monkeypatch.setattr(
        ComputerController,
        "_process_created_at",
        staticmethod(lambda pid: 10.0 if pid == 5000 else 4.0),
    )

    assert ComputerController._find_new_packaged_window(
        "Microsoft.WindowsNotepad_8wekyb3d8bbwe!App",
        {100: 1001},
        9.0,
    ) == (200, 5000)


def test_preexisting_unrelated_notepad_window_is_not_claimed(monkeypatch):
    clock_values = iter((0.0, 6.0))
    monkeypatch.setattr(
        ComputerController,
        "_enumerate_packaged_windows",
        staticmethod(lambda _app_id: {100: 5000}),
    )
    monkeypatch.setattr(
        ComputerController,
        "_process_created_at",
        staticmethod(lambda _pid: 8.0),
    )
    monkeypatch.setattr(
        computer_control_module.time,
        "monotonic",
        lambda: next(clock_values),
    )
    monkeypatch.setattr(
        computer_control_module.time,
        "sleep",
        lambda _seconds: None,
    )

    assert ComputerController._find_new_packaged_window(
        "Microsoft.WindowsNotepad_8wekyb3d8bbwe!App",
        {100: 5000},
        9.0,
    ) is None


def test_windows_enumeration_maps_package_window_to_authoritative_pid(monkeypatch):
    app_id = "Microsoft.WindowsNotepad_8wekyb3d8bbwe!App"

    class NativeFunction:
        def __init__(self, callback):
            self.callback = callback
            self.argtypes = None
            self.restype = None

        def __call__(self, *args):
            return self.callback(*args)

    class User32:
        IsWindowVisible = NativeFunction(lambda _hwnd: True)

        @staticmethod
        def _get_window_pid(hwnd, output):
            output._obj.value = {111: 900, 222: 901}[int(hwnd)]
            return 1

        GetWindowThreadProcessId = NativeFunction(_get_window_pid)

        @staticmethod
        def _enum_windows(callback, _lparam):
            callback(111, 0)
            callback(222, 0)
            return True

        EnumWindows = NativeFunction(_enum_windows)

    class Kernel32:
        OpenProcess = NativeFunction(lambda _access, _inherit, pid: pid)
        CloseHandle = NativeFunction(lambda _handle: True)

        @staticmethod
        def _get_app_id(handle, length, value):
            if value is None:
                length._obj.value = len(app_id) + 1
                return 122
            value.value = app_id if handle == 900 else "another.package!App"
            return 0

        GetApplicationUserModelId = NativeFunction(_get_app_id)

    monkeypatch.setattr(
        computer_control_module.os,
        "name",
        "nt",
    )
    monkeypatch.setattr(
        computer_control_module.ctypes,
        "WinDLL",
        lambda library, **_kwargs: {
            "user32": User32(),
            "kernel32": Kernel32(),
        }[library],
    )

    assert ComputerController._enumerate_packaged_windows(app_id) == {
        111: 900,
    }


def test_gateway_focuses_the_exact_owned_application_window():
    class Manager(ProcessManager):
        def snapshot(self, pid):
            return 10.0 if pid == 5000 else None

        def terminate(self, _pid):
            return True

    class FocusController:
        def __init__(self):
            self.focus = None

        def focus_application(self, application, **kwargs):
            self.focus = (application, kwargs)
            return "Successfully focused notepad."

    controller = FocusController()
    gateway = ActionGateway(executor=ActionExecutor(controller=controller))
    ownership = OwnedResourceRegistry(Manager())
    ownership.claim_launched_process(
        "owned-notepad",
        5000,
        application="notepad",
        task_id="task-p1",
        plan_id="plan-p1",
        step_id=1,
        attempt_id="attempt-1",
        launched_after=9.0,
        window_handle=200,
    )
    target = OwnedWindowFocusTarget(
        ownership, "owned-notepad", "task-p1", "plan-p1",
        200, 5000, 10.0,
    )

    result = gateway.execute(
        {"action": "focus_application", "application": "notepad"},
        {
            "task_id": "task-p1",
            "plan_id": "plan-p1",
            "application": "notepad",
            "focus_recovery": True,
        },
        owned_window_focus_target=target,
    )

    assert result.success is True
    assert result.result["delivery_confirmed"] is True
    assert result.result["text_typed_observed"] is False
    assert controller.focus == (
        "notepad",
        {
            "window_handle": 200,
            "process_id": 5000,
            "process_created_at": 10.0,
        },
    )


def test_cross_step_focus_target_uses_same_owned_resource_identity():
    class Manager(ProcessManager):
        def snapshot(self, pid):
            return 10.0 if pid == 5000 else None

        def terminate(self, _pid):
            return True

    ownership = OwnedResourceRegistry(Manager())
    resource = ownership.claim_launched_process(
        "task-p1-notepad",
        5000,
        application="notepad",
        task_id="task-p1",
        plan_id="plan-p1",
        step_id=1,
        attempt_id="attempt-1",
        launched_after=9.0,
        window_handle=200,
    )
    orchestrator = ComputerUseOrchestrator(
        real_computer_capability=SimpleNamespace(ownership=ownership),
    )
    orchestrator.state = ComputerUseState(
        "task-p1",
        "Open Notepad and type text.",
        plan_id="plan-p1",
        current_step=2,
        application_resource_id=resource.resource_id,
    )

    target = orchestrator._owned_window_focus_target()

    assert target == OwnedWindowFocusTarget(
        ownership, resource.resource_id, "task-p1", "plan-p1",
        200, 5000, 10.0,
    )
    assert ownership.owns_resource(
        resource.resource_id,
        task_id="task-p1",
        plan_id="plan-p1",
    )


def test_controller_rejects_pid_reuse_before_focusing(monkeypatch):
    controller = ComputerController()
    monkeypatch.setattr(computer_control_module.os, "name", "nt")
    monkeypatch.setattr(
        ComputerController,
        "_process_created_at",
        staticmethod(lambda _pid: 11.0),
    )
    monkeypatch.setattr(
        computer_control_module.ctypes,
        "WinDLL",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("Window APIs must not run for a reused PID.")
        ),
    )

    message = controller.focus_application(
        "notepad",
        window_handle=200,
        process_id=5000,
        process_created_at=10.0,
    )

    assert message.startswith("Unable to focus")
    assert controller.last_focus_failure == "PROCESS_IDENTITY_MISMATCH"


def test_native_charmap_launch_records_exact_pid_and_launch_time(monkeypatch):
    calls = []

    class Process:
        pid = 8642

    monkeypatch.setattr(
        computer_control_module.shutil, "which",
        lambda executable: (
            r"C:\Windows\System32\charmap.exe"
            if executable == "charmap.exe" else None
        ),
    )
    monkeypatch.setattr(
        computer_control_module.subprocess,
        "Popen",
        lambda args, shell: (calls.append((args, shell)) or Process()),
    )
    monkeypatch.setattr(computer_control_module.time, "time", lambda: 123.5)

    controller = ComputerController()
    result = controller.open_application("charmap")

    assert result == "Successfully launched charmap."
    assert calls == [
        ([r"C:\Windows\System32\charmap.exe"], False),
    ]
    assert controller.last_launched_process_id == 8642
    assert controller.last_launched_application == "charmap"
    assert controller.last_launched_at == 123.5
    assert controller.last_launched_window_handle is None


def test_packaged_notepad_activation_returns_exact_app_instance_pid(monkeypatch):
    activation_calls = []
    release_calls = []
    uninitialize_calls = []

    activate_type = ctypes.WINFUNCTYPE(
        ctypes.c_long,
        ctypes.c_void_p,
        ctypes.c_wchar_p,
        ctypes.c_wchar_p,
        ctypes.c_uint,
        ctypes.POINTER(ctypes.c_uint),
    )
    release_type = ctypes.WINFUNCTYPE(ctypes.c_ulong, ctypes.c_void_p)

    @activate_type
    def activate(_this, app_id, arguments, options, pid_out):
        activation_calls.append((app_id, arguments, options))
        pid_out[0] = 4321
        return 0

    @release_type
    def release(_this):
        release_calls.append(True)
        return 1

    vtable = (ctypes.c_void_p * 4)(
        None,
        None,
        ctypes.cast(release, ctypes.c_void_p).value,
        ctypes.cast(activate, ctypes.c_void_p).value,
    )
    vtable_pointer = ctypes.cast(vtable, ctypes.POINTER(ctypes.c_void_p))
    interface_pointer = ctypes.pointer(vtable_pointer)

    class NativeFunction:
        def __init__(self, callback):
            self.callback = callback
            self.argtypes = None
            self.restype = None

        def __call__(self, *args):
            return self.callback(*args)

    class Ole32:
        def __init__(self):
            self.CoInitializeEx = NativeFunction(lambda *_args: 0)
            self.CoUninitialize = NativeFunction(
                lambda: uninitialize_calls.append(True),
            )

            def create_instance(_clsid, _outer, _context, _iid, output):
                ctypes.cast(
                    output, ctypes.POINTER(ctypes.c_void_p),
                ).contents.value = ctypes.cast(
                    interface_pointer, ctypes.c_void_p,
                ).value
                return 0

            self.CoCreateInstance = NativeFunction(create_instance)

    monkeypatch.setattr(
        computer_control_module.ctypes,
        "WinDLL",
        lambda *_args, **_kwargs: Ole32(),
    )
    monkeypatch.setattr(computer_control_module.time, "time", lambda: 123.5)

    assert ComputerController._activate_packaged_notepad() == (4321, 123.5)
    assert activation_calls == [
        ("Microsoft.WindowsNotepad_8wekyb3d8bbwe!App", None, 0),
    ]
    assert release_calls == [True]
    assert uninitialize_calls == [True]

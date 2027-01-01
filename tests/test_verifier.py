from types import SimpleNamespace
from unittest.mock import Mock

import asyncio

from actions import computer_control as computer_control_action
from actions import browser_control as browser_control_action
from core.appidentity import Match
from core.action_gateway import ActionGateway
from core.verifier import ActionVerifier
from core import visual_assertion


def _snapshot(tree, *, snapshot_id="s1"):
    return {
        "ok": True,
        "data": {"snapshot_id": snapshot_id, "tree": tree},
    }


def test_ui_verifier_requires_visual_assertion_after_accessibility_match(monkeypatch):
    visual_check = Mock(return_value=True)
    monkeypatch.setattr("core.verifier.verify_screen_state", visual_check)
    monkeypatch.setattr("core.appidentity.running", lambda _app: [])
    verifier = ActionVerifier(snapshotter=lambda app: _snapshot({
        "role": "window",
        "name": "Notepad",
        "children": [{"role": "document", "name": "notes"}],
    }))

    result = verifier.verify_ui("Notepad")

    assert result["verified"] is True
    assert result["window_present"] is True
    assert result["verification"] == "screen_presence"
    visual_check.assert_called_once_with("Notepad", ["Notepad"], timeout_sec=0)


def test_ui_verifier_requires_visual_and_target_text_in_tree_for_navigation(
    monkeypatch,
):
    monkeypatch.setattr(
        "core.verifier.verify_screen_state",
        lambda target, *_args, **_kwargs: target == "https://example.com/path",
    )
    monkeypatch.setattr("core.appidentity.running", lambda _app: [])
    monkeypatch.setattr("core.appidentity.running", lambda _app: [])
    verifier = ActionVerifier(snapshotter=lambda app: _snapshot({
        "role": "window",
        "children": [
            {"role": "edit", "name": "Address and search bar", "value": "https://example.com/path"},
        ],
    }))

    assert verifier.verify_ui(
        "Chrome", target_text="https://example.com/path",
    )["verified"]
    assert not verifier.verify_ui(
        "Chrome", target_text="https://different.example/path",
    )["verified"]


def test_ui_verifier_does_not_confirm_accessibility_only_match(monkeypatch):
    monkeypatch.setattr(
        "core.verifier.verify_screen_state", lambda *args, **kwargs: False,
    )
    monkeypatch.setattr("core.appidentity.running", lambda _app: [])
    verifier = ActionVerifier(snapshotter=lambda app: _snapshot({
        "role": "window",
        "name": "Notepad",
    }))

    result = verifier.verify_ui("Notepad")

    assert result["verified"] is False
    assert result["reason"] == "window was not present in the accessibility tree"


def test_visual_assertion_matches_local_ocr_without_saving_or_uploading(monkeypatch):
    screenshot = object()
    monkeypatch.setattr(visual_assertion, "_capture_screen", lambda: screenshot)
    monkeypatch.setattr(
        visual_assertion, "_ocr_text",
        lambda image: "GitHub - Pull requests",
    )
    monkeypatch.setattr(visual_assertion, "_active_window_title", lambda: "")

    assert visual_assertion.verify_screen_state(
        "github.com", ["GitHub"], timeout_sec=0,
    )


def test_visual_assertion_can_fallback_to_active_window_title(monkeypatch):
    monkeypatch.setattr(visual_assertion, "_capture_screen", lambda: object())
    monkeypatch.setattr(visual_assertion, "_ocr_text", lambda image: "")
    monkeypatch.setattr(
        visual_assertion, "_active_window_title", lambda: "LinkedIn - Microsoft Edge",
    )

    assert visual_assertion.verify_screen_state(
        "linkedin.com", ["linkedin"], timeout_sec=0,
    )


def test_visual_assertion_fails_when_capture_is_unavailable(monkeypatch):
    monkeypatch.setattr(visual_assertion, "_capture_screen", lambda: None)
    monkeypatch.setattr(visual_assertion, "_ocr_text", lambda image: "Notepad")
    monkeypatch.setattr(
        visual_assertion, "_active_window_title", lambda: "Notepad",
    )

    assert not visual_assertion.verify_screen_state(
        "Notepad", ["Notepad"], timeout_sec=0,
    )


def test_ui_verifier_handles_missing_cli_without_exposing_exception_text():
    def unavailable(_app):
        raise RuntimeError("private path C:\\Users\\person\\profile")

    result = ActionVerifier(snapshotter=unavailable).verify_ui("Notepad")

    assert result["verified"] is False
    assert result["status"] == "error"
    assert "private path" not in str(result)


def test_ui_verifier_bounds_accessibility_snapshot_to_remaining_deadline(monkeypatch):
    observed = {}

    def snapshotter(app_name, *, timeout=None):
        observed["app"] = app_name
        observed["timeout"] = timeout
        return _snapshot({
            "role": "window",
            "children": [
                {"role": "text", "name": "https://example.com"},
            ],
        })

    monkeypatch.setattr("core.verifier.accessibility_snapshot", snapshotter)
    monkeypatch.setattr("core.verifier.verify_screen_state", lambda *a, **k: False)
    monkeypatch.setattr(
        "core.appidentity.running",
        lambda _app: [SimpleNamespace(name="chrome.exe", titles=[])],
    )
    result = ActionVerifier().verify_ui(
        "Chrome",
        target_text="https://example.com",
        timeout=2.0,
    )

    assert result["verified"] is True
    assert observed["app"].casefold() == "chrome.exe"
    assert 0 < observed["timeout"] <= 2.0


def test_generic_windows_app_process_match_verifies_when_uia_times_out(monkeypatch):
    snapshot_calls = []

    def slow_snapshot(app_name, **_kwargs):
        snapshot_calls.append(app_name)
        raise TimeoutError("heavy app UIA tree timed out")

    monkeypatch.setattr(
        "core.appidentity.running",
        lambda app: [SimpleNamespace(
            name=f"{app}.exe",
            titles=[app],
        )],
    )
    monkeypatch.setattr("core.visual_assertion._active_window_title", lambda: "")
    monkeypatch.setattr("core.verifier.verify_screen_state", lambda *a, **k: False)
    verifier = ActionVerifier(snapshotter=slow_snapshot)
    assert verifier.verify_ui("Gemini")["verified"] is True

    for action in ("open_application", "focus_application"):
        gateway = ActionGateway(
            executor=SimpleNamespace(
                execute=lambda *_args: {
                    "success": True,
                    "message": "Application action sent",
                },
            ),
            verifier=verifier,
            window_oracle=SimpleNamespace(available=False),
        )
        result = gateway.execute({
            "action": action,
            "application": "notepad",
        }, context=(
            {"focus_recovery": True, "application": "notepad"}
            if action == "focus_application"
            else None
        ))
        assert result.success is True
        assert result.result["verified"] is True
        assert result.result["ui_verification"]["process_match"] is True

    assert snapshot_calls == []


def test_foreground_title_verifies_generic_window_without_uia(monkeypatch):
    monkeypatch.setattr("core.appidentity.running", lambda _app: [])
    monkeypatch.setattr(
        "core.visual_assertion._active_window_title",
        lambda: "Gemini - Personal workspace",
    )
    snapshotter = Mock(side_effect=AssertionError("UIA is unnecessary"))
    result = ActionVerifier(snapshotter=snapshotter).verify_ui("Gemini")

    assert result["verified"] is True
    assert result["window_present"] is True
    assert result["verification"] == "foreground_title"
    snapshotter.assert_not_called()


def test_taskbar_and_desktop_shell_signals_do_not_require_uia(monkeypatch):
    monkeypatch.setattr("core.appidentity.running", lambda _app: [])
    monkeypatch.setattr(
        ActionVerifier,
        "_shell_target_present",
        staticmethod(lambda _app: True),
    )
    snapshotter = Mock(side_effect=AssertionError("shell window is enough"))

    result = ActionVerifier(snapshotter=snapshotter).verify_ui("taskbar")

    assert result["verified"] is True
    assert result["verification"] == "windows_shell_window"
    snapshotter.assert_not_called()


def test_focus_window_uses_window_verification_result(monkeypatch):
    observed = {}
    monkeypatch.setattr(computer_control_action, "_get_os", lambda: "windows")
    monkeypatch.setattr(
        computer_control_action, "_WINDOW_ORACLE", SimpleNamespace(available=False)
    )
    monkeypatch.setattr(
        computer_control_action.subprocess,
        "run",
        lambda *args, **kwargs: SimpleNamespace(returncode=0),
    )
    monkeypatch.setattr(
        computer_control_action._ACTION_VERIFIER,
        "verify_ui",
        lambda title, **kwargs: observed.update(
            title=title,
            timeout=kwargs["timeout"],
        ) or {
            "verified": True,
            "verification": "foreground_title",
        },
    )

    result = computer_control_action._focus_window("Gemini")

    assert result.startswith("status=done action=computer_control")
    assert "verified=true" in result
    assert observed == {"title": "Gemini", "timeout": 1.0}


def test_focus_window_does_not_claim_success_when_no_window_matches(monkeypatch):
    monkeypatch.setattr(computer_control_action, "_get_os", lambda: "windows")
    monkeypatch.setattr(
        computer_control_action, "_WINDOW_ORACLE", SimpleNamespace(available=False)
    )
    monkeypatch.setattr(
        computer_control_action.subprocess,
        "run",
        lambda *args, **kwargs: SimpleNamespace(returncode=0),
    )
    monkeypatch.setattr(
        computer_control_action._ACTION_VERIFIER,
        "verify_ui",
        lambda *_args, **_kwargs: {
            "verified": False,
            "status": "unavailable",
            "reason": "no matching window",
        },
    )

    result = computer_control_action._focus_window("Gemini")

    assert result.startswith("status=unverified action=computer_control")
    assert "verified=false" in result
    assert "no matching foreground/window evidence" in result


def test_process_verifier_requires_psutil_confirmation():
    class NoSuchProcess(Exception):
        pass

    class AccessDenied(Exception):
        pass

    psutil = SimpleNamespace(
        NoSuchProcess=NoSuchProcess,
        AccessDenied=AccessDenied,
        STATUS_ZOMBIE="zombie",
        Process=lambda pid: SimpleNamespace(
            is_running=lambda: True,
            status=lambda: "running",
        ),
    )
    verifier = ActionVerifier(process_module=psutil)

    assert verifier.process_terminated(123)["status"] == "running"

    psutil.Process = lambda pid: (_ for _ in ()).throw(AccessDenied())
    assert verifier.process_terminated(123)["status"] == "unknown"

    psutil.Process = lambda pid: (_ for _ in ()).throw(NoSuchProcess())
    assert verifier.process_terminated(123) == {
        "verified": True,
        "status": "terminated",
    }


def test_action_gateway_can_require_structural_verification_before_success():
    executor = Mock()
    executor.execute.return_value = {
        "success": True,
        "message": "Application opened.",
    }
    verifier = Mock()
    verifier.verify_ui.return_value = {
        "verified": False,
        "status": "unavailable",
        "reason": "agent-desktop CLI is unavailable",
    }
    gateway = ActionGateway(
        executor=executor,
        verifier=verifier,
        window_oracle=SimpleNamespace(available=False),
    )

    result = gateway.execute({
        "action": "open_application",
        "application": "notepad",
    })

    assert result.success is False
    assert result.status == "verification_failed"
    assert result.result["failure_code"] == "VERIFICATION_FAILED"
    verifier.verify_ui.assert_called_once_with("notepad")


def test_action_gateway_uses_before_after_window_oracle_for_launch():
    events = []
    before = object()

    class FakeOracle:
        available = True

        def capture_window_snapshot(self):
            events.append("before")
            return before

        def verify_launch_or_focus(self, snapshot, target, **kwargs):
            events.append(("verify", snapshot, target, kwargs["action"]))
            return SimpleNamespace(
                verified=True,
                as_dict=lambda: {
                    "verified": True,
                    "method": "new_window",
                    "matched_hwnd": 123,
                    "matched_title": "Notepad",
                    "matched_process": "ApplicationFrameHost.exe",
                    "new_hwnds": [123],
                    "elapsed_ms": 10,
                    "reason": "new window",
                },
            )

    class Executor:
        def execute(self, *_args):
            events.append("execute")
            return {"success": True, "message": "launch sent"}

    gateway = ActionGateway(executor=Executor(), window_oracle=FakeOracle())
    result = gateway.execute({
        "action": "open_application",
        "application": "Notepad",
    })

    assert events[0] == "before"
    assert events[1] == "execute"
    assert events[2] == ("verify", before, "notepad", "open_application")
    assert result.success is True
    assert result.result["window_verification"]["matched_hwnd"] == 123


def test_close_app_never_reports_done_without_process_table_confirmation(monkeypatch):
    match = Match(pid=4321, name="example.exe", score=100, is_self=False)
    monkeypatch.setattr(computer_control_action.appidentity, "_PSUTIL", True)
    monkeypatch.setattr(
        computer_control_action.appidentity, "running", lambda *args, **kwargs: [match],
    )
    monkeypatch.setattr(
        computer_control_action.appidentity, "request_close",
        lambda candidate: (True, ""),
    )
    monkeypatch.setattr(
        computer_control_action._ACTION_VERIFIER, "process_terminated",
        lambda pid: {"verified": False, "status": "unknown"},
    )

    result = computer_control_action._close_app("example")

    assert result.startswith("status=unverified action=close_app")
    assert "status=done" not in result


def test_close_app_confirms_only_after_process_table_reports_termination(monkeypatch):
    match = Match(pid=4321, name="example.exe", score=100, is_self=False)
    monkeypatch.setattr(computer_control_action.appidentity, "_PSUTIL", True)
    monkeypatch.setattr(
        computer_control_action.appidentity, "running", lambda *args, **kwargs: [match],
    )
    monkeypatch.setattr(
        computer_control_action.appidentity, "request_close",
        lambda candidate: (False, "close request could not confirm"),
    )
    monkeypatch.setattr(
        computer_control_action._ACTION_VERIFIER, "process_terminated",
        lambda pid: {"verified": True, "status": "terminated"},
    )

    result = computer_control_action._close_app("example")

    assert result.startswith("status=done action=close_app")
    assert "verified=true" in result


def test_browser_navigation_does_not_confirm_without_accessibility_match(monkeypatch):
    observed = {}

    class Page:
        url = "about:blank"

        async def goto(self, url, **kwargs):
            observed["goto"] = kwargs
            self.url = url

        async def title(self):
            return "Example Domain"

        def locator(self, selector):
            observed["selector"] = selector
            assert selector == "body"

            async def wait_for(**kwargs):
                observed["wait"] = kwargs

            return SimpleNamespace(
                wait_for=wait_for,
            )

    page = Page()
    session = object.__new__(browser_control_action._BrowserSession)
    session.browser_name = "chrome"
    session.profile_kind = "real"
    session._get_page = lambda: _ready_page(page)
    monkeypatch.setattr(
        browser_control_action._ACTION_VERIFIER,
        "verify_ui",
        lambda *args, **kwargs: {
            "verified": False,
            "status": "unavailable",
        },
    )

    result = asyncio.run(session.go_to("https://example.com"))

    assert result.startswith("status=done action=browser_control")
    assert "verified=true" in result
    assert "opened=https://example.com" in result
    assert observed["goto"]["wait_until"] == "domcontentloaded"
    assert observed["goto"]["timeout"] == browser_control_action._NAVIGATION_TIMEOUT_MS
    assert observed["wait"]["state"] == "visible"
    assert observed["wait"]["timeout"] == browser_control_action._PAGE_READY_TIMEOUT_MS


def test_browser_navigation_timeout_returns_unverified_with_current_url(monkeypatch):
    class Page:
        url = "about:blank"

        async def goto(self, url, **kwargs):
            raise TimeoutError("page remained busy")

        def locator(self, selector):
            return SimpleNamespace(
                wait_for=lambda **kwargs: asyncio.sleep(0),
            )

    page = Page()
    monkeypatch.setattr(browser_control_action, "PlaywrightTimeout", TimeoutError)
    session = object.__new__(browser_control_action._BrowserSession)
    session.browser_name = "chrome"
    session.profile_kind = "real"
    session._get_page = lambda: _ready_page(page)

    result = asyncio.run(session.go_to("https://example.com"))

    assert result.startswith("status=unverified action=browser_control")
    assert "verified=false" in result
    assert "navigation_timed_out=true" in result
    assert "HTTP(S) page" in result


def test_browser_navigation_error_is_reported_without_claiming_success():
    class Page:
        url = "about:blank"

        async def goto(self, url, **kwargs):
            raise OSError("network details are not returned")

    page = Page()
    session = object.__new__(browser_control_action._BrowserSession)
    session.browser_name = "chrome"
    session.profile_kind = "real"
    session._get_page = lambda: _ready_page(page)

    result = asyncio.run(session.go_to("https://example.com"))

    assert result.startswith("status=failed action=browser_control")
    assert "verified=false" in result
    assert "navigation failed (OSError)" in result


def test_browser_navigation_timeout_after_url_change_can_verify_dom_readiness(
    monkeypatch,
):
    class Page:
        url = "about:blank"

        async def goto(self, url, **kwargs):
            self.url = url
            raise TimeoutError("load event did not finish")

        async def title(self):
            return "Example Domain"

        def locator(self, selector):
            return SimpleNamespace(
                wait_for=lambda **kwargs: asyncio.sleep(0),
            )

    page = Page()
    monkeypatch.setattr(browser_control_action, "PlaywrightTimeout", TimeoutError)
    session = object.__new__(browser_control_action._BrowserSession)
    session.browser_name = "chrome"
    session.profile_kind = "real"
    session._get_page = lambda: _ready_page(page)

    result = asyncio.run(session.go_to("https://example.com"))

    assert result.startswith("status=done action=browser_control")
    assert "verified=true" in result
    assert "navigation_timed_out=true" in result


async def _ready_page(page):
    return page

from types import SimpleNamespace

from core.appidentity import Match


def _match(pid=2345, name="WhatsApp.exe", titles=None):
    return Match(
        pid=pid,
        name=name,
        score=100,
        is_self=False,
        titles=titles or [],
    )


def test_open_app_reports_verified_process_launch(monkeypatch):
    import actions.open_app as module

    monkeypatch.setattr(module, "_SYSTEM", "Windows")
    monkeypatch.setattr(module, "_WINDOW_ORACLE", SimpleNamespace(available=False))
    monkeypatch.setitem(module._LAUNCHERS, "Windows", lambda _name: True)
    monkeypatch.setattr(module.appidentity, "running", lambda *_a, **_kw: [])
    monkeypatch.setattr(module.appidentity, "snapshot", lambda: {100})
    monkeypatch.setattr(
        module.appidentity,
        "wait_for_launch",
        lambda *_a, **_kw: _match(),
    )
    monkeypatch.setattr(
        module.appidentity,
        "launcher_name",
        lambda _spoken: "WhatsApp",
    )

    result = module.open_app({"app_name": "WhatsApp"})

    assert result.startswith("status=done action=open_app")
    assert "verified=true" in result
    assert "method=process" in result


def test_open_app_reports_unverified_when_no_process_or_window_appears(monkeypatch):
    import actions.open_app as module

    monkeypatch.setattr(module, "_SYSTEM", "Windows")
    monkeypatch.setattr(module, "_WINDOW_ORACLE", SimpleNamespace(available=False))
    monkeypatch.setattr(module, "_LAUNCH_TIMEOUT", 0)
    monkeypatch.setitem(module._LAUNCHERS, "Windows", lambda _name: True)
    monkeypatch.setattr(module.appidentity, "running", lambda *_a, **_kw: [])
    monkeypatch.setattr(module.appidentity, "snapshot", lambda: set())
    monkeypatch.setattr(
        module.appidentity,
        "wait_for_launch",
        lambda *_a, **_kw: None,
    )
    monkeypatch.setattr(
        module.appidentity,
        "launcher_name",
        lambda _spoken: "WhatsApp",
    )
    monkeypatch.setattr(
        module._ACTION_VERIFIER,
        "verify_ui",
        lambda *_a, **_kw: {
            "verified": False,
            "reason": "No matching window or UI state was observed.",
        },
    )

    result = module.open_app({"app_name": "WhatsApp"})

    assert result.startswith("status=unverified action=open_app")
    assert "verified=false" in result
    assert "No matching window or UI state was observed." in result


def test_windows_launcher_uses_window_delta_before_reporting_success(monkeypatch):
    import actions.open_app as module

    events = []
    before = object()

    class FakeOracle:
        available = True

        def capture_window_snapshot(self):
            events.append("snapshot")
            return before

        def verify_launch_or_focus(self, snapshot, target, **kwargs):
            events.append(("verify", snapshot, target, kwargs["action"]))
            return SimpleNamespace(
                verified=True,
                matched_title="WhatsApp",
                matched_process="ApplicationFrameHost.exe",
                method="new_window",
                matched_hwnd=321,
                elapsed_ms=30,
                reason="new visible window",
            )

    monkeypatch.setattr(module, "_SYSTEM", "Windows")
    monkeypatch.setattr(module, "_WINDOW_ORACLE", FakeOracle())
    monkeypatch.setattr(module, "_LAUNCH_TIMEOUT", 1)
    monkeypatch.setattr(
        module,
        "_windows_launch_attempts",
        lambda _name: [(
            "start_menu_shortcut",
            lambda: events.append("launch") or True,
        )],
    )

    result = module._launch_and_verify("WhatsApp", "WhatsApp", set())

    assert events == [
        "snapshot",
        "launch",
        ("verify", before, "WhatsApp", "open_application"),
    ]
    assert result.startswith("status=done action=open_app")
    assert "verified=true" in result
    assert "method=new_window" in result


def test_windows_resolver_finds_and_opens_start_menu_shortcut(monkeypatch, tmp_path):
    import actions.open_app as module

    root = tmp_path / "roaming"
    programs = root / "Microsoft" / "Windows" / "Start Menu" / "Programs"
    programs.mkdir(parents=True)
    shortcut = programs / "Gemini.lnk"
    shortcut.write_bytes(b"shortcut fixture")
    started = []

    monkeypatch.setattr(module, "_SYSTEM", "Windows")
    monkeypatch.setenv("APPDATA", str(root))
    monkeypatch.delenv("PROGRAMDATA", raising=False)
    monkeypatch.setattr(module, "_find_direct_executable", lambda _name: None)
    monkeypatch.setattr(module.os, "startfile", started.append, raising=False)

    attempts = module._windows_launch_attempts("Gemini")
    tier, launch = attempts[0]

    assert tier == "start_menu_shortcut"
    assert launch() is True
    assert started == [str(shortcut)]


def test_windows_resolver_uses_get_start_apps_shell_app_id(monkeypatch):
    import actions.open_app as module

    calls = []

    def fake_run(args, **kwargs):
        calls.append((args, kwargs))
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(module, "_SYSTEM", "Windows")
    monkeypatch.setattr(module.subprocess, "run", fake_run)

    assert module._start_apps_app_id("Gemini") is True
    args, kwargs = calls[0]
    assert args[0] == "powershell.exe"
    assert "Start-Process" in args[-1]
    assert "shell:AppsFolder\\" in args[-1]
    assert kwargs["env"]["JARVIS_START_APP_NAME"] == "Gemini"
    assert kwargs["timeout"] == 10


def test_known_web_app_fallback_routes_gemini_to_browser_control(monkeypatch):
    import actions.browser_control as browser_module
    import actions.open_app as module

    calls = []
    monkeypatch.setattr(module, "_SYSTEM", "Windows")
    monkeypatch.setattr(
        browser_module,
        "browser_control",
        lambda params: calls.append(params) or (
            "status=done action=browser_control verified=true"
        ),
    )

    result = module._launch_web_app("Gemini")

    assert result.startswith("status=done")
    assert calls == [{
        "action": "go_to",
        "url": "https://gemini.google.com",
    }]


def test_gemini_launch_tiers_report_only_after_window_oracle_verifies(monkeypatch):
    import actions.open_app as module

    class FakeOracle:
        available = True

        def __init__(self):
            self.events = []

        def capture_window_snapshot(self):
            self.events.append("snapshot")
            return object()

        def verify_launch_or_focus(self, _before, target, **kwargs):
            self.events.append(("verify", target, kwargs["action"]))
            return SimpleNamespace(
                verified=True,
                matched_title="Gemini",
                matched_process="chrome.exe",
                method="new_window",
                matched_hwnd=42,
                elapsed_ms=25,
                reason="new Gemini window",
            )

    for tier in ("start_menu_shortcut", "start_apps", "known_web_app"):
        oracle = FakeOracle()
        monkeypatch.setattr(module, "_SYSTEM", "Windows")
        monkeypatch.setattr(module, "_WINDOW_ORACLE", oracle)
        monkeypatch.setattr(module, "_LAUNCH_TIMEOUT", 1)
        launch_result = (
            "status=done action=browser_control verified=true"
            if tier == "known_web_app"
            else True
        )
        monkeypatch.setattr(
            module,
            "_windows_launch_attempts",
            lambda _name, tier=tier, value=launch_result: [
                (tier, lambda: value)
            ],
        )

        result = module._launch_and_verify("Gemini", "Gemini", set())

        assert result.startswith("status=done action=open_app")
        assert "verified=true" in result
        assert f"launch_tier={tier}" in result
        assert oracle.events == [
            "snapshot",
            ("verify", "Gemini", "open_application"),
        ]

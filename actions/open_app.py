"""
JARVIS action — open an application, and know whether it actually opened.

WHAT WAS WRONG WITH THIS FILE
    It answered "Opened Spotify." whenever its launcher returned True, and on
    Windows the launcher returned True immediately after

        subprocess.Popen(app_name, shell=True)

    which succeeds because a SHELL started — not because an application did. A
    misspelling, an app that was never installed, an installer that moved:
    every one of them produced "Opened Spotify.", said out loud, while nothing
    appeared on screen.

    The same line was also a command injection. `shutil.which(name.split(".")[0])`
    passed "notepad.exe & whoami" because `which("notepad")` succeeds, and the
    whole string then went to a shell unquoted. Verified before it was changed.

WHAT IT DOES NOW
    * No shell, anywhere. Executables are resolved to a path and started as an
      argument vector; URI schemes go through the OS handler.
    * It checks for a new matching process, visible window, or accessibility /
      visual evidence before returning `done`. Verification is synchronous and
      bounded so the result is available to the assistant before it replies.

WHY IT IS NOT A LIST OF APPLICATIONS
    Nothing here knows in advance what exists. Verification asks the running
    machine what appeared; matching compares against whatever is running. The
    alias map in core/appidentity.py covers the handful of names that differ
    BETWEEN OPERATING SYSTEMS and restricts nothing — every other name falls
    through untouched, which is what makes software nobody here has heard of
    work exactly as well as the software we have.
"""
import os
import platform
import re
import shutil
import subprocess
import time
from pathlib import Path
from typing import Callable

from core import appidentity, outcome
from core.lazyimport import LazyModule, installed
from core.verifier import ActionVerifier
from core.window_oracle import WindowOracle

_PYAUTOGUI = installed("pyautogui")
pyautogui = LazyModule("pyautogui")

_SYSTEM = platform.system()          # "Windows" | "Darwin" | "Linux"

# How long to wait for a matching process or visible window after launch.
_LAUNCH_TIMEOUT = 8.0

# Nothing here is a keyword list. The Start-Menu / Spotlight fallback types the
# name and presses Enter, which is what a person does, and works in every
# language the desktop is running in.
_SEARCH_SETTLE = 0.8
_ACTION_VERIFIER = ActionVerifier()
_WINDOW_ORACLE = WindowOracle()
_KNOWN_WEB_APPS = {
    "gemini": "https://gemini.google.com",
    "whatsapp": "https://web.whatsapp.com",
}


def _normalized_app_name(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", value.casefold())


def _app_paths_executable(app_name: str) -> str | None:
    """Resolve an installed executable through Windows App Paths."""
    if _SYSTEM != "Windows":
        return None
    try:
        import winreg
    except ImportError:
        return None

    stem = Path(app_name).name
    if not stem or any(char in stem for char in r'\/:*?"<>|'):
        return None
    executable_names = [stem] if stem.casefold().endswith(".exe") else [f"{stem}.exe"]
    for executable_name in executable_names:
        key_path = (
            r"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths"
            + "\\"
            + executable_name
        )
        for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
            try:
                with winreg.OpenKey(hive, key_path) as key:
                    value, _ = winreg.QueryValueEx(key, None)
            except OSError:
                continue
            candidate = os.path.expandvars(str(value).strip().strip('"'))
            if Path(candidate).is_file():
                return candidate
    return None


def _find_direct_executable(app_name: str) -> str | None:
    candidate = Path(app_name).expanduser()
    if candidate.is_file():
        return str(candidate.resolve())
    for name in (app_name, app_name.lower()):
        resolved = shutil.which(name)
        if resolved:
            return resolved
    return _app_paths_executable(app_name)


def _find_start_menu_shortcut(app_name: str) -> Path | None:
    if _SYSTEM != "Windows":
        return None
    roots = [
        Path(base) / "Microsoft" / "Windows" / "Start Menu" / "Programs"
        for base in (
            os.environ.get("APPDATA"),
            os.environ.get("PROGRAMDATA"),
        )
        if base
    ]
    target = _normalized_app_name(app_name)
    if not target:
        return None
    matches: list[tuple[int, str, Path]] = []
    for root in roots:
        if not root.is_dir():
            continue
        try:
            for shortcut in root.rglob("*.lnk"):
                name = _normalized_app_name(shortcut.stem)
                if name == target:
                    matches.append((0, str(shortcut).casefold(), shortcut))
                elif len(target) >= 4 and (target in name or name in target):
                    matches.append((1, str(shortcut).casefold(), shortcut))
        except OSError:
            continue
    return min(matches)[2] if matches else None


def _start_apps_app_id(app_name: str) -> bool:
    """Launch a matching registered Start Apps entry without interpolating input."""
    if _SYSTEM != "Windows":
        return False
    script = (
        "$ErrorActionPreference='Stop'; "
        "$needle=$env:JARVIS_START_APP_NAME; "
        "$apps=Get-StartApps; "
        "$app=$apps | Where-Object { $_.Name -ieq $needle } | Select-Object -First 1; "
        "if (-not $app) { "
        "$pattern='*' + [WildcardPattern]::Escape($needle) + '*'; "
        "$app=$apps | Where-Object { $_.Name -like $pattern } "
        "| Select-Object -First 1 }; "
        "if (-not $app -or -not $app.AppID) { exit 3 }; "
        "Start-Process -FilePath ('shell:AppsFolder\\' + $app.AppID)"
    )
    env = os.environ.copy()
    env["JARVIS_START_APP_NAME"] = app_name
    try:
        result = subprocess.run(
            [
                "powershell.exe",
                "-NoProfile",
                "-NonInteractive",
                "-ExecutionPolicy",
                "Bypass",
                "-Command",
                script,
            ],
            env=env,
            capture_output=True,
            text=True,
            timeout=10,
        )
        return result.returncode == 0
    except Exception as exc:
        print(f"[open_app] Get-StartApps launch failed ({type(exc).__name__})")
        return False


def _launch_web_app(app_name: str) -> str | None:
    url = _KNOWN_WEB_APPS.get(_normalized_app_name(app_name))
    if not url:
        return None
    from actions.browser_control import browser_control

    return browser_control({"action": "go_to", "url": url})


# ─────────────────────────────────────────────────────────────────────────────
#  Per-OS launching — no shell on any path
# ─────────────────────────────────────────────────────────────────────────────
def _desktop_search(app_name: str) -> bool:
    """Type the name into the desktop's own search and press Enter.

    The last resort, and the only one that reaches Store apps, shortcuts and
    anything else with no executable on PATH. It is also the one that cannot be
    verified from its own return value — which is fine, because nothing here is
    trusted on its own any more; the process table decides.
    """
    if not _PYAUTOGUI:
        return False
    try:
        if _SYSTEM == "Darwin":
            pyautogui.hotkey("command", "space")
        else:
            pyautogui.press("win")
        time.sleep(_SEARCH_SETTLE)
        pyautogui.write(app_name, interval=0.05)
        time.sleep(_SEARCH_SETTLE)
        pyautogui.press("enter")
        return True
    except Exception as exc:
        print(f"[open_app] desktop search failed: {exc}")
        return False


def _launch_windows(app_name: str) -> bool:
    """Request launch through the ordered Windows resolver, without claiming success."""
    for _tier, launch in _windows_launch_attempts(app_name):
        try:
            result = launch()
            if result is True or (
                isinstance(result, str)
                and "verified=true" in result.casefold()
            ):
                return True
        except Exception as exc:
            print(f"[open_app] Windows launch tier {_tier} failed ({type(exc).__name__})")
    return False


def _start_executable(executable: str) -> bool:
    subprocess.Popen(
        [executable],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    return True


def _start_shortcut(shortcut: Path) -> bool:
    os.startfile(str(shortcut))  # noqa: S606 - Windows shell opens a resolved .lnk
    return True


def _start_uri(uri: str) -> bool:
    os.startfile(uri)  # noqa: S606 - OS URI handler, no command shell
    return True


def _windows_launch_attempts(
    app_name: str,
) -> list[tuple[str, Callable[[], bool | str | None]]]:
    attempts: list[tuple[str, Callable[[], bool | str | None]]] = []
    executable = _find_direct_executable(app_name)
    if executable:
        attempts.append(("direct_executable", lambda exe=executable: _start_executable(exe)))

    scheme, _, rest = app_name.partition(":")
    if rest and scheme and scheme.isalnum() and len(scheme) > 1:
        attempts.append(("uri_handler", lambda uri=app_name: _start_uri(uri)))

    shortcut = _find_start_menu_shortcut(app_name)
    if shortcut:
        attempts.append(("start_menu_shortcut", lambda path=shortcut: _start_shortcut(path)))

    attempts.append(("start_apps", lambda: _start_apps_app_id(app_name)))
    if _normalized_app_name(app_name) in _KNOWN_WEB_APPS:
        attempts.append(("known_web_app", lambda: _launch_web_app(app_name)))
    return attempts


def _launch_macos(app_name: str) -> bool:
    for candidate in (app_name, f"{app_name}.app"):
        try:
            result = subprocess.run(
                ["open", "-a", candidate], capture_output=True, timeout=8
            )
            if result.returncode == 0:
                return True
        except Exception:
            pass

    binary = shutil.which(app_name) or shutil.which(app_name.lower())
    if binary:
        try:
            subprocess.Popen(
                [binary], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
            )
            return True
        except Exception:
            pass

    return _desktop_search(app_name)


_LINUX_TERMINALS = [
    "x-terminal-emulator", "gnome-terminal", "konsole", "xfce4-terminal",
    "xterm", "lxterminal", "mate-terminal", "tilix", "alacritty", "kitty",
]


def _launch_linux(app_name: str) -> bool:
    # "terminal" means whichever one this distribution actually ships.
    if app_name in ("x-terminal-emulator", "gnome-terminal", "terminal"):
        for term in _LINUX_TERMINALS:
            path = shutil.which(term)
            if not path:
                continue
            try:
                subprocess.Popen(
                    [path], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
                )
                return True
            except Exception:
                continue

    binary = (
        shutil.which(app_name)
        or shutil.which(app_name.lower())
        or shutil.which(app_name.lower().replace(" ", "-"))
        or shutil.which(app_name.lower().replace(" ", "_"))
    )
    if binary:
        try:
            subprocess.Popen(
                [binary], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
            )
            return True
        except Exception:
            pass

    for name in (
        app_name.lower(),
        app_name.lower().replace(" ", "-"),
        app_name.lower().replace(" ", ""),
    ):
        try:
            result = subprocess.run(
                ["gtk-launch", name], capture_output=True, timeout=5
            )
            if result.returncode == 0:
                return True
        except FileNotFoundError:
            break
        except Exception:
            pass

    try:
        result = subprocess.run(
            ["xdg-open", app_name], capture_output=True, timeout=5
        )
        if result.returncode == 0:
            return True
    except Exception:
        pass

    return _desktop_search(app_name)


_LAUNCHERS = {
    "Windows": _launch_windows,
    "Darwin": _launch_macos,
    "Linux": _launch_linux,
}


# ─────────────────────────────────────────────────────────────────────────────
#  Launch + bounded verification
# ─────────────────────────────────────────────────────────────────────────────
def _launch_and_verify(spoken: str, launcher_name: str, before: set[int]) -> str:
    """Launch and return a verified outcome; never treat launcher acceptance as success."""
    try:
        if _SYSTEM == "Windows" and _WINDOW_ORACLE.available:
            names = list(dict.fromkeys((spoken, launcher_name)))
            discovered = []
            for name in names:
                for tier, launch in _windows_launch_attempts(name):
                    discovered.append((tier, name, launch))
            tier_order = {
                "direct_executable": 0,
                "uri_handler": 1,
                "start_menu_shortcut": 2,
                "start_apps": 3,
                "known_web_app": 4,
            }
            attempts = []
            seen = set()
            for tier, name, launch in sorted(
                discovered,
                key=lambda item: (tier_order.get(item[0], 99), names.index(item[1])),
            ):
                key = (tier, _normalized_app_name(name))
                if key in seen:
                    continue
                attempts.append((tier, name, launch))
                seen.add(key)

            diagnostics = []
            for tier, target_name, launch in attempts:
                window_before = (
                    _WINDOW_ORACLE.capture_window_snapshot()
                    if _WINDOW_ORACLE.available
                    else None
                )
                try:
                    launch_result = launch()
                    requested = bool(launch_result)
                except Exception as exc:
                    requested = False
                    launch_result = None
                    diagnostics.append(f"{tier}: {type(exc).__name__}")

                verification = None
                if window_before is not None:
                    verification = _WINDOW_ORACLE.verify_launch_or_focus(
                        window_before,
                        target_name,
                        timeout=min(2.0, _LAUNCH_TIMEOUT),
                        poll_interval=0.15,
                        action="open_application",
                    )
                    if verification.verified:
                        return outcome.done(
                            "open_app",
                            app=spoken,
                            matched=(
                                verification.matched_title
                                or verification.matched_process
                            ),
                            verified=True,
                            method=verification.method,
                            launch_tier=tier,
                            matched_hwnd=verification.matched_hwnd,
                            elapsed_ms=verification.elapsed_ms,
                        )

                if tier == "known_web_app" and isinstance(launch_result, str):
                    if (
                        launch_result.startswith("status=done ")
                        and "verified=true" in launch_result.casefold()
                    ):
                        return outcome.done(
                            "open_app",
                            app=spoken,
                            opened=_KNOWN_WEB_APPS.get(
                                _normalized_app_name(target_name)
                            ),
                            verified=True,
                            method="browser_dom",
                            launch_tier=tier,
                            window_verification=(
                                verification.as_dict()
                                if verification is not None
                                else None
                            ),
                        )
                    diagnostics.append(f"{tier}: {launch_result[:240]}")
                elif not requested:
                    diagnostics.append(f"{tier}: launch request was not accepted")

            reason = (
                "; ".join(diagnostics[-4:])
                or "no matching visible Win32 window appeared after launch attempts"
            )
            return outcome.unverified(
                "open_app",
                reason,
                app=spoken,
                verified=False,
                diagnostic=reason,
            )

        window_before = (
            _WINDOW_ORACLE.capture_window_snapshot()
            if _WINDOW_ORACLE.available
            else None
        )
        launcher = _LAUNCHERS[_SYSTEM]
        requested = launcher(launcher_name)
        if not requested and launcher_name.lower() != spoken.lower():
            requested = launcher(spoken)

        if window_before is not None:
            verification = _WINDOW_ORACLE.verify_launch_or_focus(
                window_before,
                spoken,
                timeout=_LAUNCH_TIMEOUT,
                poll_interval=0.15,
                action="open_application",
            )
            if verification.verified:
                return outcome.done(
                    "open_app",
                    app=spoken,
                    matched=verification.matched_title or verification.matched_process,
                    verified=True,
                    method=verification.method,
                    matched_hwnd=verification.matched_hwnd,
                    elapsed_ms=verification.elapsed_ms,
                )
            reason = verification.reason
            if not requested:
                return outcome.failed(
                    "open_app",
                    f"{spoken} could not be started; no matching window appeared",
                    app=spoken,
                    verified=False,
                    diagnostic=reason,
                )
            return outcome.unverified(
                "open_app",
                reason,
                app=spoken,
                verified=False,
                method=verification.method,
                elapsed_ms=verification.elapsed_ms,
            )

        appeared = appidentity.wait_for_launch(
            spoken, before, timeout=_LAUNCH_TIMEOUT
        )
        if appeared is not None:
            return outcome.done(
                "open_app",
                app=spoken,
                matched=appeared.label,
                verified=True,
                method="process",
            )

        visible = next(
            (
                match
                for match in appidentity.running(spoken, include_self=True)
                if match.titles
            ),
            None,
        )
        if visible is not None:
            return outcome.done(
                "open_app",
                app=spoken,
                matched=visible.label,
                verified=True,
                method="visible_window",
            )

        ui_result = _ACTION_VERIFIER.verify_ui(spoken, timeout=1.0)
        if ui_result.get("verified") is True:
            return outcome.done(
                "open_app",
                app=spoken,
                verified=True,
                method="accessibility_visual",
            )

        if not requested:
            return outcome.failed(
                "open_app",
                f"{spoken} could not be started; no matching launcher accepted the request",
                app=spoken,
                verified=False,
                reason=ui_result.get("reason"),
            )
        reason = (
            f"no matching process or visible window appeared within "
            f"{int(_LAUNCH_TIMEOUT)} seconds"
        )
        ui_reason = ui_result.get("reason")
        if ui_reason:
            reason = f"{reason}; UI verification: {ui_reason}"
        return outcome.unverified(
            "open_app",
            reason,
            app=spoken,
            verified=False,
        )
    except Exception as exc:
        print(f"[open_app] {type(exc).__name__}: {exc}")
        return outcome.unverified(
            "open_app",
            f"launch verification failed ({type(exc).__name__})",
            app=spoken,
            verified=False,
        )


# ─────────────────────────────────────────────────────────────────────────────
#  Entry point
# ─────────────────────────────────────────────────────────────────────────────
def open_app(parameters=None, response=None, player=None,
             session_memory=None) -> str:
    spoken = ((parameters or {}).get("app_name") or "").strip()
    if not spoken:
        return outcome.failed("open_app", "no application name was given")

    if _SYSTEM not in _LAUNCHERS:
        return outcome.failed(
            "open_app", f"this operating system ({_SYSTEM}) is not supported",
            app=spoken,
        )

    # Already open? Then there is nothing to launch and nothing to wait for,
    # and saying so is more useful than a second copy. This is also the one
    # branch that can answer `done` immediately, because the evidence is
    # already in hand rather than somewhere in the next ten seconds.
    #
    # include_self, unlike the close path, and for the opposite reason. There
    # the assistant's own processes must never be a TARGET; here the question
    # is only "is this already running", and it is already running whether the
    # process belongs to us or not. Without this, asking to open the very
    # application the assistant lives inside reports `started` and goes off to
    # launch a second copy of it — seen exactly that way, against a packaged
    # build whose siblings the close guard had just learnt to protect.
    existing = appidentity.running(spoken, include_self=True)
    if existing:
        best = existing[0]
        # ALREADY RUNNING IS NOT ALREADY DONE.
        #
        # This branch used to report "it was already open" and stop. That is
        # true and useless: an application running behind three other windows
        # is not on the user's screen, nothing changed when they asked, and
        # from where they are sitting the assistant did not open anything.
        # Reported as a bug in exactly those words — "it does not even open
        # applications" — with WhatsApp and Edge both running in the tray.
        #
        # Clicking a taskbar icon for a running app raises its window. So does
        # this. When there is no window to raise — a background service, or an
        # app that has gone to the tray — focus() says so and the launcher runs
        # below, which is what brings a tray app back.
        # Try every candidate, not just the best-scoring one.
        #
        # A modern application is many processes and only one of them owns the
        # window. Ranking puts the exact name match first, and on Windows that
        # is routinely a background service: measured here, `WhatsApp` and
        # `msedge` both scored 100 on processes with no window at all, so
        # focusing "the best match" focused nothing and the branch gave up.
        #
        # Store apps are the harder half of the same thing — their window
        # belongs to ApplicationFrameHost, not to the app's own process — which
        # is why failing all of these falls through to the launcher rather than
        # reporting failure. Typing the name into the Start Menu raises a
        # running Store app, and that is the path that ends up serving them.
        for candidate in existing[:8]:
            window_before = (
                _WINDOW_ORACLE.capture_window_snapshot()
                if _WINDOW_ORACLE.available and _SYSTEM == "Windows"
                else None
            )
            if appidentity.focus(candidate):
                if window_before is not None:
                    verification = _WINDOW_ORACLE.verify_launch_or_focus(
                        window_before,
                        spoken,
                        timeout=1.0,
                        poll_interval=0.1,
                        action="focus_application",
                    )
                    if not verification.verified:
                        continue
                return outcome.done(
                    "open_app",
                    app=spoken,
                    matched=candidate.label,
                    already_running=True,
                    focused=True,
                    verified=True,
                    method=(
                        verification.method
                        if window_before is not None
                        else "window_focus"
                    ),
                )
        print(f"[open_app] {best.label} is running but no window could be "
              f"raised — launching it instead, which is what brings back an "
              f"app that is only in the tray.")

    launcher_name = appidentity.launcher_name(spoken)
    before = appidentity.snapshot()
    return _launch_and_verify(spoken, launcher_name, before)


# ── Tool declaration (auto-discovered by core/action_loader.py) ──────────────
TOOL = {
    "name": "open_app",
    "description": (
        "Opens an application on this computer. Use whenever the user asks to "
        "open, launch or start any app or program. Put the application's name "
        "in 'app_name' exactly as the user said it. "
        "It checks for a matching running process or visible window before "
        "returning status=done with verified=true; otherwise it returns an "
        "explicit failed or unverified status and reason. Use the result as "
        "reported; do not ask the user to verify routine launches or claim "
        "success without verified=true. "
        "To CLOSE an application use computer_control with action='close_app', "
        "not this tool. "
        "DO NOT use this tool to reach a WEB PAGE. 'open Chrome and go to "
        "YouTube', 'open YouTube', 'search the web' are all browser_control "
        "alone - it opens the browser itself. Calling open_app for the browser "
        "first and browser_control after it launches the browser TWICE, the "
        "second copy on a different profile, which is what puts a 'Who's using "
        "Chrome?' picker on the screen. Use this tool only when the user wants "
        "the application and nothing in it."
    ),
    "parameters": {
        "type": "OBJECT",
        "properties": {
            "app_name": {
                "type": "STRING",
                "description": (
                    "The application's REAL name, not the user's shorthand. "
                    "Expand abbreviations and nicknames before passing them: "
                    "'wp' or 'whats' is 'WhatsApp', 'ig' is 'Instagram', 'vs "
                    "code' is 'Visual Studio Code'. A two-letter fragment "
                    "matches the wrong program - 'wp' finds WPS Office. Any "
                    "application on the machine works; there is no fixed list."
                ),
            }
        },
        "required": ["app_name"],
    },
    "handler": open_app,
}


from __future__ import annotations

import asyncio
import concurrent.futures
import gc
import importlib.util
import json
import os
import platform
import shutil
import subprocess
import threading
import time
import webbrowser
from pathlib import Path
from typing import TYPE_CHECKING, Optional
from urllib.parse import quote_plus, urlparse

from core import confirm, outcome
from core.execution_policy import (
    has_consequential_intent,
    is_destructive_shortcut,
)
from core.security_guard import validate_not_private, validate_parameter_paths
from core.verifier import ActionVerifier
from core.window_oracle import WindowOracle

# Importing playwright cost 198 ms at every launch, paid by action discovery
# whether or not a browser was ever opened. It is the second-largest import in
# the project after pyautogui, and together the two were 78% of all module
# import time on the boot path.
#
# WHY THIS STILL RAISES WHEN PLAYWRIGHT IS MISSING
#     The eager import had a second job nobody wrote down: when playwright was
#     absent this module failed to load, action_loader dropped it, and the model
#     was never offered a browser tool it could not serve. Deferring the import
#     without keeping that would declare `browser_control` on a machine that
#     cannot run it — the model would call it, get an exception, and describe a
#     page it never opened. Exactly the failure mode this project spent Mark LVI
#     removing from local engines.
#
#     So the check stays at module scope and still stops the module loading; it
#     just asks find_spec instead of executing the package. 1 ms instead of 198,
#     same outcome, and a sentence that says what to install.
if importlib.util.find_spec("playwright") is None:      # pragma: no cover
    raise ImportError(
        "browser_control needs playwright, which is not installed. "
        "Run: pip install playwright  &&  playwright install chromium"
    )

# Annotations only — `from __future__ import annotations` above makes every one
# of them a string, so these names are never looked up at runtime and cost
# nothing outside a type checker.
if TYPE_CHECKING:
    from playwright.async_api import BrowserContext, Page, Playwright

# WHY THIS FILE DOES NOT USE core/lazyimport.py's LazyModule LIKE THE OTHERS
#     Every other deferral in this project stands a proxy in for a whole module,
#     because the call sites say `pyautogui.press(...)` and a proxy answers that
#     the same way the module would. What this file needs are two SYMBOLS out of
#     a module: a factory function, and an exception class used in `except`.
#
#     `except` will not take a proxy. It requires a real class inheriting from
#     BaseException, checked by the interpreter at the moment the exception is
#     raised, and a LazyModule there raises TypeError instead of catching
#     anything — the original error then disappears underneath a complaint about
#     the except clause. So these two are bound as real globals instead.
#
# PlaywrightTimeout starts as a private class that is never raised, so an
# `except PlaywrightTimeout:` somehow reached before a session exists catches
# nothing rather than failing that same way.
class _PlaywrightNotLoaded(Exception):
    """Placeholder exception — declared so `except` clauses stay valid, and
    deliberately never raised anywhere."""


async_playwright = None
PlaywrightTimeout: type[BaseException] = _PlaywrightNotLoaded


def _load_playwright() -> None:
    """Import playwright and bind the two runtime symbols. Idempotent."""
    global async_playwright, PlaywrightTimeout
    if async_playwright is not None:
        return
    from playwright.async_api import TimeoutError as _timeout
    from playwright.async_api import async_playwright as _ap
    async_playwright = _ap
    PlaywrightTimeout = _timeout


_OS = platform.system()   # "Windows" | "Darwin" | "Linux"
_ACTION_VERIFIER = ActionVerifier()
_WINDOW_ORACLE = WindowOracle()
_NAVIGATION_TIMEOUT_MS = 15_000
_PAGE_READY_TIMEOUT_MS = 5_000
_BROWSER_ACTION_TIMEOUT_SECONDS = 25
_CLICK_ACTION_TIMEOUT_MS = 8_000
_CLICK_NAVIGATION_TIMEOUT_MS = 3_500
_CLICK_STATE_TIMEOUT_SECONDS = 1.5
_CLICK_STATE_READ_TIMEOUT_SECONDS = 0.4
_SCROLL_VERIFY_POLL_INTERVAL_SECONDS = 0.1
_SCROLL_VERIFY_TIMEOUT_SECONDS = 0.5
_CDP_ENDPOINT = "http://127.0.0.1:9222"
_CDP_CONNECT_TIMEOUT_MS = 3_000
_CDP_STARTUP_TIMEOUT_SECONDS = 12.0
_CDP_POLL_INTERVAL_SECONDS = 0.25
_ACTIVE_TAB_DETECTION_TIMEOUT_SECONDS = 0.5
_TAB_TITLE_ALIASES = {
    "gmail": ("gmail", "inbox", "@gmail.com", "mail.google.com"),
}


def _local_cdp_endpoint() -> str | None:
    return _CDP_ENDPOINT


def _automation_profile_dir(browser: str) -> Path:
    return Path.home() / ".playwright_profile" / browser


def _chrome_cdp_profile_dir() -> Path:
    configured = os.environ.get("JARVIS_CHROME_CDP_PROFILE", "").strip()
    if configured:
        return Path(configured).expanduser()
    if _OS == "Windows":
        return Path(r"C:\ChromeDebugProfile")
    return Path.home() / "ChromeDebugProfile"


def _auto_launch_chrome_cdp_enabled() -> bool:
    value = os.environ.get("JARVIS_AUTO_LAUNCH_CHROME_CDP", "").strip().casefold()
    return value in {"1", "true", "yes", "on", "enabled"}


def _find_chrome_executable() -> str | None:
    spec = _resolve_browser("chrome")
    if spec and spec.get("exe") and Path(spec["exe"]).is_file():
        return spec["exe"]
    if _OS == "Windows":
        executable = _find_exe_windows("chrome")
        return executable if executable and Path(executable).is_file() else None
    candidates = ("google-chrome", "google-chrome-stable", "chrome", "chromium")
    for candidate in candidates:
        executable = shutil.which(candidate)
        if executable:
            return executable
    if _OS == "Darwin":
        for candidate in (
            Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"),
            Path.home() / "Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
        ):
            if candidate.is_file():
                return str(candidate)
    return None


def _launch_detached_chrome(executable: str, endpoint: str) -> subprocess.Popen:
    parsed = urlparse(endpoint)
    port = parsed.port
    if port is None:
        raise ValueError("the Chrome CDP endpoint must include a port")
    profile = _chrome_cdp_profile_dir()
    profile.mkdir(parents=True, exist_ok=True)
    command = [
        executable,
        f"--remote-debugging-port={port}",
        f"--user-data-dir={profile}",
        "--no-first-run",
        "--no-default-browser-check",
        "--remote-allow-origins=*",
        "about:blank",
    ]
    options = {
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "close_fds": True,
    }
    if _OS == "Windows":
        options["creationflags"] = (
            getattr(subprocess, "DETACHED_PROCESS", 0)
            | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        )
    else:
        options["start_new_session"] = True
    return subprocess.Popen(command, **options)


def _normalize_url(url: str) -> str:
    """
    Bare words like "instagram" → "https://instagram.com"
    Domains like "instagram.com" → "https://instagram.com"
    Full URLs pass through unchanged.
    """
    url = url.strip()
    if not url:
        return "about:blank"
    if "://" in url:
        return url
    # No dot at all → assume .com  (e.g. "instagram" → "instagram.com")
    if "." not in url:
        url = url + ".com"
    return "https://" + url


def _native_browser_fallback(
    before_snapshot,
    nav_url: str,
    search_query: str = "",
) -> dict:
    target = search_query.strip()
    if not target:
        target = (urlparse(nav_url).hostname or "").split(".")[0]
    if not target or not _WINDOW_ORACLE.available:
        return {
            "verified": False,
            "method": "fallback_unavailable",
            "reason": "no target-specific foreground window evidence was available",
        }
    try:
        started = time.monotonic()
        deadline = started + 0.75
        snapshot = None
        while True:
            snapshot = _WINDOW_ORACLE.capture_window_snapshot()
            foreground = snapshot.windows.get(snapshot.foreground_hwnd)
            if foreground and _WINDOW_ORACLE.matches_target_identity(
                foreground.title,
                "",
                target,
            ):
                new_hwnds = (
                    sorted(set(snapshot.windows) - set(before_snapshot.windows))
                    if before_snapshot is not None
                    else []
                )
                return {
                    "verified": True,
                    "method": "fallback_foreground_title",
                    "matched_hwnd": foreground.hwnd,
                    "matched_title": foreground.title,
                    "matched_process": foreground.process_name,
                    "new_hwnds": new_hwnds,
                    "elapsed_ms": int((time.monotonic() - started) * 1000),
                    "reason": "foreground window title matches the requested page target",
                }
            if time.monotonic() >= deadline:
                break
            time.sleep(0.15)
        return {
            "verified": False,
            "method": "fallback_none",
            "reason": "bounded window re-poll found no foreground title matching the requested page",
        }
    except Exception as exc:
        return {
            "verified": False,
            "method": "fallback_error",
            "reason": f"window fallback failed ({type(exc).__name__})",
        }


def _user_agent() -> str:
    if _OS == "Windows":
        return (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/124.0.0.0 Safari/537.36"
        )
    if _OS == "Darwin":
        return (
            "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/124.0.0.0 Safari/537.36"
        )
    return (
        "Mozilla/5.0 (X11; Linux x86_64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Safari/537.36"
    )


def _firefox_profile_dir() -> Optional[str]:
    home = Path.home()

    if _OS == "Windows":
        base = Path(os.environ.get("APPDATA", "")) / "Mozilla" / "Firefox"
    elif _OS == "Darwin":
        base = home / "Library" / "Application Support" / "Firefox"
    else:
        base = home / ".mozilla" / "firefox"

    ini = base / "profiles.ini"
    if not ini.exists():
        return None

    current: dict[str, str] = {}
    default_path: Optional[str] = None

    for line in ini.read_text(encoding="utf-8", errors="ignore").splitlines():
        line = line.strip()
        if line.startswith("["):
            p = current.get("Path", "")
            if p and current.get("Default") == "1":
                is_rel = current.get("IsRelative", "1") == "1"
                default_path = str(base / p) if is_rel else p
            current = {}
        elif "=" in line:
            k, _, v = line.partition("=")
            current[k.strip()] = v.strip()

    p = current.get("Path", "")
    if p and current.get("Default") == "1":
        is_rel = current.get("IsRelative", "1") == "1"
        default_path = str(base / p) if is_rel else p

    if default_path and Path(default_path).exists():
        print(f"[Browser] Firefox real profile: {default_path}")
        return default_path
    return None

def _find_opera_windows() -> Optional[str]:
    local  = os.environ.get("LOCALAPPDATA", "")
    prog   = os.environ.get("PROGRAMFILES", "")
    prog86 = os.environ.get("PROGRAMFILES(X86)", "")

    candidates = [
        Path(local)  / "Programs" / "Opera"    / "opera.exe",
        Path(local)  / "Programs" / "Opera GX" / "opera.exe",
        Path(prog)   / "Opera"    / "opera.exe",
        Path(prog86) / "Opera"    / "opera.exe",
    ]
    for p in candidates:
        if p.exists():
            print(f"[Browser] Opera found at: {p}")
            return str(p)

    try:
        import winreg
        keys = [
            r"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\opera.exe",
            r"SOFTWARE\Clients\StartMenuInternet\OperaStable\shell\open\command",
            r"SOFTWARE\Clients\StartMenuInternet\OperaGXStable\shell\open\command",
            r"SOFTWARE\Clients\StartMenuInternet\opera\shell\open\command",
        ]
        for key_path in keys:
            for hive in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
                try:
                    k   = winreg.OpenKey(hive, key_path)
                    val = winreg.QueryValue(k, None)
                    winreg.CloseKey(k)
                    exe = val.strip().strip('"').split('"')[0].split(" --")[0].strip()
                    if exe and Path(exe).exists():
                        print(f"[Browser] Opera found via registry: {exe}")
                        return exe
                except Exception:
                    continue
    except Exception:
        pass

    return shutil.which("opera") or None

def _find_exe_windows(prog_name: str) -> Optional[str]:
    try:
        import winreg
        paths_to_try = [
            rf"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\{prog_name}.exe",
            rf"SOFTWARE\Clients\StartMenuInternet\{prog_name}\shell\open\command",
        ]
        for key_path in paths_to_try:
            for hive in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
                try:
                    k   = winreg.OpenKey(hive, key_path)
                    val = winreg.QueryValue(k, None)
                    winreg.CloseKey(k)
                    exe = val.strip().strip('"').split('"')[0].split(" --")[0].strip()
                    if exe and Path(exe).exists():
                        return exe
                except Exception:
                    continue
    except Exception:
        pass
    return None

_BROWSER_SPECS: dict[str, dict] = {
    "Windows": {
        "chrome":   {"engine": "chromium", "channel": "chrome",  "bins": []},
        "edge":     {"engine": "chromium", "channel": "msedge",  "bins": []},
        "firefox":  {"engine": "firefox",  "channel": None,      "bins": ["firefox.exe"]},
        "opera":    {"engine": "chromium", "channel": None,      "bins": ["opera.exe"],  "special": "opera_windows"},
        "operagx":  {"engine": "chromium", "channel": None,      "bins": [],             "special": "opera_windows"},
        "brave":    {"engine": "chromium", "channel": None,      "bins": ["brave.exe"]},
        "vivaldi":  {"engine": "chromium", "channel": None,      "bins": ["vivaldi.exe"]},
        "safari":   None,
    },
    "Darwin": {
        "chrome":   {"engine": "chromium", "channel": "chrome",  "bins": []},
        "edge":     {"engine": "chromium", "channel": "msedge",  "bins": ["microsoft-edge"]},
        "firefox":  {"engine": "firefox",  "channel": None,      "bins": ["firefox"]},
        "opera":    {"engine": "chromium", "channel": None,      "bins": ["opera"]},
        "operagx":  {"engine": "chromium", "channel": None,      "bins": ["opera"]},
        "brave":    {"engine": "chromium", "channel": None,      "bins": ["brave browser", "brave"]},
        "vivaldi":  {"engine": "chromium", "channel": None,      "bins": ["vivaldi"]},
        "safari":   {"engine": "webkit",   "channel": None,      "bins": []},
    },
    "Linux": {
        "chrome":   {"engine": "chromium", "channel": None,
                     "bins": ["google-chrome", "google-chrome-stable", "chromium-browser", "chromium"]},
        "edge":     {"engine": "chromium", "channel": None,
                     "bins": ["microsoft-edge", "microsoft-edge-stable"]},
        "firefox":  {"engine": "firefox",  "channel": None, "bins": ["firefox"]},
        "opera":    {"engine": "chromium", "channel": None, "bins": ["opera", "opera-stable"]},
        "operagx":  {"engine": "chromium", "channel": None, "bins": ["opera", "opera-stable"]},
        "brave":    {"engine": "chromium", "channel": None, "bins": ["brave-browser", "brave"]},
        "vivaldi":  {"engine": "chromium", "channel": None, "bins": ["vivaldi-stable", "vivaldi"]},
        "safari":   None,
    },
}

_ALIASES: dict[str, str] = {
    "google chrome":   "chrome",
    "google-chrome":   "chrome",
    "microsoft edge":  "edge",
    "ms edge":         "edge",
    "msedge":          "edge",
    "mozilla firefox": "firefox",
    "opera gx":        "operagx",
    "opera_gx":        "operagx",
}


def _resolve_browser(name: str) -> dict | None:
    name   = _ALIASES.get(name.lower().strip(), name.lower().strip())
    os_map = _BROWSER_SPECS.get(_OS, {})
    spec   = os_map.get(name)
    if spec is None:
        return None

    engine  = spec["engine"]
    channel = spec.get("channel")
    bins    = spec.get("bins", [])
    exe     = None

    if spec.get("special") == "opera_windows":
        exe = _find_opera_windows()
        if not exe:
            print(f"[Browser] ⚠️  Opera executable not found on Windows.")
        return {"engine": engine, "exe": exe, "channel": channel}

    for b in bins:
        found = shutil.which(b)
        if found:
            exe = found
            break

    if not exe and _OS == "Darwin":
        app_names = {
            "chrome":  ["Google Chrome.app"],
            "edge":    ["Microsoft Edge.app"],
            "firefox": ["Firefox.app"],
            "opera":   ["Opera.app", "Opera GX.app"],
            "brave":   ["Brave Browser.app"],
            "vivaldi": ["Vivaldi.app"],
        }
        for app in app_names.get(name, []):
            app_dir = Path("/Applications") / app / "Contents" / "MacOS"
            if app_dir.exists():
                found_bins = list(app_dir.iterdir())
                if found_bins:
                    exe = str(found_bins[0])
                    break

    if not exe and _OS == "Windows" and not channel:
        exe = _find_exe_windows(name)

    return {"engine": engine, "exe": exe, "channel": channel}


def _detect_default_browser() -> str:
    try:
        if _OS == "Windows":
            import winreg
            k = winreg.OpenKey(
                winreg.HKEY_CURRENT_USER,
                r"Software\Microsoft\Windows\Shell\Associations"
                r"\UrlAssociations\http\UserChoice",
            )
            prog_id = winreg.QueryValueEx(k, "ProgId")[0].lower()
            winreg.CloseKey(k)
            for kw in ("edge", "firefox", "opera", "brave", "vivaldi", "chrome"):
                if kw in prog_id:
                    return kw
        elif _OS == "Darwin":
            out = subprocess.run(
                ["defaults", "read",
                 "com.apple.LaunchServices/com.apple.launchservices.secure",
                 "LSHandlers"],
                check=False, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=5,
            ).stdout.lower()
            for kw in ("firefox", "opera", "brave", "vivaldi", "safari", "chrome", "edge"):
                if kw in out:
                    return kw
        elif _OS == "Linux":
            out = subprocess.run(
                ["xdg-settings", "get", "default-web-browser"],
                check=False, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=5,
            ).stdout.lower()
            for kw in ("firefox", "opera", "brave", "vivaldi", "chrome", "edge"):
                if kw in out:
                    return kw
    except Exception:
        pass
    return "chrome"


_SEARCH_ENGINES: dict[str, str] = {
    "google":     "https://www.google.com/search?q=",
    "bing":       "https://www.bing.com/search?q=",
    "duckduckgo": "https://duckduckgo.com/?q=",
    "yandex":     "https://yandex.com/search/?text=",
}

_MAC_APP_NAMES: dict[str, str] = {
    "chrome":  "Google Chrome",
    "edge":    "Microsoft Edge",
    "firefox": "Firefox",
    "opera":   "Opera",
    "operagx": "Opera GX",
    "brave":   "Brave Browser",
    "vivaldi": "Vivaldi",
    "safari":  "Safari",
}

# Windows registry lookup names for browsers whose spec has no explicit binary
_WIN_EXE_HINTS: dict[str, str] = {"chrome": "chrome", "edge": "msedge"}


def _open_native(
    url: str,
    browser_name: Optional[str],
    *,
    new_tab: bool = False,
) -> str:
    """
    Opens the user's REAL browser normally — with their own profile,
    logged-in accounts and extensions. No automation attaches, so an
    about:blank tab or a blank profile NEVER shows up.
    If url is empty the browser starts with no URL (its own start page /
    session restore) — exactly as if the user had opened it themselves.
    Works on all three of Windows / macOS / Linux.
    """
    url = _normalize_url(url) if url and url.strip() else ""
    if url == "about:blank":
        url = ""

    name = None
    if browser_name:
        name = _ALIASES.get(browser_name.lower().strip(), browser_name.lower().strip())
    elif not url:
        # No URL → only a window will open; needs the default browser's exe
        name = _detect_default_browser()

    # Specific browser → launch its own executable, exactly like the user would.
    if name:
        if _OS == "Darwin":
            app = _MAC_APP_NAMES.get(name)
            if app:
                cmd = ["open", "-a", app] + ([url] if url else [])
                try:
                    subprocess.run(cmd, check=True, timeout=10)
                    return f"Opened in {name}: {url}" if url else f"Opened {name}."
                except Exception as e:
                    print(f"[Browser] 'open -a {app}' failed ({e}), trying binary…")

        spec = _resolve_browser(name)
        exe  = spec.get("exe") if spec else None
        if not exe and _OS == "Windows":
            if name in ("opera", "operagx"):
                exe = _find_opera_windows()
            else:
                exe = _find_exe_windows(_WIN_EXE_HINTS.get(name, name))
        if exe:
            try:
                command = [exe]
                if new_tab:
                    command.append("--new-tab")
                if url:
                    command.append(url)
                subprocess.Popen(
                    command,
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                )
                operation = "Opened a new tab in" if new_tab else "Opened in"
                return f"{operation} {name}: {url}" if url else f"{operation} {name}."
            except Exception as e:
                print(f"[Browser] Native launch failed for {name}: {e}")
        print(f"[Browser] '{name}' not found — falling back to default browser.")

    if not url:
        return outcome.failed(
            "browser_control",
            "no browser was found and no address was given to open",
            verified=False)

    # Default browser via the OS — exactly like the user clicking a link.
    try:
        if _OS == "Windows":
            os.startfile(url)                       # ShellExecute → default browser
        elif _OS == "Darwin":
            subprocess.run(["open", url], check=True, timeout=10)
        else:
            subprocess.Popen(
                ["xdg-open", url],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
        # HANDED TO THE OPERATING SYSTEM, NOT CONFIRMED.
        #
        # os.startfile / open / xdg-open all return as soon as the request is
        # accepted. None of them waits for a browser, and none reports whether
        # the page loaded — the same gap that made open_app say "Opened
        # Spotify." off the back of a shell starting. Unlike the playwright
        # path above there is no page object here to read a url from, so this
        # says what it actually knows.
        return outcome.unverified(
            "browser_control",
            "the address was handed to the system's default browser, which "
            "does not report back - the page is not confirmed open",
            url=url,
            verified=False)
    except Exception:
        try:
            if webbrowser.open(url):
                return outcome.unverified(
                    "browser_control",
                    "the address was handed to the default browser, which does "
                    "not report back - the page is not confirmed open",
                    url=url,
                    verified=False)
        except Exception:
            pass
        return outcome.failed(
            "browser_control",
            "no browser on this system could be opened",
            url=url,
            verified=False)


def _focus_native_chrome() -> bool:
    """Focus Chrome through the existing computer-control window helper."""
    from actions import computer_control

    def chrome_is_foreground() -> bool:
        try:
            record = _WINDOW_ORACLE.foreground_window()
            return bool(
                record
                and _WINDOW_ORACLE.matches_target_identity(
                    record.title,
                    record.process_name,
                    "Chrome",
                )
            )
        except Exception:
            return False

    def focus_chrome_fallback() -> bool:
        if _OS != "Windows":
            return False
        try:
            snapshot = _WINDOW_ORACLE.capture_window_snapshot()
            target = next(
                (
                    record for record in snapshot.windows.values()
                    if _WINDOW_ORACLE.matches_target_identity(
                        record.title,
                        record.process_name,
                        "Chrome",
                    )
                ),
                None,
            )
            if target is None:
                return False
            import ctypes

            user32 = ctypes.windll.user32
            user32.ShowWindow(target.hwnd, 9)
            user32.SetForegroundWindow(target.hwnd)
            return True
        except Exception as exc:
            print(f"[Browser] Win32 Chrome focus fallback failed ({type(exc).__name__})")
            return False

    if chrome_is_foreground():
        return True

    for attempt in range(2):
        result = ""
        try:
            result = computer_control._focus_window("Chrome")
        except Exception as exc:
            print(f"[Browser] Could not focus native Chrome ({type(exc).__name__})")
        # Always inspect foreground state after asking the existing helper,
        # regardless of whether that helper could verify the transition.
        if chrome_is_foreground():
            return True
        normalized_result = str(result).casefold()
        if "status=done" in normalized_result or "verified=true" in normalized_result:
            return True
        if attempt == 0 and "status=unverified" in normalized_result:
            focus_chrome_fallback()
            if chrome_is_foreground():
                return True
        if attempt == 0:
            time.sleep(0.15)
    return False


def _send_native_hotkey(*keys: str) -> None:
    from actions import computer_control

    computer_control._hotkey(*keys)


def _send_native_text(text: str) -> None:
    from actions import computer_control

    computer_control._type(text)


def _send_native_key(key: str) -> None:
    from actions import computer_control

    computer_control._press(key)


def _native_tab_delay(seconds: float = 0.2) -> None:
    time.sleep(seconds)


def _native_tab_search(tab_query: str) -> None:
    _send_native_hotkey("ctrl", "shift", "a")
    _native_tab_delay(0.35)
    _send_native_text(tab_query)
    _native_tab_delay(0.30)
    _send_native_key("down")
    _native_tab_delay(0.10)
    _send_native_key("enter")
    _native_tab_delay(0.30)


def _active_window_title() -> str:
    try:
        record = _WINDOW_ORACLE.foreground_window()
    except Exception as exc:
        print(f"[Browser] Could not read foreground window title ({type(exc).__name__})")
        return ""
    return record.title if record is not None else ""


def _tab_title_matches(query: str, title: str) -> bool:
    normalized_query = " ".join(query.casefold().split())
    normalized_title = " ".join(title.casefold().split())
    terms = _TAB_TITLE_ALIASES.get(normalized_query, (normalized_query,))
    return any(term in normalized_title for term in terms)


class _BrowserSession:
    """
    A browser automation session attached to the user's CDP Chrome instance.
    """

    def __init__(self, browser_name: str):
        self.browser_name = browser_name
        self._spec        = _resolve_browser(browser_name)

        self._loop:    asyncio.AbstractEventLoop | None = None
        self._thread:  threading.Thread | None          = None
        self._ready    = threading.Event()

        self._pw:      Playwright     | None = None
        self._context: BrowserContext | None = None
        self._page:    Page           | None = None
        self._browser = None
        self._connected_over_cdp = False
        self.profile_kind: str = ""
        self.resume_url: str = ""
        self.last_url: str = ""

    def start(self):
        if self._thread and self._thread.is_alive():
            return
        self._ready.clear()
        self._thread = threading.Thread(
            target=self._run_loop,
            daemon=True,
            name=f"BrowserThread-{self.browser_name}",
        )
        self._thread.start()
        if not self._ready.wait(timeout=20):
            raise RuntimeError(f"Browser session for '{self.browser_name}' did not initialize.")
        if self._loop is None:
            raise RuntimeError(f"Browser session for '{self.browser_name}' failed to initialize.")

    def _run_loop(self):
        self._loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self._loop)
        try:
            self._loop.run_until_complete(self._async_init())
            self._ready.set()
            self._loop.run_forever()
        except Exception as exc:
            print(f"[Browser] Session loop failed ({self.browser_name}): {type(exc).__name__}")
            self._ready.set()
        finally:
            pending = asyncio.all_tasks(self._loop)
            for task in pending:
                task.cancel()
            if pending:
                self._loop.run_until_complete(
                    asyncio.gather(*pending, return_exceptions=True)
                )
            self._loop.close()
            self._loop = None

    async def _async_init(self):
        # The one door into a live session: nothing in this class reaches
        # async_playwright or PlaywrightTimeout without coming through here
        # first, so binding them at this point is enough for the whole file.
        _load_playwright()
        self._pw = await async_playwright().start()

    def run(self, coro, timeout: int = _BROWSER_ACTION_TIMEOUT_SECONDS) -> str:
        if not self._loop:
            raise RuntimeError(f"Session for '{self.browser_name}' not started.")
        future = asyncio.run_coroutine_threadsafe(coro, self._loop)
        try:
            return future.result(timeout=timeout)
        except concurrent.futures.TimeoutError:
            future.cancel()
            raise

    def close(self):
        errors = []
        if self._loop:
            try:
                future = asyncio.run_coroutine_threadsafe(
                    self._async_close(), self._loop
                )
                future.result(10)
            except Exception as exc:
                errors.append(exc)
            finally:
                try:
                    self._loop.call_soon_threadsafe(self._loop.stop)
                except RuntimeError as exc:
                    errors.append(exc)
        thread = self._thread
        if thread and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=10)
        if thread and thread.is_alive():
            errors.append(RuntimeError("browser event-loop thread remained alive"))
        else:
            self._thread = None
        if errors:
            details = "; ".join(
                f"{type(exc).__name__}: {exc}" for exc in errors
            )
            raise RuntimeError(
                f"Browser session cleanup failed ({self.browser_name}): {details}"
            ) from errors[0]

    async def _async_close(self):
        errors = []
        if self._context:
            try:
                if self._page and not self._page.is_closed():
                    self.last_url = self._page.url
                if not self._connected_over_cdp:
                    await self._context.close()
            except Exception as exc:
                errors.append(exc)
            finally:
                self._context = None
                self._page = None
                self._browser = None
                self._connected_over_cdp = False
        if self._pw:
            try:
                await self._pw.stop()
            except Exception as exc:
                errors.append(exc)
            finally:
                self._pw = None
        if errors:
            details = "; ".join(
                f"{type(exc).__name__}: {exc}" for exc in errors
            )
            raise RuntimeError(
                f"Playwright teardown failed ({self.browser_name}): {details}"
            ) from errors[0]

    async def _adopt_page(self) -> Page:
        """Adopt a loaded tab when available instead of opening a blank one."""
        pages = self._context.pages
        loaded_pages = []
        for page in reversed(pages):
            try:
                if not page.is_closed() and page.url not in ("about:blank", "", None):
                    loaded_pages.append(page)
            except Exception:
                continue
        for page in loaded_pages:
            try:
                visibility = await asyncio.wait_for(
                    page.evaluate("() => document.visibilityState"),
                    timeout=_ACTIVE_TAB_DETECTION_TIMEOUT_SECONDS,
                )
                if visibility == "visible":
                    return page
            except Exception:
                continue
        if loaded_pages:
            return loaded_pages[0]
        for page in reversed(pages):
            try:
                if not page.is_closed():
                    return page
            except Exception:
                continue
        return await self._context.new_page()

    def _clear_connection_state(self) -> None:
        try:
            if self._page and not self._page.is_closed():
                self.last_url = str(self._page.url or "")
        except Exception:
            pass
        self._context = None
        self._page = None
        self._browser = None
        self._connected_over_cdp = False

    async def _attach_over_cdp(self, endpoint: str) -> None:
        engine = getattr(self._pw, "chromium")
        browser = await engine.connect_over_cdp(
            endpoint,
            timeout=_CDP_CONNECT_TIMEOUT_MS,
        )
        if not browser.contexts:
            raise RuntimeError("CDP browser has no available context")
        self._browser = browser
        self._context = browser.contexts[0]
        self._page = await self._adopt_page()
        await self._bring_page_to_front(self._page)
        self._connected_over_cdp = True
        self.profile_kind = "cdp"

    @staticmethod
    async def _bring_page_to_front(page: Page) -> bool:
        bring_to_front = getattr(page, "bring_to_front", None)
        if not callable(bring_to_front):
            return True
        try:
            await bring_to_front()
            return True
        except Exception as exc:
            print(f"[Browser] Could not bring the active tab to front ({type(exc).__name__})")
            return False

    async def _launch_chrome_cdp_and_attach(self, endpoint: str) -> bool:
        if not _auto_launch_chrome_cdp_enabled():
            return False
        executable = _find_chrome_executable()
        if not executable:
            print("[Browser] Chrome executable not found; CDP auto-launch skipped")
            return False
        try:
            process = _launch_detached_chrome(executable, endpoint)
        except Exception as exc:
            print(
                "[Browser] Detached Chrome CDP launch failed "
                f"({type(exc).__name__})"
            )
            return False

        deadline = asyncio.get_running_loop().time() + _CDP_STARTUP_TIMEOUT_SECONDS
        while asyncio.get_running_loop().time() < deadline:
            try:
                await self._attach_over_cdp(endpoint)
                print(
                    "[Browser] Attached to detached Chrome over CDP "
                    f"(pid={getattr(process, 'pid', 'unknown')})"
                )
                return True
            except Exception:
                self._clear_connection_state()
                poll = getattr(process, "poll", None)
                if callable(poll) and poll() is not None:
                    break
                await asyncio.sleep(_CDP_POLL_INTERVAL_SECONDS)
        raise RuntimeError(
            "Chrome CDP endpoint did not become available at "
            f"{endpoint}; refusing to launch an unauthenticated browser profile."
        )

    async def _launch(self):
        """
        Attaches to the signed-in Chrome instance through the local CDP endpoint.
        Does nothing if the context is already open.
        """
        if self.browser_name != "chrome":
            raise RuntimeError(
                "Browser actions are restricted to the signed-in Chrome CDP session "
                f"at {_CDP_ENDPOINT}; refusing to use {self.browser_name}."
            )
        if self._context is not None:
            try:
                if (
                    self._connected_over_cdp
                    and self._browser is not None
                    and not self._browser.is_connected()
                ):
                    raise RuntimeError("CDP browser disconnected")
                self._context.pages
                if self._page is None or self._page.is_closed():
                    self._page = await self._adopt_page()
                    if self._connected_over_cdp:
                        await self._bring_page_to_front(self._page)
                return
            except Exception as exc:
                print(
                    "[Browser] Cached browser context is no longer usable "
                    f"({type(exc).__name__}); reconnecting"
                )
                self._clear_connection_state()

        if self._spec is None:
            raise RuntimeError(
                f"'{self.browser_name}' bu platformda ({_OS}) desteklenmiyor."
            )

        engine_name = self._spec["engine"]
        exe         = self._spec["exe"]
        engine_obj  = getattr(self._pw, engine_name)

        if engine_name == "chromium":
            endpoint = _local_cdp_endpoint()
            try:
                await self._attach_over_cdp(endpoint)
                print(f"[Browser] Attached to local Chrome via CDP: {endpoint}")
                return
            except Exception as exc:
                self._clear_connection_state()
                print(
                    "[Browser] Local Chrome CDP attachment unavailable "
                    f"({type(exc).__name__}); attempting configured CDP launch"
                )
                if self.browser_name == "chrome":
                    if await self._launch_chrome_cdp_and_attach(endpoint):
                        return
                    raise RuntimeError(
                        "A Chrome CDP session was requested, but the local endpoint is "
                        f"unavailable at {endpoint}. Start Chrome with remote debugging "
                        "enabled, or explicitly opt in to an isolated CDP launch with "
                        "JARVIS_AUTO_LAUNCH_CHROME_CDP=true; automatic CDP launch is "
                        "disabled by default; no blank browser was opened."
                    ) from exc
                raise RuntimeError(
                    "Browser actions require the signed-in Chrome CDP session at "
                    f"{endpoint}; refusing to launch {self.browser_name}."
                ) from exc
            raise RuntimeError(
                f"Could not attach to signed-in Chrome at {endpoint}."
            )

        if engine_name == "firefox":
            profile = _firefox_profile_dir() or str(
                Path.home() / ".jarvis_profiles" / "firefox"
            )
            kwargs: dict = {
                "headless":    False,
                "slow_mo":     0,
                "viewport":    None,
                "no_viewport": True,
                "timeout":     25_000,
            }
            if exe:
                kwargs["executable_path"] = exe
            try:
                self._context = await engine_obj.launch_persistent_context(profile, **kwargs)
            except Exception as e:
                print(f"[Browser] Firefox real profile failed ({e}), using JARVIS profile")
                jarvis = str(Path.home() / ".jarvis_profiles" / "firefox_jarvis")
                Path(jarvis).mkdir(parents=True, exist_ok=True)
                self._context = await engine_obj.launch_persistent_context(jarvis, **kwargs)

            self._page = await self._adopt_page()
            print(f"[Browser] ✅ Firefox launched")
            return

        if engine_name == "webkit":
            safari_profile = str(Path.home() / ".jarvis_profiles" / "safari")
            Path(safari_profile).mkdir(parents=True, exist_ok=True)
            kwargs = {
                "headless":    False,
                "slow_mo":     0,
                "viewport":    None,
                "no_viewport": True,
                "timeout":     25_000,
            }
            self._context = await engine_obj.launch_persistent_context(safari_profile, **kwargs)
            self._page = await self._adopt_page()
            print(f"[Browser] ✅ Safari launched")
            return

        raise RuntimeError(
            "Browser actions require the signed-in Chrome CDP session at "
            f"{_CDP_ENDPOINT}; persistent automation profiles are disabled."
        )


    async def _get_page(self) -> Page:
        await self._launch()
        # If the adopted page closed, prefer another loaded tab before creating one.
        if self._page is None or self._page.is_closed():
            self._page = await self._adopt_page()
        if (
            self.resume_url
            and self._page.url in ("about:blank", "", None)
        ):
            resume_url, self.resume_url = self.resume_url, ""
            await self._page.goto(
                resume_url,
                wait_until="domcontentloaded",
                timeout=_NAVIGATION_TIMEOUT_MS,
            )
            if not await self._bring_page_to_front(self._page):
                raise RuntimeError("restored browser tab could not be brought to the foreground")
            ready, reason = await self._wait_for_page_ready(self._page)
            if not ready:
                raise RuntimeError(f"saved page could not be restored: {reason}")
        if not await self._bring_page_to_front(self._page):
            raise RuntimeError("active browser tab could not be brought to the foreground")
        return self._page

    async def _wait_for_page_ready(self, page: Page) -> tuple[bool, str]:
        try:
            await page.locator("body").wait_for(
                state="visible",
                timeout=_PAGE_READY_TIMEOUT_MS,
            )
        except Exception as exc:
            return False, f"document body did not become visible ({type(exc).__name__})"
        current_url = str(page.url or "")
        if not current_url.startswith(("http://", "https://")):
            return False, "browser did not reach an HTTP(S) page"
        title_reader = getattr(page, "title", None)
        if not callable(title_reader):
            return False, "page title could not be read"
        try:
            title = str(await title_reader() or "").strip()
        except Exception as exc:
            return False, f"page title could not be read ({type(exc).__name__})"
        return True, (
            f"document body is visible; title={title[:120]!r}; url={current_url[:300]}"
        )

    @staticmethod
    async def _type_and_verify(locator, text: str, *, clear_first: bool, delay: int) -> bool:
        read_value = (
            '(element) => ("value" in element ? element.value : '
            '(element.innerText || element.textContent || ""))'
        )
        before = str(await locator.evaluate(read_value) or "")
        if clear_first:
            await locator.clear()
        await locator.type(text, delay=delay)
        after = str(await locator.evaluate(read_value) or "")
        expected = str(text) if clear_first else before + str(text)
        return after == expected

    async def _navigate_and_verify(
        self,
        page: Page,
        url: str,
        *,
        previous_url: str,
        action: str = "go_to",
    ) -> str:
        navigation_timed_out = False
        try:
            await page.goto(
                url,
                wait_until="domcontentloaded",
                timeout=_NAVIGATION_TIMEOUT_MS,
            )
        except PlaywrightTimeout:
            navigation_timed_out = True
        except Exception as exc:
            return outcome.failed(
                "browser_control",
                f"navigation failed ({type(exc).__name__})",
                operation=action,
                requested=url,
                verified=False,
                diagnostic=type(exc).__name__,
            )

        foregrounded = await self._bring_page_to_front(page)
        ready, readiness = await self._wait_for_page_ready(page)
        if not ready:
            await asyncio.sleep(0.15)
            ready, readiness = await self._wait_for_page_ready(page)
        if not foregrounded:
            foregrounded = await self._bring_page_to_front(page)
        actual_url = str(page.url or "")
        if not ready:
            return outcome.unverified(
                "browser_control",
                readiness,
                operation=action,
                requested=url,
                current_url=actual_url or None,
                verified=False,
                navigation_timed_out=navigation_timed_out,
            )
        if actual_url == previous_url and actual_url != url:
            return outcome.unverified(
                "browser_control",
                "the requested navigation did not change the page URL",
                operation=action,
                requested=url,
                current_url=actual_url,
                verified=False,
                navigation_timed_out=navigation_timed_out,
            )

        if not foregrounded:
            return outcome.unverified(
                "browser_control",
                "the page loaded, but the active browser tab could not be brought to the foreground",
                operation=action,
                requested=url,
                current_url=actual_url,
                verified=False,
                readiness=readiness,
                navigation_timed_out=navigation_timed_out,
                diagnostic="bring_to_front_failed",
            )
        return outcome.done(
            "browser_control",
            operation=action,
            requested=url,
            opened=actual_url,
            redirected=actual_url != url,
            profile=self.profile_kind or "automation",
            verified=True,
            readiness=readiness,
            navigation_timed_out=navigation_timed_out,
        )

    async def go_to(self, url: str) -> str:
        url      = _normalize_url(url)
        page     = await self._get_page()
        previous_url = str(page.url or "")
        return await self._navigate_and_verify(
            page,
            url,
            previous_url=previous_url,
        )

    async def search(self, query: str, engine: str = "google") -> str:
        base = _SEARCH_ENGINES.get(engine.lower(), _SEARCH_ENGINES["google"])
        return await self.go_to(base + query.replace(" ", "+"))

    @staticmethod
    async def _click_state(
        page: Page,
        *,
        timeout: float = _CLICK_STATE_READ_TIMEOUT_SECONDS,
    ) -> dict | None:
        try:
            state = await asyncio.wait_for(
                page.evaluate(
                    """() => ({
                        url: location.href,
                        title: document.title || "",
                        headings: Array.from(
                            document.querySelectorAll("h1,h2,[role=heading]")
                        ).map(node => (node.innerText || node.textContent || "").trim())
                            .filter(Boolean).slice(0, 8),
                        body: (document.body?.innerText || "").slice(0, 1200)
                    })"""
                ),
                timeout=max(0.01, timeout),
            )
            context = getattr(page, "context", None)
            pages = getattr(context, "pages", ()) if context is not None else ()
            state["pages"] = tuple(
                (str(candidate.url or ""),)
                for candidate in pages
                if not candidate.is_closed()
            )
            return state
        except Exception:
            return None

    async def _wait_for_click_state_change(
        self,
        page: Page,
        before: dict | None,
    ) -> tuple[dict | None, bool]:
        deadline = asyncio.get_running_loop().time() + _CLICK_STATE_TIMEOUT_SECONDS
        after = None
        while True:
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                return after, False
            after = await self._click_state(
                page,
                timeout=min(remaining, _CLICK_STATE_READ_TIMEOUT_SECONDS),
            )
            if self._click_state_changed(before, after):
                return after, True
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                return after, False
            await asyncio.sleep(min(0.1, remaining))

    @staticmethod
    def _click_state_changed(before: dict | None, after: dict | None) -> bool:
        if not before or not after:
            return False
        return any(
            before.get(key) != after.get(key)
            for key in ("url", "title", "headings", "body", "pages")
        )

    @staticmethod
    async def _first_visible_locator(locator, *, limit: int = 20):
        try:
            count = min(await locator.count(), limit)
            for index in range(count):
                candidate = locator.nth(index)
                if await candidate.is_visible():
                    return candidate
        except Exception:
            return None
        return None

    async def _resolve_click_target(self, page, selector: str | None, text: str | None):
        if selector:
            locator = await self._first_visible_locator(page.locator(selector))
            return locator, "selector"
        if not isinstance(text, str) or not text.strip():
            return None, None
        link_locator = await self._first_visible_locator(
            page.get_by_role("link", name=text.strip(), exact=False)
        )
        if link_locator is not None:
            return link_locator, "link_text"
        text_locator = await self._first_visible_locator(
            page.get_by_text(text.strip(), exact=False)
        )
        return text_locator, "text"

    @staticmethod
    async def _describe_locator(locator) -> str:
        if locator is None:
            return ""
        try:
            description = await locator.evaluate(
                """(el) => {
                    const labels = el.labels ? Array.from(el.labels).map(x => x.innerText || x.textContent || '') : [];
                    return [el.innerText, el.textContent, el.getAttribute('aria-label'),
                        el.getAttribute('title'), el.getAttribute('placeholder'),
                        el.getAttribute('name'), el.getAttribute('id'),
                        el.getAttribute('role'), el.getAttribute('type'), ...labels]
                        .filter(Boolean).join(' ');
                }"""
            )
        except Exception:
            return ""
        return str(description or "")[:600]

    async def _first_visible_attribute_match(
        self,
        locator,
        attribute: str,
        description: str,
        *,
        limit: int = 30,
    ):
        try:
            count = min(await locator.count(), limit)
        except Exception:
            return None
        needle = description.casefold().strip()
        if not needle:
            return None
        for index in range(count):
            candidate = locator.nth(index)
            try:
                if (
                    await candidate.is_visible()
                    and needle in str(await candidate.get_attribute(attribute) or "").casefold()
                ):
                    return candidate
            except Exception:
                continue
        return None

    async def _resolve_smart_input(self, page, description: str):
        if not isinstance(description, str) or not description.strip():
            return None, None
        description = description.strip()
        candidates = (
            ("placeholder", lambda: page.get_by_placeholder(description, exact=False)),
            ("label", lambda: page.get_by_label(description, exact=False)),
            (
                "role",
                lambda: page.get_by_role(
                    "textbox", name=description, exact=False,
                ),
            ),
            (
                "searchbox",
                lambda: page.get_by_role(
                    "searchbox", name=description, exact=False,
                ),
            ),
            (
                "combobox",
                lambda: page.get_by_role(
                    "combobox", name=description, exact=False,
                ),
            ),
        )
        for method, make_locator in candidates:
            try:
                visible = await self._first_visible_locator(make_locator())
            except Exception:
                continue
            if visible is not None:
                return visible, method

        for attribute in ("name", "id"):
            try:
                visible = await self._first_visible_attribute_match(
                    page.locator(f"[{attribute}]"),
                    attribute,
                    description,
                )
            except Exception:
                continue
            if visible is not None:
                return visible, attribute
        return None, None

    async def _resolve_input_target(self, page, target: str):
        if not isinstance(target, str) or not target.strip():
            return None, None
        target = target.strip()
        try:
            visible = await self._first_visible_locator(page.locator(target))
        except Exception:
            visible = None
        if visible is not None:
            return visible, "selector"
        return await self._resolve_smart_input(page, target)

    async def _resolve_form_choice(self, page, field_name: str, field_value):
        try:
            choices = page.locator('input[type="radio"], input[type="checkbox"]')
            count = min(await choices.count(), 100)
        except Exception:
            return None, None

        field_key = str(field_name).strip().casefold()
        value_key = (
            str(field_value).strip().casefold()
            if not isinstance(field_value, bool) and field_value is not None
            else ""
        )
        bool_value = field_value if isinstance(field_value, bool) else None
        if isinstance(field_value, str):
            normalized = field_value.strip().casefold()
            if normalized in {"true", "yes", "checked", "on", "1"}:
                bool_value = True
            elif normalized in {"false", "no", "unchecked", "off", "0"}:
                bool_value = False

        for index in range(count):
            candidate = choices.nth(index)
            try:
                if not await candidate.is_visible():
                    continue
                input_type = str(
                    await candidate.get_attribute("type") or ""
                ).casefold()
                if input_type not in {"radio", "checkbox"}:
                    continue
                value = str(await candidate.get_attribute("value") or "").casefold()
                name = str(await candidate.get_attribute("name") or "").casefold()
                element_id = str(await candidate.get_attribute("id") or "").casefold()
                labels = str(await candidate.evaluate(
                    """el => [
                        ...(el.labels ? Array.from(el.labels).map(label =>
                            label.innerText || label.textContent || '') : []),
                        el.getAttribute('aria-label') || '',
                        el.getAttribute('title') || ''
                    ].filter(Boolean).join(' ')"""
                ) or "").casefold()
            except Exception:
                continue

            field_match = bool(field_key) and any(
                field_key == identity or field_key in identity
                for identity in (name, element_id, labels)
                if identity
            )
            option_match = bool(value_key) and (
                value_key == value or value_key in labels
            )
            key_is_option = bool(field_key) and (
                field_key == value or field_key in labels
            )
            if input_type == "radio":
                if (field_match and option_match) or (
                    key_is_option and (not value_key or value_key == value)
                ):
                    return candidate, "radio"
            elif (
                (field_match and bool_value is not None)
                or (key_is_option and bool_value is True)
                or (field_match and option_match)
            ):
                return candidate, "checkbox"
        return None, None

    async def describe_action_target(self, action: str, params: dict) -> str:
        """Return labels from the visible DOM target, never from unrelated page text."""
        page = await self._get_page()
        locators = []
        if action == "click":
            locator, _method = await self._resolve_click_target(
                page, params.get("selector"), params.get("text"),
            )
            if locator is not None:
                locators.append(locator)
        elif action == "smart_click":
            description = str(params.get("description") or "")
            for role in ("button", "link", "menuitem", "tab"):
                locator = await self._first_visible_locator(
                    page.get_by_role(role, name=description)
                )
                if locator is not None:
                    locators.append(locator)
                    break
            if not locators:
                locator = await self._first_visible_locator(
                    page.get_by_text(description, exact=False)
                )
                if locator is not None:
                    locators.append(locator)
        elif action == "type":
            selector = params.get("selector")
            if selector:
                locator, _method = await self._resolve_input_target(page, selector)
                if locator is not None:
                    locators.append(locator)
        elif action == "smart_type":
            description = str(params.get("description") or "")
            locator, _method = await self._resolve_input_target(page, description)
            if locator is not None:
                locators.append(locator)
        elif action == "fill_form":
            fields = params.get("fields")
            if isinstance(fields, dict):
                for selector in fields:
                    locator, _method = await self._resolve_input_target(page, selector)
                    if locator is not None:
                        locators.append(locator)
        elif action == "press":
            try:
                details = await page.evaluate(
                    """() => {
                        const el = document.activeElement;
                        if (!el) return '';
                        const labels = el.labels ? Array.from(el.labels).map(x => x.innerText || x.textContent || '') : [];
                        const form = el.form;
                        const submits = form ? Array.from(form.querySelectorAll('button[type=submit],input[type=submit]'))
                            .map(x => x.innerText || x.value || x.getAttribute('aria-label') || x.title || '') : [];
                        return [el.innerText, el.getAttribute('aria-label'), el.getAttribute('placeholder'),
                            el.getAttribute('name'), el.getAttribute('id'), ...labels, ...submits]
                            .filter(Boolean).join(' ');
                    }"""
                )
                return str(details or "")[:600]
            except Exception:
                return ""
        descriptions = [
            await self._describe_locator(locator)
            for locator in locators
        ]
        return " ".join(part for part in descriptions if part)

    async def click(self, selector: str = None, text: str = None) -> str:
        target = selector or text
        try:
            page = await self._get_page()
        except Exception as exc:
            return outcome.failed(
                "browser_control",
                f"click could not access the browser page ({type(exc).__name__}: {exc})",
                operation="click",
                target=target,
                verified=False,
                diagnostic=type(exc).__name__,
            )
        previous = await self._click_state(page)
        navigation_timeout_set = False
        try:
            if hasattr(page, "set_default_navigation_timeout"):
                page.set_default_navigation_timeout(_CLICK_NAVIGATION_TIMEOUT_MS)
                navigation_timeout_set = True
            locator, match_method = await self._resolve_click_target(page, selector, text)
            if locator is None:
                return outcome.failed(
                    "browser_control",
                    "no visible link or element matched the requested click target",
                    operation="click",
                    target=target,
                    current_url=str(page.url or ""),
                    verified=False,
                    diagnostic="target_not_found_or_not_visible",
                )
            await locator.click(timeout=_CLICK_ACTION_TIMEOUT_MS)
        except PlaywrightTimeout:
            after, changed = await self._wait_for_click_state_change(page, previous)
            return outcome.unverified(
                "browser_control",
                (
                    "click timed out after an observable page change; the click "
                    "itself is not confirmed"
                    if changed
                    else "click timed out and no page-state change was observed"
                ),
                operation="click",
                target=target,
                state_changed=changed,
                current_url=(after or {}).get("url"),
                verified=False,
                diagnostic="TimeoutError",
            )
        except Exception as exc:
            after, changed = await self._wait_for_click_state_change(page, previous)
            return outcome.unverified(
                "browser_control",
                (
                    f"click raised {type(exc).__name__} after a page-state change; "
                    f"the result remains unconfirmed ({exc})"
                    if changed
                    else f"click could not be completed ({type(exc).__name__}: {exc})"
                ),
                operation="click",
                target=target,
                state_changed=changed,
                current_url=(after or {}).get("url"),
                verified=False,
                diagnostic=type(exc).__name__,
            )
        finally:
            if navigation_timeout_set:
                # Restore Playwright's standard navigation deadline after
                # bounding any navigation triggered by this click.
                try:
                    page.set_default_navigation_timeout(_NAVIGATION_TIMEOUT_MS)
                except Exception as exc:
                    print(
                        "[Browser] Could not restore navigation timeout after "
                        f"click: {type(exc).__name__}"
                    )

        after, changed = await self._wait_for_click_state_change(page, previous)
        if not changed:
            return outcome.unverified(
                "browser_control",
                "the click completed, but no URL, title, heading, page-text, or tab change was observed",
                operation="click",
                target=target,
                match_method=match_method,
                state_changed=False,
                current_url=(after or {}).get("url"),
                verified=False,
            )
        return outcome.done(
            "browser_control",
            operation="click",
            target=target,
            match_method=match_method,
            state_changed=True,
            current_url=(after or {}).get("url"),
            verified=True,
            method="post_click_page_state",
        )

    async def type_text(self, selector: str = None, text: str = "",
                        clear_first: bool = True) -> str:
        page = await self._get_page()
        if not selector:
            return outcome.failed(
                "browser_control",
                "text entry requires an explicit DOM selector instead of an implicit focused field",
                operation="type",
                verified=False,
                grounding_required=True,
            )
        try:
            el, _method = await self._resolve_input_target(page, selector)
            if el is None:
                return outcome.failed(
                    "browser_control",
                    "no visible DOM input matched the requested selector or field label",
                    operation="type",
                    target=selector,
                    current_url=str(page.url or ""),
                    verified=False,
                    grounding_required=True,
                    diagnostic="target_not_found_or_not_visible",
                )
            if not await self._type_and_verify(
                el,
                text,
                clear_first=clear_first,
                delay=50,
            ):
                return outcome.unverified(
                    "browser_control",
                    "the requested text was not present in the target field after typing",
                    operation="type",
                    verified=False,
                )
            return outcome.done(
                "browser_control",
                operation="type",
                typed=True,
                verified=True,
                method="field_value_readback",
            )
        except Exception as exc:
            return outcome.unverified(
                "browser_control",
                f"text entry failed ({type(exc).__name__})",
                operation="type",
                verified=False,
                diagnostic=type(exc).__name__,
            )

    async def scroll(self, direction: str = "down", amount: int = 500) -> str:
        page = self._page
        if not (
            self._connected_over_cdp
            and page is not None
            and not page.is_closed()
        ):
            if not _focus_native_chrome():
                return outcome.failed(
                    "browser_control",
                    "Chrome is not running or could not be focused; no scroll was sent.",
                    operation="scroll",
                    direction=direction,
                    verified=False,
                    diagnostic="chrome_not_focusable",
                )
            try:
                from actions import computer_control

                if direction in {"up", "down"}:
                    pages = max(1, round(abs(int(amount)) / 600))
                    key = "pageup" if direction == "up" else "pagedown"
                    for _ in range(pages):
                        computer_control._press(key)
                elif direction in {"left", "right"}:
                    notches = max(1, round(abs(int(amount)) / 120))
                    computer_control._scroll(direction=direction, amount=notches)
                else:
                    return outcome.failed(
                        "browser_control",
                        f"unsupported scroll direction: {direction}",
                        operation="scroll",
                        direction=direction,
                        verified=False,
                    )
            except (TypeError, ValueError, OverflowError) as exc:
                return outcome.failed(
                    "browser_control",
                    f"invalid scroll amount ({type(exc).__name__})",
                    operation="scroll",
                    direction=direction,
                    verified=False,
                    diagnostic=type(exc).__name__,
                )
            except Exception as exc:
                return outcome.failed(
                    "browser_control",
                    f"native Chrome scroll failed ({type(exc).__name__})",
                    operation="scroll",
                    direction=direction,
                    verified=False,
                    diagnostic=type(exc).__name__,
                )
            return outcome.unverified(
                "browser_control",
                "native scroll input was sent, but the resulting page position could not be read back",
                operation="scroll",
                direction=direction,
                amount=amount,
                verified=False,
                method="native_chrome_scroll",
            )
        try:
            delta = int(amount)
            if direction not in {"up", "down", "left", "right"}:
                return outcome.failed(
                    "browser_control",
                    f"unsupported scroll direction: {direction}",
                    operation="scroll",
                    direction=direction,
                    verified=False,
                )
            before = await page.evaluate(
                "() => ({x: window.scrollX, y: window.scrollY})"
            )
            dx = delta if direction == "right" else -delta if direction == "left" else 0
            dy = delta if direction == "down" else -delta if direction == "up" else 0
            await page.mouse.wheel(dx, dy)
            coordinate = "x" if direction in {"left", "right"} else "y"
            deadline = (
                asyncio.get_running_loop().time()
                + _SCROLL_VERIFY_TIMEOUT_SECONDS
            )
            moved = False
            while True:
                try:
                    after = await page.evaluate(
                        "() => ({x: window.scrollX, y: window.scrollY})"
                    )
                except Exception:
                    return outcome.unverified(
                        "browser_control",
                        "scroll input was sent, but the resulting page position could not be read back",
                        operation="scroll",
                        direction=direction,
                        verified=False,
                        method="playwright_scroll_readback",
                    )
                if after.get(coordinate) != before.get(coordinate):
                    moved = True
                    break
                remaining = deadline - asyncio.get_running_loop().time()
                if remaining <= 0:
                    break
                await asyncio.sleep(
                    min(_SCROLL_VERIFY_POLL_INTERVAL_SECONDS, remaining)
                )
            if not moved:
                return outcome.unverified(
                    "browser_control",
                    "scroll input completed, but no change in the requested scroll position was observed before the verification deadline",
                    operation="scroll",
                    direction=direction,
                    verified=False,
                    method="playwright_scroll_readback",
                )
            return outcome.done(
                "browser_control",
                operation="scroll",
                direction=direction,
                verified=True,
                method="playwright_scroll_readback",
            )
        except (TypeError, ValueError, OverflowError) as exc:
            return outcome.failed(
                "browser_control",
                f"invalid scroll amount ({type(exc).__name__}): {exc}",
                operation="scroll",
                direction=direction,
                verified=False,
                diagnostic=type(exc).__name__,
            )
        except Exception as exc:
            return outcome.failed(
                "browser_control",
                f"scroll failed ({type(exc).__name__}): {exc}",
                operation="scroll",
                direction=direction,
                verified=False,
                diagnostic=type(exc).__name__,
            )

    async def press(self, key: str) -> str:
        page = await self._get_page()
        try:
            await page.keyboard.press(key)
            return outcome.done(
                "browser_control",
                operation="press",
                key=key,
                verified=True,
                method="playwright_input",
            )
        except Exception as exc:
            return outcome.unverified(
                "browser_control",
                f"key action result could not be confirmed ({type(exc).__name__})",
                operation="press",
                key=key,
                verified=False,
                diagnostic=type(exc).__name__,
            )

    async def get_text(self) -> str:
        page = await self._get_page()
        try:
            text = await page.inner_text("body")
            return text[:4_000]
        except Exception as exc:
            return outcome.failed(
                "browser_control",
                f"page text could not be read ({type(exc).__name__})",
                operation="get_text",
                verified=False,
                diagnostic=type(exc).__name__,
            )

    async def get_url(self) -> str:
        try:
            page = await self._get_page()
            return str(page.url)
        except Exception as exc:
            return outcome.failed(
                "browser_control",
                f"page URL could not be read ({type(exc).__name__})",
                operation="get_url",
                verified=False,
                diagnostic=type(exc).__name__,
            )

    async def fill_form(self, fields: dict) -> str:
        page    = await self._get_page()
        if not isinstance(fields, dict) or not fields:
            return outcome.failed(
                "browser_control",
                "no form fields were provided",
                operation="fill_form",
                verified=False,
            )
        completed = []
        failed: list[dict[str, str]] = []
        for selector, value in fields.items():
            field_name = str(selector)
            try:
                choice, choice_type = await self._resolve_form_choice(
                    page,
                    field_name,
                    value,
                )
                if choice is not None:
                    if choice_type == "radio":
                        await choice.check()
                        expected_checked = True
                    else:
                        expected_checked = (
                            value if isinstance(value, bool)
                            else str(value).strip().casefold()
                            not in {"false", "no", "unchecked", "off", "0"}
                        )
                        if expected_checked:
                            await choice.check()
                        else:
                            await choice.uncheck()
                    if await choice.is_checked() != expected_checked:
                        failed.append({
                            "field": field_name,
                            "reason": "checked_state_mismatch",
                        })
                    else:
                        completed.append(field_name)
                    continue

                el, _method = await self._resolve_input_target(page, selector)
                if el is None:
                    failed.append({
                        "field": field_name,
                        "reason": "target_not_found_or_not_visible",
                    })
                    continue
                input_value = getattr(el, "input_value", None)
                if not callable(input_value):
                    failed.append({
                        "field": field_name,
                        "reason": "input_value_readback_unavailable",
                    })
                    continue
                before = str(await input_value() or "")
                await el.fill(str(value))
                after = str(await input_value() or "")
                if after != str(value):
                    failed.append({
                        "field": field_name,
                        "reason": (
                            "value_unchanged"
                            if after == before
                            else "value_mismatch"
                        ),
                    })
                    continue
                completed.append(field_name)
            except Exception as exc:
                failed.append({
                    "field": field_name,
                    "reason": type(exc).__name__,
                })
        if failed:
            return outcome.unverified(
                "browser_control",
                "one or more form fields could not be filled",
                operation="fill_form",
                completed_fields=len(completed),
                failed_fields=len(failed),
                field_diagnostics=json.dumps(failed, ensure_ascii=False),
                current_url=str(page.url or ""),
                verified=False,
            )
        return outcome.done(
            "browser_control",
            operation="fill_form",
            completed_fields=len(completed),
            verified=True,
            method="playwright_locators",
        )

    async def smart_click(self, description: str) -> str:
        try:
            page = await self._get_page()
        except Exception as exc:
            return outcome.failed(
                "browser_control",
                f"smart click could not access the browser page ({type(exc).__name__}: {exc})",
                operation="smart_click",
                target=description,
                verified=False,
                diagnostic=type(exc).__name__,
            )
        attempted = False
        diagnostics = []
        before = await self._click_state(page)

        async def click_and_verify(locator, role=None):
            await locator.click(timeout=5_000)
            after, changed = await self._wait_for_click_state_change(page, before)
            if changed:
                return outcome.done(
                    "browser_control",
                    operation="smart_click",
                    target=description,
                    role=role,
                    state_changed=True,
                    current_url=(after or {}).get("url"),
                    verified=True,
                    method="post_click_page_state",
                )
            return outcome.unverified(
                "browser_control",
                "the click was dispatched, but no observable page or tab change followed",
                operation="smart_click",
                target=description,
                role=role,
                state_changed=False,
                current_url=(after or {}).get("url"),
                verified=False,
            )

        for role in ("button", "link", "searchbox", "textbox", "menuitem", "tab"):
            try:
                loc = page.get_by_role(role, name=description)
                visible = await self._first_visible_locator(loc)
                if visible is not None:
                    attempted = True
                    return await click_and_verify(visible, role)
            except Exception as exc:
                diagnostics.append(f"{type(exc).__name__}: {exc}")
        for locator in (
            page.get_by_text(description, exact=False),
            page.get_by_placeholder(description, exact=False),
            page.locator(
                f'[alt*="{description}" i],[title*="{description}" i],'
                f'[aria-label*="{description}" i]'
            ),
        ):
            try:
                visible = await self._first_visible_locator(locator)
                if visible is None:
                    continue
                attempted = True
                return await click_and_verify(visible)
            except Exception as exc:
                diagnostics.append(f"{type(exc).__name__}: {exc}")
        if attempted:
            return outcome.unverified(
                "browser_control",
                "a matching element was found, but click completion was uncertain",
                operation="smart_click",
                target=description,
                verified=False,
                diagnostic="; ".join(diagnostics) or None,
            )
        return outcome.failed(
            "browser_control",
            "no visible page element matched the requested description",
            operation="smart_click",
            target=description,
            current_url=str(page.url or ""),
            verified=False,
            diagnostic=(
                "; ".join(diagnostics)
                if diagnostics
                else "target_not_found_or_not_visible"
            ),
        )

    async def smart_type(self, description: str, text: str) -> str:
        page = await self._get_page()
        el, method = await self._resolve_input_target(page, description)
        if el is not None:
            try:
                if not await self._type_and_verify(
                    el,
                    text,
                    clear_first=True,
                    delay=50,
                ):
                    return outcome.unverified(
                        "browser_control",
                        "the requested text was not present in the matching field after typing",
                        operation="smart_type",
                        target=description,
                        method=method,
                        verified=False,
                    )
            except Exception as exc:
                return outcome.unverified(
                    "browser_control",
                    f"text entry into the matching field was uncertain ({type(exc).__name__})",
                    operation="smart_type",
                    target=description,
                    method=method,
                    verified=False,
                    diagnostic=type(exc).__name__,
                )
            return outcome.done(
                "browser_control",
                operation="smart_type",
                target=description,
                method=method,
                verified=True,
            )
        return outcome.failed(
            "browser_control",
            "no visible input matched the placeholder, label, accessible name, name, or id",
            operation="smart_type",
            target=description,
            current_url=str(page.url or ""),
            verified=False,
            diagnostic="target_not_found_or_not_visible",
        )

    async def new_tab(self, url: str = "") -> str:
        page = await self._get_page()
        ctx  = page.context
        new  = await ctx.new_page()
        self._page = new
        if url:
            return await self.go_to(url)
        return outcome.done(
            "browser_control",
            operation="new_tab",
            verified=True,
            method="playwright_page_created",
        )

    async def close_tab(
        self,
        count: int = 1,
        tab_query: str | None = None,
    ) -> str:
        page = self._page
        if (
            self._connected_over_cdp
            and page
            and not page.is_closed()
            and count == 1
            and not tab_query
        ):
            ctx   = page.context
            try:
                await page.close()
            except Exception as exc:
                return outcome.failed(
                    "browser_control",
                    f"tab close failed ({type(exc).__name__}): {exc}",
                    operation="close_tab",
                    verified=False,
                    diagnostic=type(exc).__name__,
                )
            try:
                page_closed = page.is_closed()
                remaining = ctx.pages
            except Exception as exc:
                return outcome.unverified(
                    "browser_control",
                    f"tab close was requested, but closure could not be checked ({type(exc).__name__})",
                    operation="close_tab",
                    verified=False,
                    diagnostic=type(exc).__name__,
                )
            if not page_closed and page in remaining:
                return outcome.unverified(
                    "browser_control",
                    "the tab close request returned, but the tab remains open",
                    operation="close_tab",
                    verified=False,
                    diagnostic="page_still_open",
                )
            self._page = remaining[-1] if remaining else None
            return outcome.done(
                "browser_control",
                operation="close_tab",
                verified=True,
                method="playwright_page_closed",
            )
        if not _focus_native_chrome():
            return outcome.failed(
                "browser_control",
                "Chrome is not running or could not be focused; no tab was closed.",
                operation="close_tab",
                verified=False,
                diagnostic="chrome_not_focusable",
            )
        if tab_query:
            try:
                _native_tab_search(tab_query)
                active_title = _active_window_title()
                if not _tab_title_matches(tab_query, active_title):
                    return outcome.failed(
                        "browser_control",
                        f"Could not verify the '{tab_query}' tab is active; did not close the current tab.",
                        operation="close_tab",
                        verified=False,
                        diagnostic="tab_title_mismatch",
                    )
                _send_native_hotkey("ctrl", "w")
            except Exception as exc:
                return outcome.failed(
                    "browser_control",
                    f"native tab close failed ({type(exc).__name__}): {exc}",
                    operation="close_tab",
                    verified=False,
                    diagnostic=type(exc).__name__,
                )
            closed = 1
        else:
            try:
                close_count = max(1, int(count))
            except (TypeError, ValueError, OverflowError):
                return outcome.failed(
                    "browser_control",
                    "count must be a positive integer.",
                    operation="close_tab",
                    verified=False,
                )
            try:
                for index in range(close_count):
                    _send_native_hotkey("ctrl", "w")
                    if index + 1 < close_count:
                        _native_tab_delay()
            except Exception as exc:
                return outcome.failed(
                    "browser_control",
                    f"native tab close failed ({type(exc).__name__}): {exc}",
                    operation="close_tab",
                    verified=False,
                    diagnostic=type(exc).__name__,
                )
            closed = close_count
        return outcome.unverified(
            "browser_control",
            "the native close shortcut was sent, but tab closure was not verified",
            operation="close_tab",
            count=closed,
            tab_query=tab_query,
            verified=False,
            method="native_chrome_hotkey",
        )

    async def switch_tab(
        self,
        tab_query: str | None = None,
        direction: str | None = None,
    ) -> str:
        if not _focus_native_chrome():
            return outcome.failed(
                "browser_control",
                "Chrome is not running or could not be focused; no tab was switched.",
                operation="switch_tab",
                verified=False,
                diagnostic="chrome_not_focusable",
            )
        if tab_query:
            _native_tab_search(tab_query)
            active_title = _active_window_title()
            if not _tab_title_matches(tab_query, active_title):
                return outcome.failed(
                    "browser_control",
                    f"Could not verify switching to the '{tab_query}' tab.",
                    operation="switch_tab",
                    verified=False,
                    diagnostic="tab_title_mismatch",
                )
            return outcome.done(
                "browser_control",
                operation="switch_tab",
                tab_query=tab_query,
                verified=True,
                method="native_chrome_tab_search",
            )
        elif (direction or "").strip().casefold() in {"previous", "prev", "left"}:
            _send_native_hotkey("ctrl", "shift", "tab")
        else:
            _send_native_hotkey("ctrl", "tab")
        return outcome.done(
            "browser_control",
            operation="switch_tab",
            tab_query=tab_query,
            direction=direction,
            verified=False,
            method="native_chrome_hotkey",
        )

    async def screenshot(self, path: str = None) -> str:
        page = await self._get_page()
        try:
            save_path = validate_not_private(
                path or Path.home() / "Desktop" / "jarvis_screenshot.png"
            )
            await page.screenshot(path=save_path, full_page=False)
            return outcome.done(
                "browser_control",
                operation="screenshot",
                path=save_path,
                verified=True,
                method="playwright_screenshot",
            )
        except Exception as exc:
            return outcome.failed(
                "browser_control",
                f"screenshot failed ({type(exc).__name__})",
                operation="screenshot",
                verified=False,
                diagnostic=type(exc).__name__,
            )

    async def _history_navigation(self, operation: str, navigate) -> str:
        try:
            page = await self._get_page()
            previous_url = str(page.url or "")
            response = await navigate(page)
        except PlaywrightTimeout:
            return outcome.unverified(
                "browser_control",
                f"{operation} exceeded its navigation timeout; the page may have partially changed",
                operation=operation,
                current_url=str(page.url or ""),
                verified=False,
                diagnostic="TimeoutError",
            )
        except Exception as exc:
            return outcome.failed(
                "browser_control",
                f"{operation} failed ({type(exc).__name__}): {exc}",
                operation=operation,
                verified=False,
                diagnostic=type(exc).__name__,
            )
        if response is None and operation in {"back", "forward"}:
            return outcome.unverified(
                "browser_control",
                f"{operation} did not produce a navigation response",
                operation=operation,
                current_url=str(page.url or ""),
                verified=False,
            )
        foregrounded = await self._bring_page_to_front(page)
        ready, reason = await self._wait_for_page_ready(page)
        current_url = str(page.url or "")
        if not ready:
            return outcome.unverified(
                "browser_control",
                reason,
                operation=operation,
                current_url=current_url,
                verified=False,
            )
        if not foregrounded:
            return outcome.unverified(
                "browser_control",
                "the page changed, but the active browser tab could not be brought to the foreground",
                operation=operation,
                current_url=current_url,
                verified=False,
                diagnostic="bring_to_front_failed",
            )
        return outcome.done(
            "browser_control",
            operation=operation,
            previous_url=previous_url,
            current_url=current_url,
            verified=True,
            readiness=reason,
        )

    async def back(self) -> str:
        return await self._history_navigation(
            "back",
            lambda page: page.go_back(timeout=_NAVIGATION_TIMEOUT_MS),
        )

    async def forward(self) -> str:
        return await self._history_navigation(
            "forward",
            lambda page: page.go_forward(timeout=_NAVIGATION_TIMEOUT_MS),
        )

    async def reload(self) -> str:
        return await self._history_navigation(
            "reload",
            lambda page: page.reload(timeout=_NAVIGATION_TIMEOUT_MS),
        )

    async def close_browser(self) -> str:
        try:
            await self._async_close()
        except Exception as exc:
            return outcome.failed(
                "browser_control",
                f"browser session teardown failed ({type(exc).__name__}): {exc}",
                operation="close",
                browser=self.browser_name,
                verified=False,
                diagnostic=type(exc).__name__,
            )
        return outcome.unverified(
            "browser_control",
            "the Playwright session was disconnected, but the Chrome process/window was not closed or verified",
            operation="close",
            browser=self.browser_name,
            verified=False,
            method="playwright_session_disconnected",
        )

class _SessionRegistry:
    """Manages all active browser sessions."""

    def __init__(self):
        self._sessions:        dict[str, _BrowserSession] = {}
        self._active_browser:  str                        = ""
        self._lock             = threading.Lock()
        self._last_native_url: str                        = ""
        self._resume_urls: dict[str, str] = {}

    def has(self, browser_name: str | None = None) -> bool:
        """Is there an active automation session for this browser (or any)?"""
        with self._lock:
            if not browser_name:
                return bool(self._sessions)
            name = _ALIASES.get(browser_name.lower().strip(), browser_name.lower().strip())
            return name in self._sessions

    def note_native_url(self, url: str) -> None:
        self._last_native_url = url

    def pop_native_url(self) -> str:
        """Returns the last natively-opened URL once (consumed to avoid repeats)."""
        url, self._last_native_url = self._last_native_url, ""
        return url

    def _get_or_create(self, browser_name: str) -> _BrowserSession:
        with self._lock:
            if browser_name not in self._sessions:
                sess = _BrowserSession(browser_name)
                sess.resume_url = self._resume_urls.get(browser_name, "")
                sess.start()
                self._sessions[browser_name] = sess
                print(f"[Registry] New session: {browser_name}")
            return self._sessions[browser_name]

    def get(self, browser_name: str | None = None) -> _BrowserSession:
        if not browser_name:
            browser_name = self._active_browser or _detect_default_browser()
        browser_name = _ALIASES.get(browser_name.lower().strip(), browser_name.lower().strip())
        sess = self._get_or_create(browser_name)
        self._active_browser = browser_name
        return sess

    def switch(self, browser_name: str) -> str:
        browser_name = _ALIASES.get(browser_name.lower().strip(), browser_name.lower().strip())
        self._active_browser = browser_name
        return f"Selected browser → {browser_name} (it will start on the next browser action)."

    def close_one(self, browser_name: str) -> str:
        browser_name = _ALIASES.get(
            browser_name.lower().strip(), browser_name.lower().strip()
        )
        with self._lock:
            sess = self._sessions.pop(browser_name, None)
        if not sess:
            return outcome.unverified(
                "browser_control",
                f"no active automation session exists for {browser_name}; browser process/window state was not checked",
                operation="close",
                browser=browser_name,
                verified=False,
            )
        try:
            sess.close()
        except Exception as exc:
            with self._lock:
                self._sessions[browser_name] = sess
                self._active_browser = browser_name
            return outcome.failed(
                "browser_control",
                f"browser session teardown failed ({type(exc).__name__}): {exc}",
                operation="close",
                browser=browser_name,
                verified=False,
                diagnostic=type(exc).__name__,
            )
        self._resume_urls.pop(browser_name, None)
        if self._active_browser == browser_name:
            self._active_browser = ""
        return outcome.unverified(
            "browser_control",
            "the automation session was disconnected, but the browser process/window was not closed or verified",
            operation="close",
            browser=browser_name,
            verified=False,
            method="playwright_session_disconnected",
        )

    def finish_action(
        self,
        sess: _BrowserSession,
        *,
        collect: bool = False,
        preserve_url: bool = True,
    ) -> None:
        """Explicitly dispose a session and optionally preserve its last URL."""
        with self._lock:
            current = self._sessions.get(sess.browser_name)
            if current is sess:
                self._sessions.pop(sess.browser_name, None)
            if self._active_browser == sess.browser_name:
                self._active_browser = ""
        sess.close()
        if preserve_url and sess.last_url and sess.last_url not in ("about:blank", ""):
            self._resume_urls[sess.browser_name] = sess.last_url
        elif not preserve_url:
            self._resume_urls.pop(sess.browser_name, None)
        if collect:
            gc.collect()

    def close_all(self) -> str:
        with self._lock:
            names    = list(self._sessions.keys())
            sessions = list(self._sessions.values())
            self._sessions.clear()
            self._active_browser = ""
            self._resume_urls.clear()
        failures = []
        for s in sessions:
            try:
                s.close()
            except Exception as exc:
                failures.append(f"{s.browser_name}: {type(exc).__name__}: {exc}")
                with self._lock:
                    self._sessions[s.browser_name] = s
        if failures:
            return outcome.failed(
                "browser_control",
                "one or more browser session teardowns failed: " + "; ".join(failures),
                operation="close_all",
                browsers=", ".join(names) or "none",
                verified=False,
                diagnostic="session_teardown_failed",
            )
        return outcome.unverified(
            "browser_control",
            "automation sessions were disconnected, but browser processes/windows were not closed or verified",
            operation="close_all",
            browsers=", ".join(names) or "none",
            verified=False,
            method="playwright_session_disconnected",
        )

    def list_sessions(self) -> str:
        with self._lock:
            if not self._sessions:
                return "No active browser sessions."
            lines = []
            for name in self._sessions:
                marker = " ◀ active" if name == self._active_browser else ""
                lines.append(f"  • {name}{marker}")
            return "Open browsers:\n" + "\n".join(lines)


_registry = _SessionRegistry()


def _execute_browser_action(sess: _BrowserSession, action: str, params: dict) -> str:
    if action == "click":
        return sess.run(sess.click(params.get("selector"), params.get("text")))
    if action == "type":
        return sess.run(sess.type_text(
            params.get("selector"), params.get("text", ""),
            params.get("clear_first", True),
        ))
    if action == "scroll":
        return sess.run(sess.scroll(
            params.get("direction", "down"), int(params.get("amount", 500)),
        ))
    if action == "fill_form":
        return sess.run(sess.fill_form(params.get("fields", {})))
    if action == "smart_click":
        return sess.run(sess.smart_click(params.get("description", "")))
    if action == "smart_type":
        return sess.run(sess.smart_type(
            params.get("description", ""), params.get("text", ""),
        ))
    if action == "get_text":
        return sess.run(sess.get_text())
    if action == "get_url":
        return sess.run(sess.get_url())
    if action == "press":
        return sess.run(sess.press(params.get("key", "Enter")))
    if action == "close_tab":
        tab_query = params.get("tab_query") or params.get("query") or params.get("title")
        return sess.run(
            sess.close_tab(
                count=params.get("count", 1),
                tab_query=tab_query,
            )
        )
    if action == "switch_tab":
        tab_query = params.get("tab_query") or params.get("query") or params.get("title")
        return sess.run(
            sess.switch_tab(
                tab_query=tab_query,
                direction=params.get("direction"),
            )
        )
    if action == "screenshot":
        return sess.run(sess.screenshot(params.get("path")))
    if action == "back":
        return sess.run(sess.back())
    if action == "forward":
        return sess.run(sess.forward())
    if action == "reload":
        return sess.run(sess.reload())
    return f"Unknown browser action: '{action}'"


def browser_control(
    parameters:    dict = None,
    response=None,
    player=None,
    session_memory=None,
) -> str:
    params  = parameters or {}
    validate_parameter_paths(params)
    action  = params.get("action", "").lower().strip()
    browser = params.get("browser", "").lower().strip() or None
    result  = "Unknown action."

    if action == "switch":
        target = browser or params.get("target", "").lower().strip()
        if target != "chrome":
            result = outcome.failed(
                "browser_control",
                "Browser actions are restricted to the signed-in Chrome CDP session.",
                operation=action,
                requested_browser=target or None,
                browser="chrome",
                verified=False,
            )
        else:
            result = _registry.switch("chrome")
        _log(player, result)
        return result

    if action == "list_browsers":
        result = _registry.list_sessions()
        _log(player, result)
        return result

    if action == "close_all":
        result = _registry.close_all()
        _log(player, result)
        return result

    if action == "close":
        result = _registry.close_one("chrome")
        _log(player, result)
        return result

    # All browser actions use the signed-in Chrome instance on the local CDP port.
    browser = "chrome"
    if action in ("go_to", "search", "new_tab"):
        if action == "search" and params.get("use_cdp") is not True:
            engine = str(params.get("engine", "google")).lower()
            base_url = _SEARCH_ENGINES.get(engine, _SEARCH_ENGINES["google"])
            url = base_url + quote_plus(str(params.get("query", "")))
            result = _open_native(url, "chrome", new_tab=True)
            _log(player, result)
            return result
        if action in {"go_to", "new_tab"} and params.get("use_cdp") is not True:
            url = str(params.get("url", "") or "")
            if action == "new_tab" and url.strip().casefold() in {
                "",
                "about:blank",
                "chrome://newtab",
            } and _focus_native_chrome():
                _send_native_hotkey("ctrl", "t")
                result = outcome.done(
                    "browser_control",
                    operation="new_tab",
                    verified=False,
                    method="native_chrome_hotkey",
                )
                _log(player, result)
                return result
            result = _open_native(
                url,
                "chrome",
                new_tab=action == "new_tab",
            )
            _log(player, result)
            return result
        try:
            sess = _registry.get("chrome")
            if action == "search":
                result = sess.run(
                    sess.search(
                        params.get("query", ""),
                        params.get("engine", "google"),
                    ),
                    timeout=_BROWSER_ACTION_TIMEOUT_SECONDS,
                )
            elif action == "new_tab":
                result = sess.run(
                    sess.new_tab(params.get("url", "")),
                    timeout=_BROWSER_ACTION_TIMEOUT_SECONDS,
                )
            else:
                result = sess.run(
                    sess.go_to(params.get("url", "")),
                    timeout=_BROWSER_ACTION_TIMEOUT_SECONDS,
                )
        except concurrent.futures.TimeoutError:
            result = outcome.unverified(
                "browser_control",
                f"{action} exceeded the {_BROWSER_ACTION_TIMEOUT_SECONDS}-second action deadline",
                operation=action,
                browser="chrome",
                verified=False,
                diagnostic="TimeoutError",
            )
        except Exception as exc:
            result = outcome.failed(
                "browser_control",
                f"{action} could not be completed ({type(exc).__name__}): {exc}",
                operation=action,
                browser="chrome",
                verified=False,
                diagnostic=type(exc).__name__,
            )
        _log(player, result)
        return result

    # ── Interactive actions (click/type/read…) ───────────────────────────────
    # These require a physically controllable browser; the automation window
    # only opens here, and as soon as it opens it goes to the user's last
    # navigated page — it doesn't sit on a blank page.
    try:
        sess = _registry.get(browser)
    except Exception as exc:
        result = outcome.failed(
            "browser_control",
            f"signed-in Chrome CDP session could not be started ({type(exc).__name__}): {exc}",
            operation=action,
            browser="chrome",
            verified=False,
            diagnostic=type(exc).__name__,
        )
        _log(player, result)
        return result

    try:
        last = _registry.pop_native_url()
        if last:
            try:
                resume_result = sess.run(
                    sess.go_to(last),
                    timeout=_BROWSER_ACTION_TIMEOUT_SECONDS,
                )
            except concurrent.futures.TimeoutError:
                resume_result = outcome.unverified(
                    "browser_control",
                    "the last browser page could not be restored before the action deadline",
                    operation="resume",
                    verified=False,
                    diagnostic="TimeoutError",
                )
            except Exception as exc:
                resume_result = outcome.failed(
                    "browser_control",
                    f"the last browser page could not be restored ({type(exc).__name__})",
                    operation="resume",
                    verified=False,
                    diagnostic=type(exc).__name__,
                )
            if (
                not resume_result.startswith("status=done ")
                and "page_ready=true" not in resume_result
            ):
                result = resume_result
                _log(player, result)
                return result

        target_context = ""
        if action in {
            "click", "type", "fill_form", "smart_click", "smart_type", "press",
        }:
            target_context = sess.run(
                sess.describe_action_target(action, params),
                timeout=5,
            )
        if action == "click":
            action_target = " ".join(
                str(value) for value in (
                    params.get("selector"), params.get("text"),
                ) if value
            )
        elif action in {"smart_click", "smart_type"}:
            action_target = str(params.get("description") or "")
        elif action == "type":
            action_target = str(params.get("selector") or "")
        elif action == "fill_form":
            fields = params.get("fields")
            action_target = " ".join(fields) if isinstance(fields, dict) else ""
        else:
            action_target = ""
        intent = " ".join(
            part for part in (
                str(params.get("intent") or ""),
                action_target,
                str(target_context or ""),
            ) if part
        )
        shortcut_requires_confirmation = (
            is_destructive_shortcut(
                "press_key", {"key": params.get("key", "")},
            )
            if action == "press"
            else False
        )
        if (
            action in {"click", "type", "fill_form", "smart_click", "smart_type", "press"}
            and (
                has_consequential_intent(intent)
                or shortcut_requires_confirmation
            )
        ):
            pending = confirm.request(
                key=f"browser-{action}",
                title=f"Confirm browser {action.replace('_', ' ')}",
                detail=f"Target or intent: {intent[:240] or params.get('key') or action}",
                run=lambda: _run_confirmed_browser_action(
                    sess, action, params,
                ),
            )
            if pending.startswith("[CONFIRMATION_PENDING]"):
                _log(player, pending)
                return pending
            result = outcome.failed(
                "browser_control",
                pending,
                operation=action,
                verified=False,
            )
        else:
            result = _execute_browser_action(sess, action, params)

    except concurrent.futures.TimeoutError:
        result = outcome.unverified(
            "browser_control",
            f"{action} exceeded the {_BROWSER_ACTION_TIMEOUT_SECONDS}-second action deadline",
            operation=action,
            verified=False,
            diagnostic="TimeoutError",
        )
    except Exception as exc:
        result = outcome.failed(
            "browser_control",
            f"{action} could not be completed ({type(exc).__name__})",
            operation=action,
            verified=False,
            diagnostic=type(exc).__name__,
        )
    _log(player, result)
    return result


def _run_confirmed_browser_action(
    sess: _BrowserSession,
    action: str,
    params: dict,
) -> str:
    return _execute_browser_action(sess, action, params)


def _log(player, text: str):
    short = str(text)[:80]
    print(f"[Browser] {short}")
    if player:
        print(f"[Browser] {short[:80]}")          # terminal, not the HUD


# ── Tool declaration (auto-discovered by core/action_loader.py) ──────────────
TOOL = {
    "name": "browser_control",
    "description": (
        "Controls the web browser: open an address, search, click, type, "
        "scroll, read the page, manage tabs, go back and forward. "
        "FAST DEFAULT (zero extra LLM cost) for single, deterministic actions "
        "ONLY: opening Chrome, going to a URL or known site (e.g. Gmail, "
        "YouTube), opening/switching/closing tabs, reloading, scrolling, "
        "back/forward, or a single direct click/type on a known element. "
        "DO NOT use this tool for multi-step workflows, filtering by "
        "tag/category, sorting, searching inside a site for specific items, "
        "comparing across pages, logging in plus acting, or waiting for "
        "dynamically loaded content - route those directly to browser_agent. "
        "THIS TOOL OPENS THE BROWSER ITSELF. Never call open_app for the "
        "browser first - doing both can launch duplicate windows. 'Open Chrome "
        "and go to YouTube' is ONE call to this tool. Every browser action uses "
        "Simple go_to and new_tab requests open in the user's normal Chrome "
        "profile and do not require CDP. Set use_cdp=true only when a "
        "Playwright/DOM session is explicitly needed. CDP auto-launch is OFF "
        "unless JARVIS_AUTO_LAUNCH_CHROME_CDP=true is explicitly configured. "
        "If an explicitly requested CDP session is unavailable, report the "
        "actionable error; do not launch a blank browser or switch profiles. "
        "Read the structured status it returns. 'done' includes verified=true "
        "and means Playwright observed the target page URL and visible body "
        "or completed the specified page action; report the final URL, not an "
        "assumed one. Navigation waits for DOM content and visible body with "
        "bounded deadlines, never network-idle. 'unverified' means the action "
        "was requested but evidence was incomplete; state its reason. 'failed' "
        "means the action did not complete. Never claim success on either "
        "unverified or failed results. Ground clicks in visible DOM targets and "
        "text entry in visible selector/label fields; implicit focus is rejected. "
        "For scroll, report success only when a changed scroll position was read "
        "back; native scroll hotkeys without readback are unverified. For "
        "close_tab, report success only when Playwright verifies the tab closed; "
        "native close hotkeys are unverified. The close/close_all actions only "
        "disconnect JARVIS automation sessions and do not close or verify the "
        "Chrome process/window; never say the browser app is closed. Reload "
        "RuntimeErrors are failures, and uncertain post-navigation state is "
        "unverified. "
        "Consequential target labels/intents and destructive shortcuts require "
        "explicit HUD confirmation before the browser action runs."
    ),
    "brief": (
        "Controls the web browser: open a URL, navigate, click, read the page."
    ),
    "parameters": {
        "type": "OBJECT",
        "properties": {
            "action": {
                "type": "STRING",
                "description": "go_to | search | click | type | scroll | fill_form | smart_click | smart_type | get_text | get_url | press | new_tab | close_tab | switch_tab | screenshot | back | forward | reload | switch | list_browsers | close | close_all"
            },
            "browser": {
                "type": "STRING",
                "description": "Target browser: chrome | edge | firefox | opera | operagx | brave | vivaldi | safari. Omit to use the currently active browser."
            },
            "url": {
                "type": "STRING",
                "description": "URL for go_to / new_tab action"
            },
            "use_cdp": {
                "type": "BOOLEAN",
                "description": "Set true for go_to/new_tab only when the request explicitly needs a Playwright/DOM CDP session; otherwise open in the user's normal Chrome profile."
            },
            "query": {
                "type": "STRING",
                "description": "Search query, or tab title/name for close_tab or switch_tab"
            },
            "engine": {
                "type": "STRING",
                "description": "Search engine: google | bing | duckduckgo | yandex (default: google)"
            },
            "selector": {
                "type": "STRING",
                "description": "CSS selector for click/type; typing also accepts a visible human-readable input label"
            },
            "fields": {
                "type": "OBJECT",
                "description": "For fill_form, map visible CSS selectors or human-readable input labels to values"
            },
            "text": {
                "type": "STRING",
                "description": "Text to click or type"
            },
            "description": {
                "type": "STRING",
                "description": "Element description for smart_click/smart_type"
            },
            "intent": {
                "type": "STRING",
                "description": "User-requested purpose, used to identify consequential actions requiring confirmation"
            },
            "direction": {
                "type": "STRING",
                "description": "up | down for scroll"
            },
            "amount": {
                "type": "INTEGER",
                "description": "Scroll amount in pixels (default: 500)"
            },
            "count": {
                "type": "INTEGER",
                "description": "Number of tabs to close with close_tab (default: 1)"
            },
            "tab_query": {
                "type": "STRING",
                "description": "Tab title/name to find for close_tab or switch_tab; preferred over query"
            },
            "key": {
                "type": "STRING",
                "description": "Key name for press action (e.g. Enter, Escape, F5)"
            },
            "path": {
                "type": "STRING",
                "description": "Save path for screenshot"
            },
            "incognito": {
                "type": "BOOLEAN",
                "description": "Open in private/incognito mode"
            },
            "clear_first": {
                "type": "BOOLEAN",
                "description": "Clear field before typing (default: true)"
            }
        },
        "required": [
            "action"
        ]
    },
    "handler": browser_control,
}

import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest

from actions import browser_control


def test_browser_session_close_disposes_context_playwright_and_thread(monkeypatch):
    events = []

    class FakeContext:
        pages = []

        async def close(self):
            events.append("context.close")

    class FakePlaywright:
        async def stop(self):
            events.append("playwright.stop")

    class FakePage:
        url = "https://example.test/"

        def is_closed(self):
            return False

    async def fake_init(session):
        session._context = FakeContext()
        session._page = FakePage()
        session._pw = FakePlaywright()

    monkeypatch.setattr(browser_control._BrowserSession, "_async_init", fake_init)
    session = browser_control._BrowserSession("chrome")
    session.start()

    session.close()

    assert events == ["context.close", "playwright.stop"]
    assert session._context is None
    assert session._page is None
    assert session._pw is None
    assert session.last_url == "https://example.test/"
    assert session._thread is None


def _native_tab_test_session():
    session = object.__new__(browser_control._BrowserSession)
    session._page = None
    session._connected_over_cdp = False
    return session


def _mock_native_tab_helpers(monkeypatch, events):
    monkeypatch.setattr(browser_control, "_focus_native_chrome", lambda: True)
    monkeypatch.setattr(
        browser_control,
        "_send_native_hotkey",
        lambda *keys: events.append(("hotkey", *keys)),
    )
    monkeypatch.setattr(
        browser_control,
        "_send_native_text",
        lambda text: events.append(("type", text)),
    )
    monkeypatch.setattr(
        browser_control,
        "_send_native_key",
        lambda key: events.append(("press", key)),
    )
    monkeypatch.setattr(browser_control, "_native_tab_delay", lambda *_args: None)


def test_native_close_tab_sends_ctrl_w_when_page_is_none(monkeypatch):
    events = []
    _mock_native_tab_helpers(monkeypatch, events)

    result = asyncio.run(_native_tab_test_session().close_tab())

    assert "method=native_chrome_hotkey" in result
    assert events == [("hotkey", "ctrl", "w")]


def test_native_close_tab_repeats_ctrl_w_count_times(monkeypatch):
    events = []
    _mock_native_tab_helpers(monkeypatch, events)

    result = asyncio.run(_native_tab_test_session().close_tab(count=2))

    assert "count=2" in result
    assert events == [
        ("hotkey", "ctrl", "w"),
        ("hotkey", "ctrl", "w"),
    ]


def test_native_close_tab_searches_by_query_then_closes(monkeypatch):
    events = []
    _mock_native_tab_helpers(monkeypatch, events)
    monkeypatch.setattr(
        browser_control,
        "_active_window_title",
        lambda: "YouTube - Google Chrome",
    )

    result = asyncio.run(
        _native_tab_test_session().close_tab(tab_query="YouTube")
    )

    assert "method=native_chrome_hotkey" in result
    assert events == [
        ("hotkey", "ctrl", "shift", "a"),
        ("type", "YouTube"),
        ("press", "down"),
        ("press", "enter"),
        ("hotkey", "ctrl", "w"),
    ]


def test_native_close_tab_query_closes_only_when_active_title_matches(monkeypatch):
    events = []
    _mock_native_tab_helpers(monkeypatch, events)
    monkeypatch.setattr(
        browser_control,
        "_active_window_title",
        lambda: "YouTube - Google Chrome",
    )

    asyncio.run(_native_tab_test_session().close_tab(tab_query="YouTube"))

    assert events[-1] == ("hotkey", "ctrl", "w")


def test_native_close_tab_gmail_alias_matches_inbox_address_title(monkeypatch):
    events = []
    _mock_native_tab_helpers(monkeypatch, events)
    monkeypatch.setattr(
        browser_control,
        "_active_window_title",
        lambda: "Inbox (291) - user@gmail.com - Google Chrome",
    )

    result = asyncio.run(
        _native_tab_test_session().close_tab(tab_query="Gmail")
    )

    assert "method=native_chrome_hotkey" in result
    assert events[-1] == ("hotkey", "ctrl", "w")


def test_native_close_tab_query_refuses_title_mismatch(monkeypatch):
    events = []
    _mock_native_tab_helpers(monkeypatch, events)
    monkeypatch.setattr(
        browser_control,
        "_active_window_title",
        lambda: "Gmail - Google Chrome",
    )

    result = asyncio.run(
        _native_tab_test_session().close_tab(tab_query="YouTube")
    )

    assert "Could not verify the 'YouTube' tab is active" in result
    assert "diagnostic=tab_title_mismatch" in result
    assert ("hotkey", "ctrl", "w") not in events


def test_native_close_tab_gmail_alias_does_not_match_unrelated_title(monkeypatch):
    events = []
    _mock_native_tab_helpers(monkeypatch, events)
    monkeypatch.setattr(
        browser_control,
        "_active_window_title",
        lambda: "YouTube - Google Chrome",
    )

    result = asyncio.run(
        _native_tab_test_session().close_tab(tab_query="Gmail")
    )

    assert "Could not verify the 'Gmail' tab is active" in result
    assert "diagnostic=tab_title_mismatch" in result
    assert ("hotkey", "ctrl", "w") not in events


@pytest.mark.parametrize(
    ("direction", "expected_key"),
    [("down", "pagedown"), ("up", "pageup")],
)
def test_scroll_without_cdp_focus_chrome_and_send_page_key(
    monkeypatch,
    direction,
    expected_key,
):
    from actions import computer_control

    events = []
    monkeypatch.setattr(browser_control, "_focus_native_chrome", lambda: True)
    monkeypatch.setattr(
        computer_control,
        "_press",
        lambda key: events.append(("press", key)),
    )

    result = asyncio.run(
        _native_tab_test_session().scroll(direction=direction, amount=500)
    )

    assert "method=native_chrome_scroll" in result
    assert events == [("press", expected_key)]


def test_native_switch_tab_searches_by_query(monkeypatch):
    events = []
    _mock_native_tab_helpers(monkeypatch, events)
    monkeypatch.setattr(
        browser_control,
        "_active_window_title",
        lambda: "Inbox (291) - user@gmail.com - Google Chrome",
    )

    result = asyncio.run(
        _native_tab_test_session().switch_tab(tab_query="Gmail")
    )

    assert "method=native_chrome_tab_search" in result
    assert "verified=true" in result
    assert events == [
        ("hotkey", "ctrl", "shift", "a"),
        ("type", "Gmail"),
        ("press", "down"),
        ("press", "enter"),
    ]


def test_native_switch_tab_waits_after_typing_before_enter(monkeypatch):
    events = []
    monkeypatch.setattr(browser_control, "_focus_native_chrome", lambda: True)
    monkeypatch.setattr(
        browser_control,
        "_send_native_hotkey",
        lambda *keys: events.append(("hotkey", *keys)),
    )
    monkeypatch.setattr(
        browser_control,
        "_send_native_text",
        lambda text: events.append(("type", text)),
    )
    monkeypatch.setattr(
        browser_control,
        "_send_native_key",
        lambda key: events.append(("press", key)),
    )
    monkeypatch.setattr(
        browser_control,
        "_native_tab_delay",
        lambda duration: events.append(("wait", duration)),
    )
    monkeypatch.setattr(
        browser_control,
        "_active_window_title",
        lambda: "Inbox (291) - user@gmail.com - Google Chrome",
    )

    asyncio.run(_native_tab_test_session().switch_tab(tab_query="Gmail"))

    assert events == [
        ("hotkey", "ctrl", "shift", "a"),
        ("wait", 0.35),
        ("type", "Gmail"),
        ("wait", 0.3),
        ("press", "down"),
        ("wait", 0.1),
        ("press", "enter"),
        ("wait", 0.3),
    ]


def test_native_switch_tab_query_refuses_title_mismatch(monkeypatch):
    events = []
    _mock_native_tab_helpers(monkeypatch, events)
    monkeypatch.setattr(
        browser_control,
        "_active_window_title",
        lambda: "YouTube - Google Chrome",
    )

    result = asyncio.run(
        _native_tab_test_session().switch_tab(tab_query="Gmail")
    )

    assert "Could not verify switching to the 'Gmail' tab." in result
    assert "diagnostic=tab_title_mismatch" in result


def test_native_chrome_focus_returns_true_when_already_foreground(monkeypatch):
    from actions import computer_control

    calls = []
    monkeypatch.setattr(
        computer_control,
        "_focus_window",
        lambda _title: calls.append(True) or "status=failed",
    )
    monkeypatch.setattr(
        browser_control,
        "_WINDOW_ORACLE",
        SimpleNamespace(
            foreground_window=lambda: SimpleNamespace(
                title="Gmail - Google Chrome",
                process_name="chrome.exe",
            ),
            matches_target_identity=lambda title, process, target: (
                target.casefold() in title.casefold()
                or target.casefold() in process.casefold()
            ),
        ),
    )

    assert browser_control._focus_native_chrome() is True
    assert calls == []


def test_native_chrome_focus_rechecks_after_unverified_result(monkeypatch):
    from actions import computer_control

    calls = []
    foreground_reads = []

    def foreground():
        foreground_reads.append(True)
        if len(foreground_reads) == 1:
            return None
        return SimpleNamespace(
            title="Gmail - Google Chrome",
            process_name="chrome.exe",
        )

    monkeypatch.setattr(
        computer_control,
        "_focus_window",
        lambda _title: calls.append(True) or "status=unverified",
    )
    monkeypatch.setattr(
        browser_control,
        "_WINDOW_ORACLE",
        SimpleNamespace(
            foreground_window=foreground,
            matches_target_identity=lambda title, process, target: (
                target.casefold() in title.casefold()
                or target.casefold() in process.casefold()
            ),
        ),
    )

    assert browser_control._focus_native_chrome() is True
    assert calls == [True]
    assert len(foreground_reads) == 2


def test_native_switch_tab_supports_directional_hotkeys(monkeypatch):
    events = []
    _mock_native_tab_helpers(monkeypatch, events)

    asyncio.run(_native_tab_test_session().switch_tab(direction="previous"))
    asyncio.run(_native_tab_test_session().switch_tab(direction="next"))

    assert events == [
        ("hotkey", "ctrl", "shift", "tab"),
        ("hotkey", "ctrl", "tab"),
    ]


def test_attached_page_close_still_uses_playwright(monkeypatch):
    events = []

    class Context:
        pages = []

    class Page:
        context = Context()

        def is_closed(self):
            return False

        async def close(self):
            events.append("page.close")
            self.context.pages.remove(self)

    page = Page()
    page.context.pages = [page]
    session = _native_tab_test_session()
    session._page = page
    session._connected_over_cdp = True
    _mock_native_tab_helpers(
        monkeypatch,
        events,
    )

    result = asyncio.run(session.close_tab())

    assert "method=playwright_page_closed" in result
    assert events == ["page.close"]
    assert session._page is None


def test_tab_action_dispatch_forwards_count_and_query_alias():
    class Session:
        def run(self, coroutine):
            return asyncio.run(coroutine)

        async def close_tab(self, count=1, tab_query=None):
            return f"close:{count}:{tab_query}"

        async def switch_tab(self, tab_query=None, direction=None):
            return f"switch:{tab_query}:{direction}"

    session = Session()

    assert browser_control._execute_browser_action(
        session,
        "close_tab",
        {"count": 2, "title": "YouTube"},
    ) == "close:2:YouTube"
    assert browser_control._execute_browser_action(
        session,
        "switch_tab",
        {"query": "Gmail", "direction": "previous"},
    ) == "switch:Gmail:previous"


def test_browser_tool_schema_exposes_native_tab_controls():
    properties = browser_control.TOOL["parameters"]["properties"]
    action_description = properties["action"]["description"]

    assert "switch_tab" in action_description
    assert properties["count"]["type"] == "INTEGER"
    assert properties["query"]["type"] == "STRING"
    assert properties["tab_query"]["type"] == "STRING"


def test_registry_finishes_action_and_preserves_url_for_next_session(monkeypatch):
    sessions = []
    collected = []

    class FakeSession:
        def __init__(self, browser_name):
            self.browser_name = browser_name
            self.resume_url = ""
            self.last_url = "https://instagram.com/"
            self.closed = False

        def start(self):
            sessions.append(self)

        def close(self):
            self.closed = True

    monkeypatch.setattr(browser_control, "_BrowserSession", FakeSession)
    monkeypatch.setattr(browser_control.gc, "collect", lambda: collected.append(True))
    registry = browser_control._SessionRegistry()

    first = registry.get("chrome")
    registry.finish_action(first, collect=True)
    assert not registry.has("chrome")
    second = registry.get("chrome")

    assert first.closed
    assert second.resume_url == "https://instagram.com/"
    assert collected == [True]

    registry.close_one("chrome")
    assert second.closed
    assert "chrome" not in registry._resume_urls


def test_explicit_cdp_navigation_uses_chrome_cdp_session(monkeypatch):
    class Session:
        def __init__(self):
            self.urls = []

        def run(self, coroutine, timeout=None):
            assert timeout == browser_control._BROWSER_ACTION_TIMEOUT_SECONDS
            return asyncio.run(coroutine)

        async def go_to(self, url):
            self.urls.append(url)
            return "status=done action=browser_control verified=true"

    session = Session()

    class Registry:
        def get(self, browser):
            assert browser == "chrome"
            return session

    monkeypatch.setattr(browser_control, "_registry", Registry())
    monkeypatch.setattr(
        browser_control,
        "_open_native",
        lambda *_args: (_ for _ in ()).throw(
            AssertionError("native browser navigation must not be used")
        ),
    )
    monkeypatch.setattr(browser_control, "_log", lambda *_args: None)

    result = browser_control.browser_control({
        "action": "go_to",
        "browser": "edge",
        "url": "https://example.com",
        "use_cdp": True,
    })

    assert result == "status=done action=browser_control verified=true"
    assert session.urls == ["https://example.com"]


def test_native_search_opens_encoded_url_in_new_chrome_tab(monkeypatch):
    opened = []
    monkeypatch.setattr(
        browser_control,
        "_open_native",
        lambda url, browser, **kwargs: opened.append((url, browser, kwargs))
        or "Opened a new tab in chrome",
    )
    monkeypatch.setattr(
        browser_control,
        "_registry",
        SimpleNamespace(get=lambda *_args: (_ for _ in ()).throw(
            AssertionError("native search must not create a CDP session")
        )),
    )
    monkeypatch.setattr(browser_control, "_log", lambda *_args: None)

    result = browser_control.browser_control({
        "action": "search",
        "engine": "duckduckgo",
        "query": "jarvis local browser",
    })

    assert result == "Opened a new tab in chrome"
    assert opened == [(
        "https://duckduckgo.com/?q=jarvis+local+browser",
        "chrome",
        {"new_tab": True},
    )]


def test_simple_navigation_uses_native_chrome_without_cdp(monkeypatch):
    opened = []
    monkeypatch.setattr(
        browser_control,
        "_open_native",
        lambda url, browser, **kwargs: opened.append((url, browser, kwargs))
        or "Opened in chrome",
    )
    monkeypatch.setattr(
        browser_control,
        "_registry",
        SimpleNamespace(get=lambda *_args: (_ for _ in ()).throw(
            AssertionError("ordinary navigation must not create a CDP session")
        )),
    )
    monkeypatch.setattr(browser_control, "_log", lambda *_args: None)

    result = browser_control.browser_control({
        "action": "go_to",
        "url": "https://example.com",
    })

    assert result == "Opened in chrome"
    assert opened == [("https://example.com", "chrome", {"new_tab": False})]


def test_simple_new_tab_uses_native_chrome_new_tab_flag(monkeypatch):
    hotkeys = []
    monkeypatch.setattr(
        browser_control,
        "_focus_native_chrome",
        lambda: True,
    )
    monkeypatch.setattr(
        browser_control,
        "_send_native_hotkey",
        lambda *keys: hotkeys.append(keys),
    )
    monkeypatch.setattr(
        browser_control,
        "_open_native",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("a second Chrome process must not be spawned")
        ),
    )
    monkeypatch.setattr(browser_control, "_log", lambda *_args: None)

    result = browser_control.browser_control({"action": "new_tab"})

    assert "method=native_chrome_hotkey" in result
    assert hotkeys == [("ctrl", "t")]


@pytest.mark.parametrize("value", ["", "0", "false", "no", "off", "disabled"])
def test_chrome_cdp_auto_launch_is_opt_in(monkeypatch, value):
    if value:
        monkeypatch.setenv("JARVIS_AUTO_LAUNCH_CHROME_CDP", value)
    else:
        monkeypatch.delenv("JARVIS_AUTO_LAUNCH_CHROME_CDP", raising=False)

    assert browser_control._auto_launch_chrome_cdp_enabled() is False


def test_chrome_cdp_auto_launch_accepts_explicit_opt_in(monkeypatch):
    monkeypatch.setenv("JARVIS_AUTO_LAUNCH_CHROME_CDP", "true")

    assert browser_control._auto_launch_chrome_cdp_enabled() is True


def test_non_chrome_browser_switch_is_rejected(monkeypatch):
    monkeypatch.setattr(browser_control, "_log", lambda *_args: None)
    result = browser_control.browser_control({
        "action": "switch",
        "browser": "edge",
    })
    assert result.startswith("status=failed action=browser_control")
    assert "signed-in Chrome CDP session" in result


def test_browser_prompt_requires_structured_verified_results():
    root = Path(__file__).resolve().parents[1]
    prompt = (root / "core" / "prompt.txt").read_text(encoding="utf-8")
    assert "[BROWSER ACTIONS]" in prompt
    assert "status=done with verified=true" in prompt
    assert "do not ask the user to perform routine verification" in prompt


def test_navigation_brings_the_active_page_to_the_foreground():
    class Page:
        url = "about:blank"

        def __init__(self):
            self.foregrounded = 0

        async def goto(self, url, **_kwargs):
            self.url = url

        async def title(self):
            return "Example"

        async def bring_to_front(self):
            self.foregrounded += 1

        def locator(self, _selector):
            async def wait_for(**_kwargs):
                return None

            return SimpleNamespace(wait_for=wait_for)

    page = Page()
    session = object.__new__(browser_control._BrowserSession)
    session.profile_kind = "cdp"

    result = asyncio.run(session._navigate_and_verify(
        page,
        "https://example.test/",
        previous_url="about:blank",
    ))

    assert result.startswith("status=done action=browser_control")
    assert "verified=true" in result
    assert "Example" in result
    assert "https://example.test/" in result
    assert page.foregrounded == 1


def test_native_browser_fallback_verifies_matching_foreground_page_title(monkeypatch):
    class Oracle:
        available = True

        def capture_window_snapshot(self):
            page_window = SimpleNamespace(
                hwnd=25,
                title="Gemini",
                process_name="chrome.exe",
            )
            return SimpleNamespace(
                foreground_hwnd=25,
                windows={25: page_window},
            )

        @staticmethod
        def matches_target_identity(title, process_name, target):
            return target.casefold() in f"{title} {process_name}".casefold()

    monkeypatch.setattr(browser_control, "_WINDOW_ORACLE", Oracle())
    before = SimpleNamespace(windows={})

    result = browser_control._native_browser_fallback(
        before,
        "https://gemini.google.com",
    )

    assert result["verified"] is True
    assert result["method"] == "fallback_foreground_title"
    assert result["matched_title"] == "Gemini"
    assert result["new_hwnds"] == [25]


def test_chromium_attaches_to_cdp_and_adopts_a_loaded_tab(monkeypatch):
    class Page:
        def __init__(self, url, visibility="hidden"):
            self.url = url
            self.visibility = visibility
            self.foregrounded = 0

        def is_closed(self):
            return False

        async def evaluate(self, _script):
            return self.visibility

        async def bring_to_front(self):
            self.foregrounded += 1

    blank = Page("about:blank")
    background = Page("https://example.test/background")
    active = Page("https://example.test/active", "visible")

    class Context:
        pages = [blank, active, background]

    context = Context()
    browser = SimpleNamespace(contexts=[context])
    calls = []

    class Chromium:
        async def connect_over_cdp(self, endpoint, *, timeout):
            calls.append((endpoint, timeout))
            return browser

        async def launch_persistent_context(self, *_args, **_kwargs):
            raise AssertionError("CDP should be used when available")

    session = object.__new__(browser_control._BrowserSession)
    session.browser_name = "chrome"
    session._spec = {"engine": "chromium", "exe": None, "channel": "chrome"}
    session._pw = SimpleNamespace(chromium=Chromium())
    session._context = None
    session._page = None
    session._browser = None
    session._connected_over_cdp = False
    session.profile_kind = ""
    monkeypatch.setattr(
        browser_control,
        "_local_cdp_endpoint",
        lambda: "http://127.0.0.1:9222",
    )

    asyncio.run(session._launch())

    assert calls == [("http://127.0.0.1:9222", browser_control._CDP_CONNECT_TIMEOUT_MS)]
    assert session._browser is browser
    assert session._context is context
    assert session._page is active
    assert active.foregrounded == 1
    assert session.profile_kind == "cdp"
    assert session._connected_over_cdp is True


def test_cdp_cleanup_disconnects_without_closing_external_context():
    events = []

    class Context:
        async def close(self):
            events.append("context.close")

    class Page:
        url = "https://example.test/"

        def is_closed(self):
            return False

    class Playwright:
        async def stop(self):
            events.append("playwright.stop")

    session = object.__new__(browser_control._BrowserSession)
    session.browser_name = "chrome"
    session._context = Context()
    session._page = Page()
    session._browser = object()
    session._connected_over_cdp = True
    session._pw = Playwright()
    session.last_url = ""

    asyncio.run(session._async_close())

    assert events == ["playwright.stop"]
    assert session.last_url == "https://example.test/"
    assert session._context is None
    assert session._browser is None
    assert session._connected_over_cdp is False


def test_chromium_refuses_unauthenticated_fallback_when_cdp_is_unavailable(
    monkeypatch,
):
    calls = []
    class Chromium:
        async def connect_over_cdp(self, _endpoint, *, timeout):
            raise OSError("no local debugging endpoint")

        async def launch_persistent_context(self, *_args, **_kwargs):
            calls.append("persistent profile")
            raise AssertionError("isolated profiles are forbidden")

    session = object.__new__(browser_control._BrowserSession)
    session.browser_name = "chrome"
    session._spec = {"engine": "chromium", "exe": None, "channel": "chrome"}
    session._pw = SimpleNamespace(chromium=Chromium())
    session._context = None
    session._page = None
    session._browser = None
    session._connected_over_cdp = False
    session.profile_kind = ""
    monkeypatch.setattr(
        browser_control,
        "_local_cdp_endpoint",
        lambda: "http://127.0.0.1:9222",
    )
    monkeypatch.setattr(browser_control, "_auto_launch_chrome_cdp_enabled", lambda: False)
    with pytest.raises(RuntimeError, match="automatic CDP launch is disabled"):
        asyncio.run(session._launch())
    assert calls == []
    assert session._context is None


def test_chrome_auto_launches_detached_with_cdp_and_attaches(monkeypatch, tmp_path):
    class Page:
        url = "https://example.test/signed-in"

        def is_closed(self):
            return False

        async def evaluate(self, _script):
            return "visible"

    page = Page()
    context = SimpleNamespace(pages=[page])
    browser = SimpleNamespace(contexts=[context])
    connect_calls = []
    launched = {}

    class Chromium:
        async def connect_over_cdp(self, endpoint, *, timeout):
            connect_calls.append((endpoint, timeout))
            if len(connect_calls) == 1:
                raise OSError("CDP endpoint is offline")
            return browser

        async def launch_persistent_context(self, *_args, **_kwargs):
            raise AssertionError("CDP attachment should succeed")

    class Process:
        pid = 4321

        def poll(self):
            return None

    def fake_popen(command, **kwargs):
        launched["command"] = command
        launched["kwargs"] = kwargs
        return Process()

    async def no_wait(_seconds):
        return None

    monkeypatch.setattr(
        browser_control,
        "_local_cdp_endpoint",
        lambda: "http://127.0.0.1:9222",
    )
    monkeypatch.setattr(browser_control, "_find_chrome_executable", lambda: "C:\\Chrome\\chrome.exe")
    monkeypatch.setattr(browser_control, "_chrome_cdp_profile_dir", lambda: tmp_path / "ChromeDebugProfile")
    monkeypatch.setattr(browser_control.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(browser_control.asyncio, "sleep", no_wait)
    monkeypatch.setenv("JARVIS_AUTO_LAUNCH_CHROME_CDP", "true")
    session = object.__new__(browser_control._BrowserSession)
    session.browser_name = "chrome"
    session._spec = {"engine": "chromium", "exe": None, "channel": "chrome"}
    session._pw = SimpleNamespace(chromium=Chromium())
    session._context = None
    session._page = None
    session._browser = None
    session._connected_over_cdp = False
    session.profile_kind = ""
    session.last_url = ""

    asyncio.run(session._launch())

    command = launched["command"]
    assert command[0] == "C:\\Chrome\\chrome.exe"
    assert "--remote-debugging-port=9222" in command
    assert f"--user-data-dir={tmp_path / 'ChromeDebugProfile'}" in command
    assert launched["kwargs"]["creationflags"] == (
        getattr(browser_control.subprocess, "DETACHED_PROCESS", 0)
        | getattr(browser_control.subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    )
    assert len(connect_calls) == 2
    assert session._browser is browser
    assert session._context is context
    assert session._page is page
    assert session.profile_kind == "cdp"


def test_closed_cached_cdp_context_reconnects_before_next_navigation(monkeypatch):
    class ClosedContext:
        @property
        def pages(self):
            raise RuntimeError("browser closed unexpectedly")

    class Page:
        url = "https://example.test/old"

        def is_closed(self):
            return False

        async def evaluate(self, _script):
            return "visible"

        async def goto(self, url, **_kwargs):
            self.url = url

        async def title(self):
            return "Example"

        def locator(self, _selector):
            async def wait_for(**_kwargs):
                return None

            return SimpleNamespace(wait_for=wait_for)

    page = Page()
    context = SimpleNamespace(pages=[page])
    browser = SimpleNamespace(
        contexts=[context],
        is_connected=lambda: True,
    )
    calls = []

    class Chromium:
        async def connect_over_cdp(self, endpoint, *, timeout):
            calls.append((endpoint, timeout))
            return browser

    stale_page = SimpleNamespace(
        url="https://example.test/old",
        is_closed=lambda: False,
    )
    session = object.__new__(browser_control._BrowserSession)
    session.browser_name = "chrome"
    session._spec = {"engine": "chromium", "exe": None, "channel": "chrome"}
    session._pw = SimpleNamespace(chromium=Chromium())
    session._context = ClosedContext()
    session._page = stale_page
    session._browser = SimpleNamespace(is_connected=lambda: True)
    session._connected_over_cdp = True
    session.profile_kind = "cdp"
    session.resume_url = ""
    session.last_url = ""
    monkeypatch.setattr(
        browser_control,
        "_local_cdp_endpoint",
        lambda: "http://127.0.0.1:9222",
    )

    result = asyncio.run(session.go_to("https://example.test/new"))

    assert result.startswith("status=done action=browser_control")
    assert "verified=true" in result
    assert len(calls) == 1
    assert session._context is context
    assert session._page is page
    assert page.url == "https://example.test/new"


def test_chrome_launch_failure_does_not_fall_back_to_managed_chromium(monkeypatch):
    launches = []

    async def launch_unavailable(_session, _endpoint):
        return False

    class Chromium:
        async def connect_over_cdp(self, *_args, **_kwargs):
            raise OSError("CDP unavailable")

        async def launch_persistent_context(self, *_args, **_kwargs):
            launches.append("isolated")
            raise AssertionError("isolated profiles are forbidden")

    session = object.__new__(browser_control._BrowserSession)
    session.browser_name = "chrome"
    session._spec = {"engine": "chromium", "exe": None, "channel": "chrome"}
    session._pw = SimpleNamespace(chromium=Chromium())
    session._context = None
    session._page = None
    session._browser = None
    session._connected_over_cdp = False
    session.profile_kind = ""
    monkeypatch.setattr(
        browser_control,
        "_local_cdp_endpoint",
        lambda: "http://127.0.0.1:9222",
    )
    monkeypatch.setattr(browser_control, "_auto_launch_chrome_cdp_enabled", lambda: False)
    monkeypatch.setattr(
        browser_control._BrowserSession,
        "_launch_chrome_cdp_and_attach",
        launch_unavailable,
    )

    with pytest.raises(RuntimeError, match="automatic CDP launch is disabled"):
        asyncio.run(session._launch())

    assert launches == []


def test_navigation_type_and_readback_reuse_the_same_browser_session(monkeypatch):
    class Session:
        browser_name = "chrome"

        def __init__(self):
            self.page = SimpleNamespace(url="about:blank", value="")
            self.page_identity = id(self.page)
            self.steps = []

        def run(self, coroutine, timeout=None):
            return asyncio.run(coroutine)

        async def go_to(self, url):
            self.page.url = url
            self.steps.append(("navigate", id(self.page), self.page.url))
            return "status=done action=browser_control verified=true"

        async def describe_action_target(self, action, _params):
            assert action == "smart_type"
            return "Customer name"

        async def smart_type(self, _description, text):
            self.page.value = text
            self.steps.append(("type", id(self.page), self.page.value))
            return "status=done action=browser_control verified=true"

        async def get_text(self):
            self.steps.append(("readback", id(self.page), self.page.value))
            return f"Customer name: {self.page.value}"

    session = Session()

    class Registry:
        def has(self, _browser):
            return True

        def get(self, _browser):
            return session

        def pop_native_url(self):
            return ""

        def finish_action(self, *_args, **_kwargs):
            raise AssertionError("interactive browser actions must keep the session")

    monkeypatch.setattr(browser_control, "_registry", Registry())
    monkeypatch.setattr(browser_control, "_log", lambda *_args: None)

    navigated = browser_control.browser_control({
        "action": "go_to",
        "url": "https://example.test/form",
        "use_cdp": True,
    })
    typed = browser_control.browser_control({
        "action": "smart_type",
        "description": "Customer name",
        "text": "Ada",
    })
    readback = browser_control.browser_control({"action": "get_text"})

    assert navigated.startswith("status=done")
    assert typed.startswith("status=done")
    assert readback == "Customer name: Ada"
    assert [step[0] for step in session.steps] == ["navigate", "type", "readback"]
    assert {step[1] for step in session.steps} == {session.page_identity}
    assert session.steps[-1][2] == "Ada"


def test_browser_type_reports_success_only_after_field_value_readback():
    class Locator:
        value = "old"

        async def count(self):
            return 1

        def nth(self, _index):
            return self

        async def is_visible(self):
            return True

        async def evaluate(self, _script):
            return self.value

        async def clear(self):
            self.value = ""

        async def type(self, text, delay):
            self.value += text

    locator = Locator()
    page = SimpleNamespace(locator=lambda _selector: locator)
    session = object.__new__(browser_control._BrowserSession)

    async def get_page():
        return page

    session._get_page = get_page
    result = asyncio.run(session.type_text("input[name=query]", "term"))

    assert result.startswith("status=done action=browser_control")
    assert "verified=true" in result
    assert "term" not in result


def test_browser_type_rejects_an_implicit_focused_field():
    session = object.__new__(browser_control._BrowserSession)

    async def get_page():
        return SimpleNamespace()

    session._get_page = get_page
    result = asyncio.run(session.type_text(None, "unobserved"))

    assert result.startswith("status=failed action=browser_control")
    assert "grounding_required=true" in result


def test_missing_browser_input_target_reports_the_active_page_url():
    page = SimpleNamespace(url="https://example.test/form")
    session = object.__new__(browser_control._BrowserSession)

    async def get_page():
        return page

    async def resolve_target(_page, _description):
        return None, None

    session._get_page = get_page
    session._resolve_input_target = resolve_target
    result = asyncio.run(session.smart_type("Customer name", "Ada"))

    assert result.startswith("status=failed action=browser_control")
    assert "current_url=https://example.test/form" in result
    assert "target_not_found_or_not_visible" in result


def test_fill_form_resolves_a_case_insensitive_label_and_verifies_readback():
    class Locator:
        value = ""

        async def count(self):
            return 1

        def nth(self, _index):
            return self

        async def is_visible(self):
            return True

        async def evaluate(self, _script):
            return self.value

        async def input_value(self):
            return self.value

        async def fill(self, text):
            self.value = text

    field = Locator()

    class Page:
        def locator(self, selector):
            assert selector.casefold() == "customer name"
            return _empty_locator()

        def get_by_placeholder(self, _name, *, exact):
            assert exact is False
            return _empty_locator()

        def get_by_label(self, name, *, exact):
            assert exact is False
            return field if name.casefold() in "Customer name:".casefold() else _empty_locator()

        def get_by_role(self, role, *, name, exact):
            assert role == "textbox"
            assert exact is False
            return field if name.casefold() in "Customer name".casefold() else _empty_locator()

    async def get_page():
        return Page()

    session = object.__new__(browser_control._BrowserSession)
    session._get_page = get_page
    result = asyncio.run(
        session.fill_form({"CUSTOMER NAME": "Ada Lovelace"}),
    )

    assert result.startswith("status=done action=browser_control")
    assert "verified=true" in result
    assert field.value == "Ada Lovelace"


def test_fill_form_processes_text_fields_and_radio_choices_in_input_order():
    events = []

    class Choice:
        async def is_visible(self):
            return True

        async def get_attribute(self, name):
            return {
                "type": "radio",
                "value": "medium",
                "name": "size",
                "id": "size-medium",
            }.get(name)

        async def evaluate(self, _script):
            return "Medium"

        async def check(self):
            events.append("size")
            self.checked = True

        async def is_checked(self):
            return getattr(self, "checked", False)

    class ChoiceCollection:
        def __init__(self):
            self.choice = Choice()

        async def count(self):
            return 1

        def nth(self, _index):
            return self.choice

    class Input:
        def __init__(self, name):
            self.name = name
            self.value = ""

        async def input_value(self):
            return self.value

        async def fill(self, value):
            self.value = value
            events.append(self.name)

    inputs = {
        "Telephone": Input("telephone"),
        "Email": Input("email"),
        "Notes": Input("textarea"),
    }

    class Page:
        url = "https://example.test/registration"

        def locator(self, selector):
            assert selector == 'input[type="radio"], input[type="checkbox"]'
            return ChoiceCollection()

    session = object.__new__(browser_control._BrowserSession)

    async def get_page():
        return Page()

    async def resolve_input(_page, name):
        return inputs.get(name), "label"

    session._get_page = get_page
    session._resolve_input_target = resolve_input
    fields = {
        "size": "Medium",
        "Telephone": "+1 555 0100",
        "Email": "ada@example.test",
        "Notes": "Please call after noon",
    }

    result = asyncio.run(session.fill_form(fields))

    assert result.startswith("status=done action=browser_control")
    assert "verified=true" in result
    assert events == ["size", "telephone", "email", "textarea"]
    assert inputs["Telephone"].value == "+1 555 0100"
    assert inputs["Email"].value == "ada@example.test"
    assert inputs["Notes"].value == "Please call after noon"


def test_fill_form_returns_per_field_diagnostics_for_unchanged_input():
    class Input:
        async def input_value(self):
            return "old value"

        async def fill(self, _value):
            return None

    class Page:
        url = "https://example.test/form"

    session = object.__new__(browser_control._BrowserSession)

    async def get_page():
        return Page()

    async def resolve_choice(_page, _name, _value):
        return None, None

    async def resolve_input(_page, _name):
        return Input(), "label"

    session._get_page = get_page
    session._resolve_form_choice = resolve_choice
    session._resolve_input_target = resolve_input

    result = asyncio.run(session.fill_form({"Email": "new@example.test"}))

    assert result.startswith("status=unverified action=browser_control")
    assert "verified=false" in result
    assert "current_url=https://example.test/form" in result
    assert "value_unchanged" in result


def test_smart_type_falls_back_to_accessible_textbox_name():
    class Locator:
        value = ""

        async def count(self):
            return 1

        def nth(self, _index):
            return self

        async def is_visible(self):
            return True

        async def evaluate(self, _script):
            return self.value

        async def clear(self):
            self.value = ""

        async def type(self, text, delay):
            self.value += text

    field = Locator()

    class InvisibleLocator(Locator):
        async def is_visible(self):
            return False

    class Page:
        def locator(self, _selector):
            return _empty_locator()

        def get_by_placeholder(self, _name, *, exact):
            assert exact is False
            return _empty_locator()

        def get_by_label(self, _name, *, exact):
            assert exact is False
            return InvisibleLocator()

        def get_by_role(self, role, *, name, exact):
            assert role == "textbox"
            assert exact is False
            assert name == "CUSTOMER"
            return field

    async def get_page():
        return Page()

    session = object.__new__(browser_control._BrowserSession)
    session._get_page = get_page
    result = asyncio.run(session.smart_type("CUSTOMER", "Grace Hopper"))

    assert result.startswith("status=done action=browser_control")
    assert "method=role" in result
    assert field.value == "Grace Hopper"


def _empty_locator():
    class EmptyLocator:
        async def count(self):
            return 0

        def nth(self, _index):
            return self

    return EmptyLocator()


class _ClickPage:
    def __init__(self, click_effect):
        self.state = {
            "url": "https://example.test/",
            "title": "Before",
            "headings": ["Before"],
            "body": "before state",
        }
        self.click_effect = click_effect
        self.navigation_timeouts = []

    async def evaluate(self, _script):
        return dict(self.state)

    def set_default_navigation_timeout(self, timeout):
        self.navigation_timeouts.append(timeout)

    def get_by_role(self, role, **kwargs):
        assert role == "link"
        assert kwargs == {"name": "More information...", "exact": False}
        return _ClickLocator(self, self.click_effect)

    def get_by_text(self, text, **kwargs):
        raise AssertionError(f"text fallback should not be used for {text}")


class _ClickLocator:
    def __init__(self, page, click_effect):
        self.page = page
        self.click_effect = click_effect

    async def count(self):
        return 1

    def nth(self, _index):
        return self

    async def is_visible(self):
        return True

    async def click(self, timeout):
        assert timeout == browser_control._CLICK_ACTION_TIMEOUT_MS
        self.click_effect(self.page)


def _click_session(page):
    session = object.__new__(browser_control._BrowserSession)

    async def get_page():
        return page

    session._get_page = get_page
    return session


def test_click_timeout_without_observable_change_is_unverified(monkeypatch):
    monkeypatch.setattr(browser_control, "PlaywrightTimeout", TimeoutError)
    page = _ClickPage(lambda _page: (_ for _ in ()).throw(TimeoutError()))

    result = asyncio.run(_click_session(page).click(text="More information..."))

    assert result.startswith("status=unverified action=browser_control")
    assert "verified=false" in result
    assert "state_changed=false" in result
    assert "no page-state change was observed" in result
    assert page.navigation_timeouts == [
        browser_control._CLICK_NAVIGATION_TIMEOUT_MS,
        browser_control._NAVIGATION_TIMEOUT_MS,
    ]


def test_click_timeout_after_url_change_reports_uncertain_not_success(monkeypatch):
    monkeypatch.setattr(browser_control, "PlaywrightTimeout", TimeoutError)

    def redirect_then_timeout(page):
        page.state.update({
            "url": "https://example.test/details",
            "title": "Details",
            "headings": ["Details"],
            "body": "details page",
        })
        raise TimeoutError()

    result = asyncio.run(
        _click_session(_ClickPage(redirect_then_timeout)).click(
            text="More information..."
        )
    )

    assert result.startswith("status=unverified action=browser_control")
    assert "verified=false" in result
    assert "state_changed=true" in result
    assert "current_url=https://example.test/details" in result
    assert "after an observable page change" in result


def test_click_confirms_observable_post_click_page_change():
    def navigate(page):
        page.state.update({
            "url": "https://example.test/details",
            "title": "Details",
            "headings": ["Details"],
            "body": "details page",
        })

    page = _ClickPage(navigate)
    result = asyncio.run(
        _click_session(page).click(text="More information...")
    )

    assert result.startswith("status=done action=browser_control")
    assert "verified=true" in result
    assert "state_changed=true" in result
    assert "match_method=link_text" in result
    assert "current_url=https://example.test/details" in result


def test_click_without_any_observable_post_click_change_is_unverified():
    page = _ClickPage(lambda _page: None)
    result = asyncio.run(_click_session(page).click(text="More information..."))

    assert result.startswith("status=unverified action=browser_control")
    assert "verified=false" in result
    assert "state_changed=false" in result


def test_click_waits_briefly_for_delayed_heading_change():
    class DelayedPage(_ClickPage):
        def __init__(self):
            super().__init__(lambda _page: None)
            self.read_count = 0

        async def evaluate(self, _script):
            self.read_count += 1
            if self.read_count >= 3:
                self.state.update({
                    "title": "More information",
                    "headings": ["More information"],
                    "body": "more details loaded",
                })
            return dict(self.state)

    page = DelayedPage()
    result = asyncio.run(
        _click_session(page).click(text="More information...")
    )

    assert result.startswith("status=done action=browser_control")
    assert "verified=true" in result
    assert "state_changed=true" in result

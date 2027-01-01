import asyncio
from types import SimpleNamespace

import pytest

from actions import browser_control
from core import outcome


def test_close_all_reports_teardown_exception_as_failed():
    class Session:
        browser_name = "chrome"

        def close(self):
            raise RuntimeError("event loop did not stop")

    registry = browser_control._SessionRegistry()
    session = Session()
    registry._sessions["chrome"] = session

    result = registry.close_all()

    assert result.startswith("status=failed action=browser_control")
    assert "RuntimeError: event loop did not stop" in result
    assert registry._sessions["chrome"] is session


def test_close_all_does_not_claim_external_browser_closed():
    class Session:
        browser_name = "chrome"

        def close(self):
            return None

    registry = browser_control._SessionRegistry()
    registry._sessions["chrome"] = Session()

    result = registry.close_all()

    assert result.startswith("status=unverified action=browser_control")
    assert "processes/windows were not closed or verified" in result
    assert "status=done" not in result


def test_close_browser_reports_async_teardown_exception():
    session = object.__new__(browser_control._BrowserSession)
    session.browser_name = "chrome"

    async def fail_close():
        raise RuntimeError("context still attached")

    session._async_close = fail_close
    result = asyncio.run(session.close_browser())

    assert result.startswith("status=failed action=browser_control")
    assert "RuntimeError" in result
    assert "context still attached" in result


def test_click_runtime_error_is_unverified_with_reason():
    class Page:
        url = "https://example.test/"

        def set_default_navigation_timeout(self, _timeout):
            return None

    class Locator:
        async def click(self, timeout):
            assert timeout == browser_control._CLICK_ACTION_TIMEOUT_MS
            raise RuntimeError("renderer detached")

    page = Page()
    session = object.__new__(browser_control._BrowserSession)

    async def get_page():
        return page

    async def click_state(_page):
        return {"url": page.url}

    async def state_after(_page, _before):
        return {"url": page.url}, False

    async def resolve_target(*_args):
        return Locator(), "selector"

    session._get_page = get_page
    session._click_state = click_state
    session._wait_for_click_state_change = state_after
    session._resolve_click_target = resolve_target

    result = asyncio.run(session.click(selector="#target"))

    assert result.startswith("status=unverified action=browser_control")
    assert "RuntimeError" in result
    assert "renderer detached" in result
    assert "state_changed=false" in result


def test_scroll_runtime_error_is_failed():
    class Mouse:
        async def wheel(self, _x, _y):
            raise RuntimeError("page detached")

    class Page:
        mouse = Mouse()

        def is_closed(self):
            return False

        async def evaluate(self, _script):
            return {"x": 0, "y": 0}

    session = object.__new__(browser_control._BrowserSession)
    session._connected_over_cdp = True
    session._page = Page()

    result = asyncio.run(session.scroll(direction="down", amount=300))

    assert result.startswith("status=failed action=browser_control")
    assert "RuntimeError" in result
    assert "page detached" in result


def test_scroll_without_observed_position_change_is_unverified():
    class Mouse:
        async def wheel(self, _x, _y):
            return None

    class Page:
        mouse = Mouse()

        def __init__(self):
            self.reads = 0

        def is_closed(self):
            return False

        async def evaluate(self, _script):
            self.reads += 1
            return {"x": 0, "y": 0}

    session = object.__new__(browser_control._BrowserSession)
    session._connected_over_cdp = True
    session._page = Page()

    result = asyncio.run(session.scroll(direction="down", amount=300))

    assert result.startswith("status=unverified action=browser_control")
    assert "no change in the requested scroll position" in result
    assert "verified=false" in result


def test_scroll_delayed_position_change_is_verified(monkeypatch):
    class Mouse:
        async def wheel(self, _x, _y):
            return None

    class Page:
        mouse = Mouse()

        def __init__(self):
            self.reads = 0

        def is_closed(self):
            return False

        async def evaluate(self, _script):
            self.reads += 1
            return {"x": 0, "y": 300 if self.reads >= 3 else 0}

    monkeypatch.setattr(
        browser_control, "_SCROLL_VERIFY_POLL_INTERVAL_SECONDS", 0.001
    )
    monkeypatch.setattr(browser_control, "_SCROLL_VERIFY_TIMEOUT_SECONDS", 0.05)
    session = object.__new__(browser_control._BrowserSession)
    session._connected_over_cdp = True
    session._page = Page()

    result = asyncio.run(session.scroll(direction="down", amount=300))

    assert result.startswith("status=done action=browser_control")
    assert "verified=true" in result
    assert session._page.reads == 3


def test_scroll_stuck_position_exhausts_bounded_verification(monkeypatch):
    class Mouse:
        async def wheel(self, _x, _y):
            return None

    class Page:
        mouse = Mouse()

        def __init__(self):
            self.reads = 0

        def is_closed(self):
            return False

        async def evaluate(self, _script):
            self.reads += 1
            return {"x": 0, "y": 0}

    monkeypatch.setattr(
        browser_control, "_SCROLL_VERIFY_POLL_INTERVAL_SECONDS", 0.005
    )
    monkeypatch.setattr(browser_control, "_SCROLL_VERIFY_TIMEOUT_SECONDS", 0.02)
    session = object.__new__(browser_control._BrowserSession)
    session._connected_over_cdp = True
    session._page = Page()

    result = asyncio.run(session.scroll(direction="down", amount=300))

    assert result.startswith("status=unverified action=browser_control")
    assert "before the verification deadline" in result
    assert "verified=false" in result
    assert session._page.reads > 1


def test_smart_click_without_observable_change_is_unverified():
    class Locator:
        async def click(self, timeout):
            assert timeout == 5_000

    class Page:
        url = "https://example.test/"

        def get_by_role(self, *_args, **_kwargs):
            return Locator()

    page = Page()
    locator = Locator()
    session = object.__new__(browser_control._BrowserSession)

    async def get_page():
        return page

    async def first_visible(_locator):
        return locator

    async def click_state(_page):
        return {"url": page.url, "title": "Same"}

    async def state_after(_page, _before):
        return {"url": page.url, "title": "Same"}, False

    session._get_page = get_page
    session._first_visible_locator = first_visible
    session._click_state = click_state
    session._wait_for_click_state_change = state_after

    result = asyncio.run(session.smart_click("Continue"))

    assert result.startswith("status=unverified action=browser_control")
    assert "state_changed=false" in result


def test_native_close_tab_without_readback_is_unverified(monkeypatch):
    monkeypatch.setattr(browser_control, "_focus_native_chrome", lambda: True)
    monkeypatch.setattr(browser_control, "_send_native_hotkey", lambda *_args: None)
    session = object.__new__(browser_control._BrowserSession)
    session._page = None
    session._connected_over_cdp = False

    result = asyncio.run(session.close_tab())

    assert result.startswith("status=unverified action=browser_control")
    assert "tab closure was not verified" in result


def test_reload_runtime_error_is_failed_with_exception_reason():
    class Page:
        url = "https://example.test/"

        async def reload(self, **_kwargs):
            raise RuntimeError("connection lost")

    session = object.__new__(browser_control._BrowserSession)
    page = Page()

    async def get_page():
        return page

    session._get_page = get_page

    result = asyncio.run(session.reload())

    assert result.startswith("status=failed action=browser_control")
    assert "RuntimeError" in result
    assert "connection lost" in result


@pytest.mark.parametrize(
    ("tool_result", "status"),
    [
        (outcome.failed("browser_control", "tab close failed"), "FAILED"),
        (outcome.unverified("browser_control", "tab state unchanged"), "UNVERIFIED"),
    ],
)
def test_execute_tool_labels_browser_failure_outcomes(
    monkeypatch,
    tool_result,
    status,
):
    import main

    class ActionRegistry:
        def has(self, name):
            return name == "browser_control"

        def run(self, *_args, **_kwargs):
            return tool_result

        def scheduling(self, _name):
            return None

    live = object.__new__(main.JarvisLive)
    live.ui = SimpleNamespace(muted=True, set_state=lambda _state: None)
    live.session = None
    live._crypto_mcp = SimpleNamespace(has_tool=lambda _name: False)
    live._mcp_manager = SimpleNamespace(has_tool=lambda _name: False)
    live._action_registry = ActionRegistry()
    live._plugin_registry = SimpleNamespace(
        has=lambda _name: False,
        scheduling=lambda _name: None,
    )

    response = asyncio.run(
        live._execute_tool(
            SimpleNamespace(
                id="browser-outcome",
                name="browser_control",
                args={"action": "close_tab"},
            )
        )
    )

    result_text = response.response["result"]
    assert result_text.startswith(f"[TOOL OUTCOME: {status}] ")
    assert tool_result in result_text

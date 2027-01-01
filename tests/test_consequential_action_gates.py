import asyncio

from actions import browser_control, computer_control
from core.action_gateway import ActionGateway
from core.execution_policy import ExecutionPolicy, PolicyDecision


def test_policy_confirms_consequential_targets_and_destructive_shortcuts():
    policy = ExecutionPolicy()

    delete = policy.evaluate(
        {"action": "click", "x": 1, "y": 2, "button": "left"},
        {"target": "Delete account"},
    )
    shortcut = policy.evaluate(
        {"action": "hotkey", "keys": ["ctrl", "shift", "delete"]},
    )
    safe = policy.evaluate(
        {"action": "click", "x": 1, "y": 2, "button": "left"},
        {
            "origin": "vision",
            "application": "notepad",
            "target": "Open settings",
        },
    )

    assert delete.decision is PolicyDecision.CONFIRM
    assert delete.policy_rule == "consequential_action"
    assert shortcut.decision is PolicyDecision.CONFIRM
    assert safe.decision is PolicyDecision.ALLOW
    assert policy.evaluate(
        {"action": "point_at", "x": 1, "y": 2, "label": "Delete"},
    ).decision is PolicyDecision.ALLOW


def test_gateway_defers_consequential_action_until_hud_confirmation(monkeypatch):
    executed = []
    pending = {}

    class Executor:
        def execute(self, action):
            executed.append(action.action)
            return {"success": True, "message": "clicked"}

    def request(**kwargs):
        pending.update(kwargs)
        return "[CONFIRMATION_PENDING] confirm on screen"

    monkeypatch.setattr("core.action_gateway.confirm.request", request)
    monkeypatch.setattr(
        "core.action_gateway.confirm.pending_title", lambda: "",
    )
    gateway = ActionGateway(executor=Executor())

    result = gateway.execute(
        {"action": "click", "x": 1, "y": 2, "button": "left"},
        {"target": "Submit order"},
    )

    assert result.status == "confirmation_pending"
    assert executed == []
    assert pending["title"] == "Confirm click"
    assert pending["run"]().endswith("clicked")
    assert executed == ["click"]


def test_browser_consequential_target_is_parked_until_confirmation(monkeypatch):
    events = []
    pending = {}

    class Session:
        browser_name = "chrome"

        async def describe_action_target(self, _action, _params):
            return "Pay now"

        async def click(self, *_args):
            events.append("click")
            return "status=done action=browser_control verified=true"

        def run(self, coroutine, timeout=None):
            return asyncio.run(coroutine)

    session = Session()

    class Registry:
        def get(self, _browser):
            return session

        def pop_native_url(self):
            return ""

        def finish_action(self, *_args, **_kwargs):
            events.append("finish")

    monkeypatch.setattr(browser_control, "_registry", Registry())

    def request(**kwargs):
        pending.update(kwargs)
        return "[CONFIRMATION_PENDING] confirm on screen"

    monkeypatch.setattr(browser_control.confirm, "request", request)
    monkeypatch.setattr(browser_control.confirm, "pending_title", lambda: "")
    monkeypatch.setattr(browser_control, "_log", lambda *_args: None)

    result = browser_control.browser_control({
        "action": "click",
        "selector": "button.primary",
    })

    assert result.startswith("[CONFIRMATION_PENDING]")
    assert events == []
    assert pending["title"] == "Confirm browser click"
    assert pending["run"]().startswith("status=done")
    assert events == ["click"]


def test_safe_browser_navigation_target_executes_without_confirmation(monkeypatch):
    events = []

    class Session:
        browser_name = "chrome"

        async def describe_action_target(self, _action, _params):
            return "About"

        async def click(self, *_args):
            events.append("click")
            return "status=done action=browser_control verified=true"

        def run(self, coroutine, timeout=None):
            return asyncio.run(coroutine)

    session = Session()

    class Registry:
        def get(self, _browser):
            return session

        def pop_native_url(self):
            return ""

        def finish_action(self, *_args, **_kwargs):
            events.append("finish")

    monkeypatch.setattr(browser_control, "_registry", Registry())
    monkeypatch.setattr(
        browser_control.confirm, "request",
        lambda **_kwargs: (_ for _ in ()).throw(AssertionError("confirmation not expected")),
    )
    monkeypatch.setattr(browser_control, "_log", lambda *_args: None)

    result = browser_control.browser_control({
        "action": "click",
        "text": "About",
    })

    assert result.startswith("status=done")
    assert events == ["click"]


def test_desktop_coordinate_click_is_rejected_as_ungrounded(monkeypatch):
    clicks = []
    monkeypatch.setattr(
        computer_control, "_click",
        lambda *args: clicks.append(args) or "clicked",
    )

    result = computer_control.computer_control({
        "action": "click",
        "x": 12,
        "y": 20,
    })

    assert result.startswith("status=failed action=computer_control")
    assert "grounding_required=true" in result
    assert clicks == []


def test_consequential_screen_click_waits_for_confirmation(monkeypatch):
    from core import visual_loop

    events = []
    pending = {}
    active_before = visual_loop._ACTIVE_EXECUTIONS

    class VerifiedLoop:
        def execute(self, operation, **_kwargs):
            from core.visual_loop import VisualExecutionResult

            action_result = operation()
            return VisualExecutionResult(
                action_result=action_result,
                verified=True,
                attempts=1,
                modal_detected=False,
                reason="observed target action",
            )

    def request(**kwargs):
        pending.update(kwargs)
        return "[CONFIRMATION_PENDING] confirm on screen"

    monkeypatch.setattr(computer_control.confirm, "request", request)
    monkeypatch.setattr(computer_control.confirm, "pending_title", lambda: "")
    monkeypatch.setattr(computer_control, "_VISUAL_EXECUTION_LOOP", VerifiedLoop())
    monkeypatch.setattr(
        computer_control, "_screen_find",
        lambda _description: events.append("observe") or (10, 20),
    )
    monkeypatch.setattr(
        computer_control, "_click",
        lambda *args, **kwargs: events.append(
            ("click", args or (kwargs["x"], kwargs["y"], "left", 1))
        ) or "clicked",
    )
    monkeypatch.setattr(computer_control.abort_event, "wait", lambda _seconds: False)

    result = computer_control.computer_control({
        "action": "screen_click",
        "description": "Delete account",
    })

    assert result.startswith("[CONFIRMATION_PENDING]")
    assert events == []
    assert visual_loop._ACTIVE_EXECUTIONS == active_before
    pending["run"]()
    assert events == ["observe", ("click", (10, 20, "left", 1))]
    assert visual_loop._ACTIVE_EXECUTIONS == active_before

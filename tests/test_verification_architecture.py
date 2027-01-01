from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

from core.action_gateway import ActionGateway
from core.screen_observer import ObservationStatus, ScreenObservation
from core.window_oracle import WindowRecord, WindowSnapshot
from memory import memory_manager


VERIFICATION_MEMORY_KEY = "mandatory_verification_architecture"
VERIFICATION_MEMORY_VALUE = (
    "Apps: WindowOracle before/after; require visible uncloaked HWND delta, "
    "target title/process match, or matching foreground transition; never "
    "wait on deep UIA. Browser: foreground tab plus URL/DOM and input readback. "
    "Desktop UI: fresh screen/UIA grounding, then observe -> act -> verify "
    "visible change. Never claim success without evidence; on failure, report "
    "the exact diagnostic."
)


def _observation(observation_id, *, visible_text):
    timestamp = datetime.now(timezone.utc).isoformat()
    return ScreenObservation(
        timestamp=timestamp,
        screenshot_path=None,
        screen_width=1920,
        screen_height=1080,
        active_window_title="Notepad",
        active_application="notepad.exe",
        status=ObservationStatus.SUCCESS,
        observation_id=observation_id,
        uia_text_state=visible_text,
        visible_text=visible_text,
    )


def test_prompt_states_mandatory_window_and_action_verification():
    prompt = (Path(__file__).resolve().parents[1] / "core" / "prompt.txt").read_text(
        encoding="utf-8"
    )
    protocol = prompt.split("[MANDATORY ACTION & APPLICATION VERIFICATION PROTOCOL]", 1)[1]

    for directive in (
        "WindowOracle",
        "before/after Win32 state comparison",
        "visible, uncloaked top-level",
        "observe -> act -> verify",
        "URL/DOM state",
        "typed-field readback",
        "exact diagnostic",
    ):
        assert directive in protocol


def test_persistent_memory_round_trips_verification_architecture(monkeypatch, tmp_path):
    monkeypatch.setattr(
        memory_manager,
        "MEMORY_PATH",
        tmp_path / "long_term.json",
    )
    memory_manager.update_memory({
        "preferences": {
            VERIFICATION_MEMORY_KEY: {"value": VERIFICATION_MEMORY_VALUE},
        },
    })

    loaded = memory_manager.load_memory()
    assert (
        loaded["preferences"][VERIFICATION_MEMORY_KEY]["value"]
        == VERIFICATION_MEMORY_VALUE
    )
    assert VERIFICATION_MEMORY_VALUE in memory_manager.format_memory_for_prompt(loaded)


def test_gateway_captures_and_returns_pre_post_ui_observations():
    observations = iter((
        _observation("before", visible_text="Before"),
        _observation("after", visible_text="After"),
    ))
    observer = SimpleNamespace(
        observe=lambda **_kwargs: next(observations),
    )
    executor = SimpleNamespace(
        execute=lambda _action: {
            "success": True,
            "message": "Action dispatched",
        },
    )

    result = ActionGateway(
        executor=executor,
        screen_observer=observer,
    ).execute({"action": "scroll", "amount": 1})

    assert result.success is True
    assert result.result["pre_action_observation"].observation_id == "before"
    assert result.result["post_action_observation"].observation_id == "after"
    assert result.result["ui_verification"] == {
        "verified": True,
        "changed": True,
        "method": "observation_state_delta",
        "changed_fields": ["visible_text", "uia_text_state"],
        "reason": "observable screen/UI state changed after the action",
    }


def test_gateway_does_not_claim_ui_success_without_observation_delta():
    observations = iter((
        _observation("before", visible_text="Same"),
        _observation("after", visible_text="Same"),
    ))
    observer = SimpleNamespace(
        observe=lambda **_kwargs: next(observations),
    )
    executor = SimpleNamespace(
        execute=lambda _action: {
            "success": True,
            "message": "Action dispatched",
        },
    )

    result = ActionGateway(
        executor=executor,
        screen_observer=observer,
    ).execute({"action": "scroll", "amount": 1})

    assert result.success is False
    assert result.status == "verification_failed"
    assert result.result["verified"] is False
    assert result.result["ui_verification"]["reason"] == (
        "no observable screen/UI state change was confirmed"
    )


def test_gateway_runs_bounded_foreground_fallback_after_inconclusive_oracle():
    before = WindowSnapshot(
        foreground_hwnd=10,
        foreground_title="Desktop",
        windows={10: WindowRecord(10, "Desktop", "Desktop", 1, "explorer.exe", (0, 0, 1, 1))},
    )
    foreground = WindowRecord(
        20,
        "Notepad",
        "Notepad",
        2,
        "notepad.exe",
        (0, 0, 800, 600),
    )
    calls = []

    class Oracle:
        available = True

        def capture_window_snapshot(self):
            calls.append("snapshot")
            return before if len(calls) == 1 else WindowSnapshot(
                20, "Notepad", {20: foreground}
            )

        def verify_launch_or_focus(self, *_args, **_kwargs):
            calls.append("verify")
            return SimpleNamespace(
                verified=False,
                as_dict=lambda: {
                    "verified": False,
                    "method": "none",
                    "matched_hwnd": None,
                    "matched_title": None,
                    "matched_process": None,
                    "new_hwnds": [],
                    "elapsed_ms": 800,
                    "reason": "primary check found no delta",
                },
            )

        @staticmethod
        def matches_target_identity(title, process_name, target):
            return target.casefold() in (
                f"{title or ''} {process_name or ''}"
            ).casefold()

    executor = SimpleNamespace(
        execute=lambda _action: {"success": True, "message": "launch sent"},
    )
    result = ActionGateway(
        executor=executor,
        window_oracle=Oracle(),
    ).execute({
        "action": "open_application",
        "application": "notepad",
    })

    assert result.success is True
    assert result.result["primary_window_verification"]["verified"] is False
    assert result.result["fallback_verification"]["verified"] is True
    assert result.result["window_verification"]["method"] == (
        "fallback_foreground_window"
    )
    assert calls == ["snapshot", "verify", "verify", "snapshot"]

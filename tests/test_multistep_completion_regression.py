from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sys
from types import SimpleNamespace
import time
from uuid import uuid4

import pytest

_MVP_ROOT = Path(__file__).resolve().parents[1] / "jarvis-mvp"
if not _MVP_ROOT.is_dir():
    raise RuntimeError(f"MVP regression fixtures are unavailable: {_MVP_ROOT}")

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
from core.computer_actions import ActionExecutor  # noqa: E402
computer_actions_module = native_computer_actions
from computer_use_orchestrator import ComputerUseOrchestrator
from dialogue_manager import DialogueManager
from goal_model import (
    CapabilityObservation,
    CapabilityPlan,
    CapabilityPlanStep,
    CapabilityResult,
    CapabilityVerification,
    ComputerObserver,
    ComputerVerifier,
    Goal,
    OutcomeKind,
)
from runtime_orchestrator import RuntimeOrchestrator
from core.runtime_task import ActiveTaskController  # noqa: E402
from core.working_memory import EnvironmentFingerprint, WorkingMemory  # noqa: E402
from goal_model import CapabilityPlanner, CapabilityRegistry, GoalUnderstander
from real_session import BoundedComputerPlanner
from core.screen_observer import (  # noqa: E402
    ActiveWindow,
    ObservationStatus,
    ScreenObservation,
    ScreenObserver,
)


class ComputerCapability:
    def recognizes(self, _goal):
        return True

    def can_execute(self, _goal):
        return True

    def capability_metadata(self):
        return {"tool_type": "computer", "supported_actions": ()}


class FixedPlanner:
    def __init__(self):
        self.plan = CapabilityPlan(
            Goal("Open Notepad, type text, then open Calculator", task_id="placeholder"),
            (
                CapabilityPlanStep(1, "computer", "open Notepad"),
                CapabilityPlanStep(2, "computer", "open Calculator", dependencies=(1,)),
            ),
            plan_id="plan-original",
        )

    def plan(self, goal):
        return replace(self.plan, goal=replace(goal, task_id=goal.task_id))


class StepExecutor:
    def __init__(self, *, fail_step=None, fail_once=False):
        self.calls = []
        self.fail_step = fail_step
        self.fail_once = fail_once
        self.failed = False

    def dispatch_step(self, step, *, task_id=None, plan_id=None):
        self.calls.append((step.step_id, plan_id, task_id))
        failed = step.step_id == self.fail_step and (not self.fail_once or not self.failed)
        if failed:
            self.failed = True
        success = not failed
        return CapabilityResult(
            OutcomeKind.RESULT,
            success,
            "step complete" if success else "step failed",
            status="completed" if success else "action_failed",
            action_attempted=True,
            action_succeeded=success,
            failed=not success,
        )

    execute_step = dispatch_step


class EvidenceObserver:
    def observe(self, step, result, *, task_id=None, plan_id=None, **_kwargs):
        return CapabilityObservation(
            task_id=task_id,
            plan_id=plan_id,
            step_id=step.step_id,
            capability_id=step.capability,
            status="succeeded" if result.success else "failed",
            summary="observed",
            data={"step_id": step.step_id},
            provenance="test",
        )


class EvidenceVerifier:
    def __init__(self, failed_step=None):
        self.failed_step = failed_step

    def verify(self, step, result, observation, *, task_id=None, plan_id=None, **_kwargs):
        passed = result.success and step.step_id != self.failed_step
        return CapabilityVerification(
            task_id=task_id,
            plan_id=plan_id,
            step_id=step.step_id,
            capability_id=step.capability,
            status="verified" if passed else "failed",
            passed=passed,
            summary="verified" if passed else "verification failed",
        )


def make_runtime(executor, verifier=None, *, replanner=None, max_replans=0):
    memory = WorkingMemory()
    return RuntimeOrchestrator(
        brain=object(),
        working_memory=memory,
        task_controller=ActiveTaskController(),
        computer_use=ComputerCapability(),
        capability_planner=FixedPlanner(),
        plan_executor=executor,
        observer=EvidenceObserver(),
        verifier=verifier or EvidenceVerifier(),
        max_step_retries=0,
        max_total_retries=0,
        max_replans=max_replans,
        replanner=replanner,
    )


@pytest.mark.parametrize(
    "executor,verifier",
    [
        (StepExecutor(fail_step=2), EvidenceVerifier()),
        (StepExecutor(), EvidenceVerifier(failed_step=2)),
    ],
)
def test_later_action_or_verification_failure_cannot_complete(executor, verifier):
    result = make_runtime(executor, verifier).execute("Open Notepad, type text, then open Calculator")
    assert result.success is False
    assert result.status != "completed"
    assert [call[0] for call in executor.calls] == [1, 2]


def test_all_steps_verified_are_required_for_completion():
    executor = StepExecutor()
    result = make_runtime(executor).execute("Open Notepad, type text, then open Calculator")
    assert result.success is True
    assert result.status == "completed"
    assert [call[0] for call in executor.calls] == [1, 2]


def test_dependency_failure_cannot_silently_skip_later_step():
    executor = StepExecutor(fail_step=1)
    result = make_runtime(executor).execute("Open Notepad, type text, then open Calculator")
    assert result.success is False
    assert result.status != "completed"
    assert [call[0] for call in executor.calls] == [1]


def test_replanned_steps_must_all_verify_before_completion():
    original = StepExecutor(fail_step=2, fail_once=True)

    def replan(plan, _step, _evaluation, **_kwargs):
        return replace(plan, plan_id="plan-replacement")

    runtime = make_runtime(
        original,
        replanner=replan,
        max_replans=1,
    )
    result = runtime.execute("Open Notepad, type text, then open Calculator")
    assert result.success is True
    assert result.status == "completed"
    assert runtime.working_memory.task.failed_step_ids == []
    assert runtime.working_memory.task.verified_step_ids == [1, 2]
    assert runtime.working_memory.task.completed_step_ids == [1, 2]
    assert [
        failure["step_id"]
        for failure in runtime.working_memory.recent_failures
    ] == [2]
    assert [call[0] for call in original.calls] == [1, 2, 2]


def test_replacement_plan_cannot_omit_an_unresolved_failed_step_and_complete():
    executor = StepExecutor(fail_step=2)

    def replan(plan, _step, _evaluation, **_kwargs):
        return replace(
            plan,
            plan_id="plan-incomplete-replacement",
            steps=(plan.steps[0],),
        )

    runtime = make_runtime(
        executor,
        replanner=replan,
        max_replans=1,
    )
    result = runtime.execute(
        "Open Notepad, type text, then open Calculator"
    )

    assert result.success is False
    assert result.status == "failed"
    assert runtime.working_memory.task.verified_step_ids == [1]
    assert runtime.working_memory.task.failed_step_ids == [2]
    assert [call[0] for call in executor.calls] == [1, 2]
    assert not any(
        event["event"] == "OBJECTIVE_VERIFIED"
        for event in runtime.get_events(result.task_id)
    )


def test_bounded_capability_plan_is_not_truncated_by_goal_segmentation():
    class BoundedGoalPlanner:
        def create_plan(self, _goal):
            return object()

    class BoundedCapability:
        planner = BoundedGoalPlanner()

        def recognizes(self, _goal):
            return True

    registry = CapabilityRegistry()
    registry.register(
        "computer",
        BoundedCapability(),
        tool_type="computer",
        supported_actions=("open_application", "type_text"),
        produced_evidence=("screen_observation",),
    )
    goal = GoalUnderstander().understand(
        'Open Notepad, type "JARVIS multi-step test", then open Calculator.'
    )
    plan = CapabilityPlanner(registry).plan(goal)
    assert len(plan.steps) == 1
    assert plan.steps[0].input == goal.text


def _run_confirmed_computer_goal(
    *,
    expose_visible_text,
    identity_observed=False,
    seed_stale_failure=False,
    goal=None,
    verification_sink=None,
    vision_analyzer=None,
    visible_text_by_step=None,
    max_step_retries=0,
    max_total_retries=0,
):
    class Controller:
        def __init__(self):
            self.active_application = None
            self.visible_text = ""
            self.calls = []

        def open_application(self, application):
            self.active_application = application
            if identity_observed:
                self.last_launched_application = application
                self.last_launched_process_id = 5000
                self.last_launched_window_handle = 200
            self.calls.append(("open_application", application))
            return f"Successfully launched {application}."

        def type_text(self, text):
            self.visible_text = text
            self.calls.append(("type_text", text))

        def focus_application(self, application):
            self.active_application = application
            self.calls.append(("focus_application", application))
            return f"Successfully focused {application}."

    controller = Controller()

    class Observer:
        sequence = 0
        observations = []

        def observe(self, *, task_id=None, plan_id=None, step_id=None, attempt_id=None):
            self.sequence += 1
            application = controller.active_application or "desktop"
            visible_text = (
                visible_text_by_step[step_id]
                if (
                    visible_text_by_step is not None
                    and step_id in visible_text_by_step
                )
                else controller.visible_text
                if expose_visible_text and application == "notepad"
                else None
            )
            observation = SimpleNamespace(
                timestamp=datetime.now(timezone.utc).isoformat(),
                observation_id=f"computer-observation-{self.sequence}",
                screenshot_path=f"workspace/screenshots/{self.sequence}.png",
                task_id=task_id,
                status=ObservationStatus.SUCCESS,
                active_application=f"{application}.exe",
                active_window_title=application,
                screen_width=1000,
                screen_height=800,
                environment_fingerprint=EnvironmentFingerprint(
                    active_application=f"{application}.exe",
                    active_process=f"{application}.exe",
                    active_window=application,
                    screen_width=1000,
                    screen_height=800,
                ),
                visible_text=visible_text,
                application=application if identity_observed else None,
                application_identity_observed=identity_observed,
                active_process_id=5000 if identity_observed else None,
                window_handle=200 if identity_observed else None,
                plan_id=plan_id,
                step_id=step_id,
                attempt_id=attempt_id,
            )
            self.observations.append(observation)
            return observation

    memory = WorkingMemory()
    task_controller = ActiveTaskController()
    computer = ComputerUseOrchestrator(
        gateway=ActionGateway(executor=ActionExecutor(controller)),
        planner=BoundedComputerPlanner(),
        observer=Observer(),
        working_memory=memory,
        task_controller=task_controller,
        vision_analyzer=vision_analyzer,
    )
    controller.cleanup_calls = []
    cleanup_task_resources = computer.cleanup_task_resources

    def record_cleanup(task_id):
        controller.cleanup_calls.append(task_id)
        return cleanup_task_resources(task_id)

    computer.cleanup_task_resources = record_cleanup
    runtime = RuntimeOrchestrator(
        brain=object(),
        working_memory=memory,
        task_controller=task_controller,
        computer_use=computer,
        max_step_retries=max_step_retries,
        max_total_retries=max_total_retries,
        max_replans=0,
    )
    if verification_sink is not None:
        verify = runtime._verify

        def capture_verification(*args, **kwargs):
            result = verify(*args, **kwargs)
            verification_sink.append(result)
            return result

        runtime._verify = capture_verification
    dialogue = DialogueManager(
        working_memory=memory,
        task_controller=task_controller,
        runtime_orchestrator=runtime,
    )
    goal = goal or (
        'Open Notepad, type "JARVIS multi-step calculator validation", '
        "then open Calculator."
    )

    accepted = dialogue.handle_utterance(goal)
    task_id = accepted.task_id
    assert task_id is not None
    for _ in range(200):
        pending = runtime.get_result(task_id)
        if pending is not None:
            dialogue.poll_runtime(task_id)
            if (
                dialogue.context.pending_confirmation is not None
                or pending.status != "in_progress"
            ):
                break
        time.sleep(0.01)
    else:
        pytest.fail("The runtime did not return a result.")

    if pending.status != "requires_confirmation":
        return pending, controller, memory, runtime, dialogue
    assert pending.status == "requires_confirmation"
    assert controller.calls == [("open_application", "notepad")]
    assert computer.state is not None
    precondition = computer.observer.observations[-1]
    assert precondition.status is ObservationStatus.SUCCESS
    assert precondition.active_application == "notepad.exe"
    assert precondition.task_id == task_id
    assert precondition.plan_id == computer.state.plan_id
    assert precondition.step_id == computer.state.pending_plan_step_id
    assert precondition.attempt_id == computer.state.pending_attempt_id
    assert computer.state.pending_attempt_id
    assert memory.task.failed_step_ids == []
    assert not any(
        event["event"] in {"STEP_FAILED", "RECOVERY_DECISION"}
        for event in runtime.get_events(task_id)
    )
    assert dialogue.context.pending_confirmation is not None
    if seed_stale_failure:
        assert computer.state is not None
        computer.state.failure = "I could not focus calculator before keyboard input."
        computer.state.failure_code = "focus_verification_failed"
    assert dialogue.handle_utterance("yes").task_id == task_id
    final = runtime.get_result(task_id)
    assert final is not None
    return final, controller, memory, runtime, dialogue


def test_confirmed_notepad_marker_calculator_flow_completes_only_with_observed_marker():
    result, controller, memory, runtime, dialogue = _run_confirmed_computer_goal(
        expose_visible_text=True,
        seed_stale_failure=True,
    )

    assert controller.calls == [
        ("open_application", "notepad"),
        ("type_text", "JARVIS multi-step calculator validation"),
        ("open_application", "calculator"),
    ]
    assert result.success is True
    assert result.status == "completed"
    assert result.message == "Task completed and verified successfully."
    assert memory.task.task_state == "completed"
    metadata = memory.get_evidence_metadata()["1"]
    assert metadata["visible_text_observed"] is True
    assert metadata["window_text_observed"] is True
    assert metadata["expected_text_visible"] is True
    assert "visible_text" not in metadata
    assert "window_text" not in metadata
    assert memory.task.failed_step_ids == []
    events = runtime.get_events(result.task_id)
    plan_event = next(event for event in events if event["event"] == "PLAN_CREATED")
    assert plan_event["plan_id"] == memory.current_plan_id
    assert memory.task.verified_step_ids == [1]
    started = next(event for event in events if event["event"] == "STEP_STARTED")
    assert started["plan_id"] == plan_event["plan_id"]
    attempt = next(event for event in events if event["event"] == "ACTION_ATTEMPTED")
    continued = next(event for event in events if event["event"] == "CONFIRMATION_CONTINUED")
    assert continued["attempt_id"] == attempt["attempt_id"]
    assert continued["plan_id"] == plan_event["plan_id"]
    assert continued["step_id"] == started["step_id"] == 1
    assert all(
        event["task_id"] == result.task_id
        for event in (plan_event, started, attempt, continued)
    )
    assert [event["status"] for event in events if event["event"] == "VERIFICATION"] == [
        "verified"
    ]
    assert any(event["event"] == "CONFIRMATION_CONTINUED" for event in events)
    assert any(event["event"] == "OBJECTIVE_VERIFIED" for event in events)
    assert "calculator before typing" not in result.message.casefold()
    assert dialogue.poll_runtime(result.task_id) is None


def test_unquoted_typed_goal_uses_matching_visible_text_for_verification(
    monkeypatch, tmp_path,
):
    monkeypatch.setenv("JARVIS_STATE_DIR", str(tmp_path / "state"))
    for name in (
        "JARVIS_ENABLE_REAL_SESSION",
        "JARVIS_ENABLE_REAL_COMPUTER_E2E",
        "JARVIS_ENABLE_REAL_EXTERNAL_E2E",
    ):
        monkeypatch.delenv(name, raising=False)
    marker = "JARVIS release validation."
    result, controller, memory, runtime, dialogue = _run_confirmed_computer_goal(
        expose_visible_text=True,
        goal=f"Open Notepad and type {marker}",
    )

    assert controller.calls == [
        ("open_application", "notepad"),
        ("type_text", marker),
    ]
    assert result.success is True
    assert result.status == "completed"
    assert result.task_id == dialogue.context.task_id
    assert memory.task.task_state == "completed"
    assert memory.task.verified_step_ids == [1]
    assert controller.cleanup_calls == [result.task_id]
    assert dialogue.context.state.value == "completed"
    events = runtime.get_events(result.task_id)
    assert any(
        event["event"] == "OBJECTIVE_VERIFIED"
        for event in events
    )
    assert next(
        event["status"] for event in events if event["event"] == "VERIFICATION"
    ) == "verified"


def test_confirmed_computer_flow_completes_with_current_identity_without_text_readback():
    result, controller, memory, runtime, dialogue = _run_confirmed_computer_goal(
        expose_visible_text=False,
        identity_observed=True,
    )

    assert [call[0] for call in controller.calls] == [
        "open_application",
        "type_text",
        "open_application",
    ]
    assert result.success is True
    assert result.status == "completed"
    assert memory.task.task_state == "completed"
    assert memory.task.verified_step_ids == [1]
    events = runtime.get_events(result.task_id)
    assert [event["status"] for event in events if event["event"] == "VERIFICATION"] == [
        "verified"
    ]
    assert any(event["event"] == "OBJECTIVE_VERIFIED" for event in events)
    assert dialogue.poll_runtime(result.task_id) is None


def test_confirmed_uia_text_delivery_verifies_with_fresh_application_identity(
    monkeypatch,
):
    class MatchingPostActionObserver:
        def __init__(self, controller=None):
            self.controller = controller

        def observe(self, **context):
            application = self.controller.last_launched_application
            timestamp = datetime.now(timezone.utc).isoformat()
            return ScreenObservation(
                timestamp=timestamp,
                screenshot_path=None,
                screen_width=1000,
                screen_height=800,
                active_window_title=application,
                active_application=f"{application}.exe",
                status=ObservationStatus.PARTIAL,
                observation_id=str(uuid4()),
                task_id=context.get("task_id"),
                plan_id=context.get("plan_id"),
                step_id=context.get("step_id"),
                attempt_id=context.get("attempt_id"),
                active_process_id=self.controller.last_launched_process_id,
                application_identity_observed=True,
                window_handle=self.controller.last_launched_window_handle,
                application=application,
                observed_at=timestamp,
            )

    monkeypatch.setattr(
        computer_actions_module, "ScreenObserver", MatchingPostActionObserver,
    )
    result, _controller, memory, runtime, _dialogue = (
        _run_confirmed_computer_goal(
            expose_visible_text=False,
            identity_observed=True,
            goal='Open Notepad and type "JARVIS UIA smoke test"',
        )
    )

    assert result.success is True
    assert result.status == "completed"
    assert memory.task.task_state == "completed"
    metadata = memory.get_evidence_metadata()["1"]
    assert metadata["text_delivery_confirmed"] is True
    assert metadata["input_delivery_confirmed"] is True
    assert metadata["action_delivered"] is True
    assert metadata["text_typed_observed"] is True
    assert metadata["application_identity_observed"] is True
    assert "visible_text" not in metadata
    assert "window_text" not in metadata
    verification = next(
        event for event in runtime.get_events(result.task_id)
        if event["event"] == "VERIFICATION"
    )
    assert verification["status"] == "verified"


@pytest.mark.parametrize(
    ("expose_visible_text", "expected_success"),
    [(True, True), (False, True)],
)
def test_high_level_notepad_marker_goal_completes_with_current_application_observation(
    expose_visible_text,
    expected_success,
):
    marker = f"JARVIS_ACCEPTANCE_{time.monotonic_ns()}"
    goal = f'Open Notepad and type "{marker}"'
    result, controller, memory, runtime, _dialogue = _run_confirmed_computer_goal(
        expose_visible_text=expose_visible_text,
        identity_observed=True,
        goal=goal,
    )

    assert controller.calls == [
        ("open_application", "notepad"),
        ("type_text", marker),
    ]
    assert controller.visible_text == marker
    assert result.task_id == memory.task.task_id
    assert result.success is expected_success
    assert result.status == ("completed" if expected_success else "unknown")
    events = runtime.get_events(result.task_id)
    assert any(event["event"] == "CAPABILITY_SELECTED" for event in events)
    plan_event = next(event for event in events if event["event"] == "PLAN_CREATED")
    observation_event = next(
        event for event in events if event["event"] == "OBSERVATION"
    )
    verification_event = next(
        event for event in events if event["event"] == "VERIFICATION"
    )
    assert controller.cleanup_calls == [result.task_id]
    assert observation_event["task_id"] == verification_event["task_id"] == result.task_id
    assert observation_event["plan_id"] == verification_event["plan_id"] == plan_event["plan_id"]
    assert observation_event["step_id"] == verification_event["step_id"] == 1
    assert observation_event["attempt_id"] == verification_event["attempt_id"]
    evidence = memory.task.evidence_metadata["1"]
    assert evidence["task_id"] == result.task_id
    assert evidence["plan_id"] == plan_event["plan_id"]
    assert evidence["step_id"] == 1
    assert evidence["observation_status"] in {"ok", "degraded"}
    assert evidence["observation_id"]
    assert evidence["observed_at"]
    if expected_success:
        assert memory.task.task_state == "completed"
        assert memory.task.verified_step_ids == [1]
        assert verification_event["status"] == "verified"
        assert evidence["verified"] is True
        assert evidence["verification_status"] == "verified"
        objective_verified = next(
            index for index, event in enumerate(events)
            if event["event"] == "OBJECTIVE_VERIFIED"
        )
        task_completed = next(
            index for index, event in enumerate(events)
            if event["event"] == "TASK_COMPLETED"
        )
        assert events.index(verification_event) < objective_verified < task_completed
        assert result.value.value["plan_id"] == plan_event["plan_id"]
        assert result.value.value["verified_step_ids"] == [1]
    else:
        assert memory.task.task_state == "failed"
        assert memory.task.failed_step_ids == [1]
        assert verification_event["status"] == "unknown"
        assert evidence.get("verified") is not True
        assert evidence["verification_status"] == "unknown"
        assert not any(event["event"] == "OBJECTIVE_VERIFIED" for event in events)


def test_missing_text_readback_does_not_block_current_application_verification():
    marker = f"JARVIS_PREEXISTING_{time.monotonic_ns()}"
    verifications = []
    goal = f'Open Notepad and type "{marker}"'
    result, _controller, memory, runtime, _dialogue = (
        _run_confirmed_computer_goal(
            expose_visible_text=False,
            identity_observed=True,
            goal=goal,
            verification_sink=verifications,
            visible_text_by_step={
                1: marker,
                2: "Different text is visible after typing.",
            },
        )
    )

    assert result.success is True
    assert result.status == "completed"
    assert memory.task.task_state == "completed"
    verification = verifications[-1]
    assert verification.status == "verified"
    assert verification.passed is True
    assert verification.evidence["exact_text_verified"] is False
    assert any(
        event["event"] == "OBJECTIVE_VERIFIED"
        for event in runtime.get_events(result.task_id)
    )


def test_missing_text_readback_does_not_replay_composite_computer_side_effects():
    marker = f"JARVIS_RETRY_GUARD_{time.monotonic_ns()}"
    goal = f'Open Notepad, type "{marker}", then open Calculator.'
    result, controller, memory, runtime, _dialogue = (
        _run_confirmed_computer_goal(
            expose_visible_text=False,
            identity_observed=True,
            goal=goal,
            visible_text_by_step={
                2: "Different text was observed after the typing action.",
            },
            max_step_retries=1,
            max_total_retries=1,
        )
    )

    assert controller.calls == [
        ("open_application", "notepad"),
        ("type_text", marker),
        ("open_application", "calculator"),
    ]
    assert result.success is True
    assert result.status == "completed"
    assert memory.task.task_state == "completed"
    assert not any(
        event["event"] == "RECOVERY_DECISION"
        for event in runtime.get_events(result.task_id)
    )
    assert any(
        event["event"] == "OBJECTIVE_VERIFIED"
        for event in runtime.get_events(result.task_id)
    )


def test_runtime_skips_vision_when_current_identity_already_verifies_action():
    marker = f"JARVIS_VISION_{time.monotonic_ns()}"
    analyzed = []

    class FakeVisionAnalyzer:
        def analyze(self, screen, _context):
            analyzed.append(screen)
            return SimpleNamespace(
                status="success",
                visible_text=[marker],
                confidence=0.95,
                timestamp=datetime.now(timezone.utc).isoformat(),
                screenshot_path=screen.screenshot_path,
                source_observation_id=screen.observation_id,
                task_id=screen.task_id,
                environment_fingerprint=screen.environment_fingerprint.value,
            )

    verifications = []
    goal = f'Open Notepad and type "{marker}"'
    result, _controller, memory, runtime, _dialogue = (
        _run_confirmed_computer_goal(
            expose_visible_text=False,
            identity_observed=True,
            goal=goal,
            verification_sink=verifications,
            vision_analyzer=FakeVisionAnalyzer(),
        )
    )

    assert result.success is True
    assert result.status == "completed"
    assert memory.task.task_state == "completed"
    assert analyzed == []
    verification = verifications[-1]
    assert verification.passed is True
    assert verification.evidence["exact_text_verified"] is None


def test_current_application_identity_suffices_when_vision_is_mismatched():
    marker = f"JARVIS_WRONG_TASK_{time.monotonic_ns()}"

    class MismatchedVisionAnalyzer:
        def analyze(self, screen, _context):
            return SimpleNamespace(
                status="success",
                visible_text=[marker],
                confidence=0.99,
                timestamp=datetime.now(timezone.utc).isoformat(),
                screenshot_path=screen.screenshot_path,
                source_observation_id=screen.observation_id,
                task_id="different-task",
                environment_fingerprint=screen.environment_fingerprint.value,
            )

    goal = f'Open Notepad and type "{marker}"'
    result, _controller, memory, runtime, _dialogue = (
        _run_confirmed_computer_goal(
            expose_visible_text=False,
            identity_observed=True,
            goal=goal,
            vision_analyzer=MismatchedVisionAnalyzer(),
        )
    )

    assert result.success is True
    assert result.status == "completed"
    assert memory.task.task_state == "completed"
    verification_event = next(
        event for event in runtime.get_events(result.task_id)
        if event["event"] == "VERIFICATION"
    )
    assert verification_event["status"] == "verified"


@pytest.mark.parametrize(
    "vision_failure",
    [
        "raises",
        "missing_result",
        "failed_status",
        "partial_status",
        "stale_timestamp",
        "wrong_observation",
        "wrong_screenshot",
        "missing_fingerprint",
        "low_confidence",
        "empty_text",
        "missing_marker",
    ],
)
def test_incomplete_or_stale_vision_does_not_block_current_application_verification(
    vision_failure,
):
    marker = f"JARVIS_INVALID_VISION_{time.monotonic_ns()}"

    class InvalidVisionAnalyzer:
        def analyze(self, screen, _context):
            if vision_failure == "raises":
                raise RuntimeError("offline test vision failure")
            if vision_failure == "missing_result":
                return None
            values = {
                "status": "success",
                "visible_text": [marker],
                "confidence": 0.95,
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "screenshot_path": screen.screenshot_path,
                "source_observation_id": screen.observation_id,
                "task_id": screen.task_id,
                "environment_fingerprint": screen.environment_fingerprint.value,
            }
            if vision_failure == "failed_status":
                values["status"] = "failed"
            elif vision_failure == "partial_status":
                values["status"] = "partial"
            elif vision_failure == "stale_timestamp":
                values["timestamp"] = (
                    datetime.now(timezone.utc) - timedelta(minutes=1)
                ).isoformat()
            elif vision_failure == "wrong_observation":
                values["source_observation_id"] = "another-observation"
            elif vision_failure == "wrong_screenshot":
                values["screenshot_path"] = "workspace/screenshots/other.png"
            elif vision_failure == "missing_fingerprint":
                values["environment_fingerprint"] = None
            elif vision_failure == "low_confidence":
                values["confidence"] = 0.49
            elif vision_failure == "empty_text":
                values["visible_text"] = []
            elif vision_failure == "missing_marker":
                values["visible_text"] = ["Different visible text."]
            return SimpleNamespace(**values)

    goal = f'Open Notepad and type "{marker}"'
    result, controller, memory, runtime, _dialogue = (
        _run_confirmed_computer_goal(
            expose_visible_text=False,
            identity_observed=True,
            goal=goal,
            vision_analyzer=InvalidVisionAnalyzer(),
        )
    )

    assert result.success is True
    assert result.status == "completed"
    assert result.report["task_verified"] is True
    assert memory.task.task_state == "completed"
    assert controller.cleanup_calls == [result.task_id]
    assert any(
        event["event"] == "OBJECTIVE_VERIFIED"
        for event in runtime.get_events(result.task_id)
    )


_APPLICATION_SEQUENCE_GOAL = (
    'Open Notepad, type "JARVIS multi-step calculator validation", '
    "then open Calculator."
)


def _verify_application_sequence(
    *,
    notepad_application="ApplicationFrameHost.exe",
    notepad_title="Untitled - Notepad",
    calculator_application="calc.exe",
    calculator_title="Calculator",
    typing_application="notepad.exe",
    typing_title="Untitled - Notepad",
    typed_text="JARVIS multi-step calculator validation",
    typed_task_id="task-app-sequence",
    calculator_task_id="task-app-sequence",
    calculator_timestamp=None,
    calculator_plan_id="inner-plan",
    calculator_step_id=3,
    calculator_attempt_id="inner-attempt-3",
    goal_text=_APPLICATION_SEQUENCE_GOAL,
):
    now = datetime.now(timezone.utc).isoformat()
    observations = [
        SimpleNamespace(
            observation_id="inner-observation-1",
            timestamp=now,
            task_id="task-app-sequence",
            plan_id="inner-plan",
            step_id=1,
            attempt_id="inner-attempt-1",
            active_application=notepad_application,
            active_window_title=notepad_title,
            status=ObservationStatus.SUCCESS,
            screen_width=1000,
            screen_height=800,
        ),
        SimpleNamespace(
            observation_id="inner-observation-2",
            timestamp=now,
            task_id=typed_task_id,
            plan_id="inner-plan",
            step_id=2,
            attempt_id="inner-attempt-2",
            active_application=typing_application,
            active_window_title=typing_title,
            visible_text=typed_text,
            status=ObservationStatus.SUCCESS,
            screen_width=1000,
            screen_height=800,
        ),
        SimpleNamespace(
            observation_id="inner-observation-3",
            timestamp=calculator_timestamp or now,
            task_id=calculator_task_id,
            plan_id=calculator_plan_id,
            step_id=calculator_step_id,
            attempt_id=calculator_attempt_id,
            active_application=calculator_application,
            active_window_title=calculator_title,
            status=ObservationStatus.SUCCESS,
            screen_width=1000,
            screen_height=800,
        ),
    ]
    action_results = tuple(
        {
            "action": (
                "type_text" if index == 2 else "open_application"
            ),
            "status": "executed",
            "step_id": index,
            "attempt_id": f"inner-attempt-{index}",
        }
        for index in range(1, 4)
    )
    nested_result = SimpleNamespace(
        state=SimpleNamespace(plan_id="inner-plan"),
        observations=tuple(observations),
        action_results=action_results,
    )
    result = SimpleNamespace(success=True, value=nested_result)
    step = CapabilityPlanStep(
        1,
        "computer",
        goal_text,
        expected_evidence=("screen_observation", "verified_postcondition"),
        attempt_id="outer-attempt-1",
    )
    canonical_observation = ComputerObserver().observe(
        step,
        result,
        task_id="task-app-sequence",
        plan_id="outer-plan",
    )
    verification = ComputerVerifier().verify(
        step,
        result,
        canonical_observation,
        task_id="task-app-sequence",
        plan_id="outer-plan",
        attempt_id="outer-attempt-1",
    )
    return result, canonical_observation, verification


def test_application_sequence_uses_active_window_title_with_packaged_notepad_process():
    _, observation, verification = _verify_application_sequence()

    assert observation.status == "succeeded"
    assert verification.status == "verified"
    assert verification.passed is True
    assert verification.evidence["application_sequence_verified"] is True
    assert observation.task_id == "task-app-sequence"
    assert observation.plan_id == "outer-plan"
    assert observation.step_id == 1
    assert observation.attempt_id == "outer-attempt-1"
    calculator_evidence = verification.evidence[
        "matched_application_observations"
    ][-1]
    assert calculator_evidence["task_id"] == "task-app-sequence"
    assert calculator_evidence["plan_id"] == "inner-plan"
    assert calculator_evidence["step_id"] == 3
    assert calculator_evidence["attempt_id"] == "inner-attempt-3"


def test_application_sequence_verifies_python_test_window_by_process_identity():
    task_id = "task-python-app"
    plan_id = "python-plan"
    attempt_id = "python-attempt"
    timestamp = datetime.now(timezone.utc).isoformat()
    step = CapabilityPlanStep(
        1,
        "computer",
        "Open python and leave the native test window active.",
        expected_evidence=("screen_observation", "verified_postcondition"),
        attempt_id=attempt_id,
    )
    result = SimpleNamespace(
        success=True,
        value=SimpleNamespace(
            state=SimpleNamespace(plan_id=plan_id),
            observations=(
                SimpleNamespace(
                    observation_id="python-window-observation",
                    timestamp=timestamp,
                    task_id=task_id,
                    plan_id=plan_id,
                    step_id=1,
                    attempt_id=attempt_id,
                    active_application="python.exe",
                    active_window_title="JARVIS_NATIVE_TEST",
                    status=ObservationStatus.SUCCESS,
                ),
            ),
            action_results=(
                {
                    "action": "open_application",
                    "status": "executed",
                    "step_id": 1,
                    "attempt_id": attempt_id,
                },
            ),
        ),
    )

    observation = ComputerObserver().observe(
        step, result, task_id=task_id, plan_id=plan_id,
    )
    verification = ComputerVerifier().verify(
        step,
        result,
        observation,
        task_id=task_id,
        plan_id=plan_id,
        attempt_id=attempt_id,
    )

    assert observation.status == "succeeded"
    assert verification.status == "verified"
    assert verification.passed is True
    assert verification.evidence["application_sequence_verified"] is True


def test_application_sequence_verified_but_exact_text_unknown_without_text_observation():
    result, observation, verification = _verify_application_sequence(typed_text=None)

    assert result.success is True
    assert verification.status == "unknown"
    assert verification.passed is None
    assert verification.comparison.value == "insufficient_evidence"
    assert verification.evidence["application_sequence_verified"] is True
    assert verification.evidence["exact_text_verified"] is None
    assert observation.status == "succeeded"


def test_unquoted_text_entry_goal_completes_from_current_application_identity():
    goal = "Open Notepad, type marker, then open Calculator."
    verifications = []
    result, controller, memory, runtime, _dialogue = (
        _run_confirmed_computer_goal(
            expose_visible_text=False,
            identity_observed=True,
            goal=goal,
            verification_sink=verifications,
        )
    )

    assert controller.calls == [
        ("open_application", "notepad"),
        ("type_text", "marker"),
        ("open_application", "calculator"),
    ]
    assert result.success is True
    assert result.status == "completed"
    assert result.report["task_verified"] is True
    assert memory.task.task_state == "completed"
    assert memory.task.verified_step_ids == [1]
    assert len(verifications) == 1
    verification = verifications[0]
    assert verification.status == "verified"
    assert verification.passed is True
    assert verification.evidence["exact_text_verified"] is None
    events = runtime.get_events(result.task_id)
    assert any(event["event"] == "OBJECTIVE_VERIFIED" for event in events)


def test_stale_calculator_observation_cannot_verify_application_sequence():
    stale = (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat()
    _, observation, verification = _verify_application_sequence(
        calculator_timestamp=stale,
    )

    assert observation.status == "stale"
    assert observation.freshness.value == "stale"
    assert verification.passed is not True


def test_wrong_task_calculator_observation_is_rejected():
    _, observation, verification = _verify_application_sequence(
        calculator_task_id="another-task",
    )

    assert observation.status == "stale"
    assert verification.passed is not True


@pytest.mark.parametrize(
    "identity_changes",
    [
        {"calculator_plan_id": "different-plan"},
        {"calculator_step_id": 2},
        {"calculator_attempt_id": "different-attempt"},
    ],
)
def test_calculator_observation_must_match_current_inner_plan_step_and_attempt(
    identity_changes,
):
    _, observation, verification = _verify_application_sequence(**identity_changes)

    assert observation.status == "stale"
    assert observation.freshness.value == "stale"
    assert verification.passed is not True


def test_contradictory_visible_text_is_a_verification_mismatch():
    _, _, verification = _verify_application_sequence(
        typed_text="Different text was visible.",
    )

    assert verification.status == "failed"
    assert verification.passed is False
    assert verification.comparison.value == "mismatch"


def test_missing_application_identity_is_unknown_not_verified():
    _, observation, verification = _verify_application_sequence(
        notepad_application=None,
        notepad_title=None,
        calculator_application=None,
        calculator_title=None,
    )

    assert observation.status == "succeeded"
    assert verification.status == "unknown"
    assert verification.passed is None
    assert verification.comparison.value == "insufficient_evidence"


def test_window_title_mention_from_unrelated_process_is_not_application_identity():
    _, observation, verification = _verify_application_sequence(
        notepad_application="msedge.exe",
        notepad_title="Notepad application information",
        typing_application="msedge.exe",
        typing_title="Notepad application information",
    )

    assert observation.status == "succeeded"
    assert verification.status == "failed"
    assert verification.passed is False


def test_screen_observer_emits_window_process_and_runtime_identity_without_ocr():
    observer = ScreenObserver(controller=object())
    observer.capture_screen = lambda: "screenshots/current.png"
    observer.get_screen_dimensions = lambda: (1200, 800)
    observer.get_active_window = lambda: ActiveWindow(
        title="Untitled - Notepad",
        application="ApplicationFrameHost.exe",
    )

    observed = observer.observe(
        task_id="task-observer-contract",
        plan_id="inner-plan",
        step_id=3,
        attempt_id="inner-attempt-3",
    )

    assert observed.screenshot_path == "screenshots/current.png"
    assert (observed.screen_width, observed.screen_height) == (1200, 800)
    assert observed.active_window_title == "Untitled - Notepad"
    assert observed.active_application == "ApplicationFrameHost.exe"
    assert observed.timestamp
    assert observed.observation_id
    assert observed.task_id == "task-observer-contract"
    assert observed.plan_id == "inner-plan"
    assert observed.step_id == 3
    assert observed.attempt_id == "inner-attempt-3"
    assert observed.visible_text is None
    assert not hasattr(observed, "process_id")

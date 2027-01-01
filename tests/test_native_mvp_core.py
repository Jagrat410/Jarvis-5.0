import pytest
from unittest.mock import Mock

from core.action_gateway import ActionGateway
from core.computer_actions import ActionValidationError, ActionValidator
from core.durable_memory import DurableMemory
from core.execution_policy import ExecutionPolicy
from core.working_memory import WorkingMemory


def test_native_working_memory_records_goal_and_persists_safe_task_state(tmp_path):
    durable = DurableMemory(tmp_path)
    memory = WorkingMemory(durable_memory=durable)

    task_id = memory.start_goal("Compare two options, then choose one")

    assert task_id
    assert memory.original_goal == "Compare two options, then choose one"
    saved = durable.load_task(task_id)
    assert saved is not None
    assert saved["task_id"] == task_id


def test_native_action_validator_accepts_bounded_actions_and_rejects_unknown():
    validator = ActionValidator()

    action = validator.validate({
        "action": "open_application",
        "application": "notepad",
    })
    assert action.action == "open_application"
    assert action.arguments == {"application": "notepad"}

    with pytest.raises(ActionValidationError):
        validator.validate({"action": "run_arbitrary_command", "command": "whoami"})


def test_native_gateway_with_disabled_policy_does_not_execute():
    executor = Mock()
    gateway = ActionGateway(
        executor=executor,
        policy=ExecutionPolicy(enabled=False),
    )

    result = gateway.execute({
        "action": "open_application",
        "application": "notepad",
    })

    assert not result.success
    assert result.status == "policy_denied"
    executor.execute.assert_not_called()


def test_native_core_components_import_without_starting_ui_or_audio():
    from core import action_gateway, computer_actions, screen_observer, working_memory

    assert action_gateway.ActionGateway
    assert computer_actions.ActionExecutor
    assert screen_observer.ScreenObserver
    assert working_memory.WorkingMemory

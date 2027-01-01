import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from Agentic_Workflows.connectors.standard import create_standard_registry
from Agentic_Workflows.workflows.builder import WorkflowBuilder
from Agentic_Workflows.workflows.definition import (
    WorkflowDefinition,
    WorkflowValidationError,
)
from Agentic_Workflows.workflows.engine import WorkflowEngine
from core.action_loader import discover_actions


def _engine(tmp_path, registry=None, gateway=None):
    return WorkflowEngine(
        str(tmp_path / "Agentic_Workflows"),
        registry or create_standard_registry(),
        gateway=gateway,
    )


def test_isolated_directory_and_environment_setup_files_exist():
    root = Path(__file__).resolve().parents[1] / "Agentic_Workflows"

    assert (root / "workflows").is_dir()
    assert (root / "connectors").is_dir()
    assert (root / "runs").is_dir()
    assert (root / "requirements.txt").is_file()
    assert (root / "setup_venv.bat").is_file()
    assert "Python standard library" in (root / "requirements.txt").read_text(
        encoding="utf-8"
    )


def test_builder_creates_valid_multi_step_workflow_and_persists_run(tmp_path):
    engine = _engine(tmp_path)
    definition = (
        WorkflowBuilder("welcome-flow", "Welcome workflow")
        .add_step("copy-name", "data.identity", {"value": "$input.customer"})
        .add_step(
            "render-message",
            "text.render",
            {
                "template": "Welcome, {customer}!",
                "values": {"customer": "$steps.copy-name.output"},
            },
        )
        .build()
    )

    validation = engine.validate(definition)
    created = engine.create(definition)
    result = engine.run("welcome-flow", {"customer": "Ada"})
    stored = engine.status(result["run_id"])

    assert validation["valid"] is True
    assert created["step_count"] == 2
    assert result["status"] == "completed"
    assert result["steps"]["render-message"]["output"] == "Welcome, Ada!"
    assert stored["status"] == "completed"
    assert (Path(created["path"])).is_file()
    assert (Path(tmp_path / "Agentic_Workflows" / "runs") /
            f"{result['run_id']}.json").is_file()


def test_retry_safe_connector_retries_with_bounded_attempts(tmp_path):
    calls = []
    registry = create_standard_registry()

    def intermittent(_inputs, _context):
        calls.append(len(calls) + 1)
        if len(calls) < 3:
            raise RuntimeError("temporary issue")
        return {"ok": True}

    registry.register("test.intermittent", intermittent, retry_safe=True)
    engine = _engine(tmp_path, registry)
    engine.create(
        WorkflowBuilder("retry-flow", "Retry flow")
        .add_step(
            "try-work",
            "test.intermittent",
            attempts=3,
            retry_delay_seconds=0,
        )
        .build()
    )

    result = engine.run("retry-flow")

    assert result["status"] == "completed"
    assert result["steps"]["try-work"]["attempt"] == 3
    assert calls == [1, 2, 3]
    assert sum(event["event"] == "step_attempt_failed" for event in result["events"]) == 2


def test_non_retry_safe_connector_fails_with_structured_error(tmp_path):
    calls = []
    registry = create_standard_registry()

    def fail(_inputs, _context):
        calls.append(True)
        raise ValueError("adapter rejected request")

    registry.register("test.once", fail)
    engine = _engine(tmp_path, registry)
    engine.create(
        WorkflowBuilder("failure-flow", "Failure flow")
        .add_step("call-once", "test.once", attempts=5)
        .build()
    )

    result = engine.run("failure-flow")

    assert result["status"] == "failed"
    assert len(calls) == 1
    assert result["error"] == {
        "step_id": "call-once",
        "detail": "ValueError: adapter rejected request",
    }
    assert result["steps"]["call-once"]["status"] == "failed"


def test_external_connector_waits_for_gateway_confirmation(tmp_path):
    class PendingGateway:
        callback = None

        def request_confirmed_external(self, _name, _details, callback):
            self.callback = callback
            return SimpleNamespace(status="confirmation_pending", message="pending")

    gateway = PendingGateway()
    registry = create_standard_registry()
    calls = []
    registry.register(
        "external.publish",
        lambda inputs, _context: calls.append(inputs["item"]) or "published",
        requires_confirmation=True,
    )
    assert registry.get("external.publish").requires_confirmation is True
    assert registry.get("data.identity").requires_confirmation is False
    engine = _engine(tmp_path, registry, gateway)
    engine.create(
        WorkflowBuilder("publish-flow", "Publish flow")
        .add_step("prepare-item", "data.identity", {"value": "$input.item"})
        .add_step(
            "publish-item",
            "external.publish",
            {"item": "$steps.prepare-item.output"},
        )
        .add_step(
            "record-result",
            "data.identity",
            {"value": "$steps.publish-item.output"},
        )
        .build()
    )

    pending = engine.run("publish-flow", {"item": "release-1"})

    assert pending["status"] == "awaiting_confirmation"
    assert pending["steps"]["prepare-item"]["output"] == "release-1"
    assert calls == []
    assert gateway.callback() == "Workflow publish-flow completed."
    completed = engine.status(pending["run_id"])
    assert completed["status"] == "completed"
    assert completed["steps"]["record-result"]["output"] == "published"
    assert calls == ["release-1"]


def test_resume_wait_reuses_in_session_hud_confirmation(tmp_path):
    class PendingGateway:
        callback = None
        requests = 0

        def request_confirmed_external(self, _name, _details, callback):
            self.requests += 1
            self.callback = callback
            return SimpleNamespace(status="confirmation_pending", message="pending")

    gateway = PendingGateway()
    calls = []
    registry = create_standard_registry()
    registry.register(
        "external.publish",
        lambda inputs, _context: calls.append(inputs["item"]) or "published",
        requires_confirmation=True,
    )
    engine = _engine(tmp_path, registry, gateway)
    engine.create(
        {
            "workflow_id": "resume-flow",
            "name": "Resume in-session",
            "steps": [
                {
                    "step_id": "publish",
                    "connector": "external.publish",
                    "inputs": {"item": "$input.item"},
                }
            ],
        }
    )

    pending = engine.run("resume-flow", {"item": "release-1"})
    assert pending["status"] == "awaiting_confirmation"
    assert pending["pending_step_id"] == "publish"
    assert gateway.requests == 1
    assert calls == []

    resumed = engine.resume(pending["run_id"])
    assert resumed["status"] == "awaiting_confirmation"
    assert gateway.requests == 1
    assert calls == []
    assert gateway.callback() == "Workflow resume-flow completed."

    completed = engine.status(pending["run_id"])
    assert completed["status"] == "completed"
    assert completed["pending_step_id"] is None
    assert completed["steps"]["publish"]["output"] == "published"
    assert calls == ["release-1"]
    assert "no action was repeated" in gateway.callback()
    assert calls == ["release-1"]


def test_resume_persisted_wait_after_engine_reload_reissues_confirmation(tmp_path):
    class PendingGateway:
        callback = None

        def request_confirmed_external(self, _name, _details, callback):
            self.callback = callback
            return SimpleNamespace(status="confirmation_pending", message="pending")

    root = tmp_path / "Agentic_Workflows"
    first_calls = []
    first_registry = create_standard_registry()
    first_registry.register(
        "external.publish",
        lambda inputs, _context: first_calls.append(inputs["item"]) or "published",
        requires_confirmation=True,
    )
    first_engine = WorkflowEngine(str(root), first_registry, gateway=PendingGateway())
    first_engine.create(
        {
            "workflow_id": "persisted-flow",
            "name": "Persisted approval",
            "steps": [
                {
                    "step_id": "prepare",
                    "connector": "data.identity",
                    "inputs": {"value": "$input.item"},
                },
                {
                    "step_id": "publish",
                    "connector": "external.publish",
                    "inputs": {"item": "$steps.prepare.output"},
                },
            ],
        }
    )
    pending = first_engine.run("persisted-flow", {"item": "release-1"})
    persisted_path = root / "runs" / f"{pending['run_id']}.json"
    assert json.loads(persisted_path.read_text(encoding="utf-8"))["status"] == (
        "awaiting_confirmation"
    )
    assert first_calls == []

    resumed_calls = []
    resumed_registry = create_standard_registry()
    resumed_registry.register(
        "external.publish",
        lambda inputs, _context: resumed_calls.append(inputs["item"])
        or {"published": inputs["item"]},
        requires_confirmation=True,
    )
    resumed_gateway = PendingGateway()
    resumed_engine = WorkflowEngine(
        str(root),
        resumed_registry,
        gateway=resumed_gateway,
    )

    requeued = resumed_engine.resume(pending["run_id"])

    assert requeued["status"] == "awaiting_confirmation"
    assert any(
        event["event"] == "confirmation_resume_requested"
        for event in requeued["events"]
    )
    assert resumed_calls == []
    assert resumed_gateway.callback() == "Workflow persisted-flow completed."
    completed = resumed_engine.status(pending["run_id"])
    assert completed["status"] == "completed"
    assert completed["steps"]["publish"]["output"] == {
        "published": "release-1"
    }
    assert resumed_calls == ["release-1"]


def test_tool_example_definition_validates_and_confirmation_resumes_exact_payload(
    tmp_path,
):
    from actions.agentic_workflows import WORKFLOW_EXAMPLE

    calls = []

    class PendingGateway:
        callback = None

        def request_confirmed_external(self, _name, _details, callback):
            self.callback = callback
            return SimpleNamespace(status="confirmation_pending", message="pending")

    registry = create_standard_registry()
    registry.register(
        "external.publish",
        lambda inputs, _context: calls.append(inputs["item"]) or {"published": True},
        requires_confirmation=True,
    )
    engine = _engine(tmp_path, registry, PendingGateway())

    parsed = WorkflowDefinition.from_dict(WORKFLOW_EXAMPLE)
    assert parsed.id == "approval-flow"
    assert parsed.steps[0].connector == "data.identity"
    assert parsed.steps[1].connector == "external.publish"
    assert parsed.steps[1].inputs["item"] == "$steps.prepare-item.output"
    assert engine.validate(parsed)["valid"] is True
    engine.create(parsed)

    pending = engine.run("approval-flow", {"item": "customer-42"})

    assert pending["status"] == "awaiting_confirmation"
    assert pending["steps"]["prepare-item"]["output"] == "customer-42"
    assert calls == []
    assert engine.gateway.callback() == "Workflow approval-flow completed."
    completed = engine.status(pending["run_id"])
    assert completed["status"] == "completed"
    assert completed["steps"]["publish-item"]["output"] == {"published": True}
    assert calls == ["customer-42"]


def test_invalid_workflow_and_missing_connectors_fail_validation(tmp_path):
    engine = _engine(tmp_path)
    with pytest.raises(WorkflowValidationError, match="unregistered value"):
        engine.validate(
            WorkflowBuilder("missing-flow", "Missing connector")
            .add_step("step-one", "unknown.adapter")
            .build()
        )
    with pytest.raises(WorkflowValidationError, match="integer from 1 to 5"):
        WorkflowBuilder("invalid-flow", "Invalid retry").add_step(
            "step-one",
            "data.identity",
            attempts=6,
        )


def test_action_is_discoverable_and_supports_create_validate_run_status(
    tmp_path,
    monkeypatch,
):
    import actions.agentic_workflows as action

    monkeypatch.setattr(action, "_ROOT", tmp_path / "Agentic_Workflows")
    monkeypatch.setattr(action, "_ENGINE", None)
    definition = {
        "workflow_id": "action-flow",
        "name": "Action workflow",
        "steps": [
            {
                "step_id": "first-step",
                "connector": "data.identity",
                "inputs": {"value": "$input.value"},
            }
        ],
    }

    created = action.agentic_workflows(
        {"operation": "create", "definition": definition}
    )
    validated = json.loads(
        action.agentic_workflows(
            {"operation": "validate", "definition": definition}
        )
    )
    run = json.loads(
        action.agentic_workflows(
            {
                "operation": "run",
                "workflow_id": "action-flow",
                "inputs": {"value": "done"},
            }
        )
    )
    status = json.loads(
        action.agentic_workflows({"operation": "status", "run_id": run["run_id"]})
    )

    assert "Workflow created: action-flow" in created
    assert validated["valid"] is True
    assert run["status"] == "completed"
    assert status["steps"]["first-step"]["output"] == "done"
    assert action.TOOL["name"] == "agentic_workflows"
    assert action.TOOL["parameters"]["properties"]["operation"]["enum"] == [
        "register_connector",
        "create",
        "list",
        "validate",
        "run",
        "resume",
        "status",
    ]
    description = action.TOOL["description"]
    assert all(
        name in description
        for name in (
            "data.identity",
            "data.merge",
            "text.render",
            "invoice.extract",
            "invoice.verify",
            "ledger.post",
        )
    )
    assert "$input.key" in description
    assert "$steps.step_id.output" in description
    assert "requires_confirmation=True" in description
    assert "Only ledger.post requires confirmation" in description
    assert json.dumps(action.WORKFLOW_EXAMPLE, separators=(",", ":")) in description
    assert json.dumps(
        action.APPROVAL_FLOW_RUN_EXAMPLE,
        separators=(",", ":"),
    ) in description
    assert "operation='resume'" in description
    assert json.dumps(
        action.APPROVAL_FLOW_REGISTER_EXAMPLE,
        separators=(",", ":"),
    ) in description
    assert "def handler(step_inputs: dict, context: dict)" in description
    assert "only after HUD approval" in description
    run_inputs_description = action.TOOL["parameters"]["properties"]["inputs"][
        "description"
    ]
    assert "operation='run'" in run_inputs_description
    assert "not the same" in run_inputs_description
    assert action.WORKFLOW_EXAMPLE["workflow_id"] == "approval-flow"
    assert action.WORKFLOW_EXAMPLE["steps"][1]["inputs"]["item"] == (
        "$steps.prepare-item.output"
    )
    tool_properties = action.TOOL["parameters"]["properties"]
    definition_properties = tool_properties["definition"]["properties"]
    assert tool_properties["workflow_id"]["pattern"] == r"^[a-z][a-z0-9_-]{0,63}$"
    assert tool_properties["definition"]["required"] == [
        "workflow_id",
        "name",
        "steps",
    ]
    assert set(definition_properties["steps"]["items"]["properties"]) == {
        "step_id",
        "connector",
        "inputs",
        "attempts",
        "retry_delay_seconds",
    }
    assert definition_properties["steps"]["items"]["required"] == [
        "step_id",
        "connector",
    ]
    registry = discover_actions(
        Path(__file__).resolve().parents[1] / "actions",
        logger=lambda _message: None,
    )
    assert registry.has("agentic_workflows")


def test_action_registers_confirmation_connector_and_runs_approval_flow(
    tmp_path,
    monkeypatch,
):
    import actions.agentic_workflows as action

    class PendingGateway:
        callback = None

        def request_confirmed_external(self, _name, _details, callback):
            self.callback = callback
            return SimpleNamespace(status="confirmation_pending", message="pending")

    gateway = PendingGateway()
    registry = action.create_standard_registry()
    monkeypatch.setattr(action, "_ROOT", tmp_path / "Agentic_Workflows")
    monkeypatch.setattr(action, "_CONNECTORS", registry)
    monkeypatch.setattr(action, "_ENGINE", None)
    monkeypatch.setattr(action, "ActionGateway", lambda: gateway)
    monkeypatch.delitem(
        sys.modules,
        "Agentic_Workflows.connectors.approval_example",
        raising=False,
    )

    registered = action.agentic_workflows(
        action.APPROVAL_FLOW_REGISTER_EXAMPLE
    )
    assert "Confirmation-gated connector registered: external.publish" in registered
    assert registry.get("external.publish").requires_confirmation is True
    persisted = json.loads(
        (tmp_path / "Agentic_Workflows" / "registered_connectors.json").read_text(
            encoding="utf-8"
        )
    )
    assert persisted == [
        {
            "connector_name": "external.publish",
            "handler_target": (
                "Agentic_Workflows.connectors.approval_example:publish"
            ),
            "requires_confirmation": True,
        }
    ]
    assert "Agentic_Workflows.connectors.approval_example" not in sys.modules

    created = action.agentic_workflows(
        {"operation": "create", "definition": action.WORKFLOW_EXAMPLE}
    )
    pending = json.loads(
        action.agentic_workflows(action.APPROVAL_FLOW_RUN_EXAMPLE)
    )

    assert "Workflow created: approval-flow" in created
    assert pending["status"] == "awaiting_confirmation"
    assert pending["inputs"] == {"item": "release-1"}
    assert pending["steps"]["prepare-item"]["output"] == "release-1"
    assert pending["steps"]["publish-item"]["status"] == "awaiting_confirmation"

    resumed_registry = action.create_standard_registry()
    monkeypatch.setattr(action, "_CONNECTORS", resumed_registry)
    monkeypatch.setattr(action, "_ENGINE", None)
    pending_after_reload = json.loads(
        action.agentic_workflows(
            {"operation": "resume", "run_id": pending["run_id"]}
        )
    )
    assert pending_after_reload["status"] == "awaiting_confirmation"
    assert "confirmation_resume_requested" in [
        event["event"] for event in pending_after_reload["events"]
    ]
    assert resumed_registry.get("external.publish").requires_confirmation is True
    assert gateway.callback() == "Workflow approval-flow completed."
    assert "Agentic_Workflows.connectors.approval_example" in sys.modules
    completed = json.loads(
        action.agentic_workflows(
            {"operation": "status", "run_id": pending["run_id"]}
        )
    )
    assert completed["status"] == "completed"
    assert completed["steps"]["publish-item"]["output"] == {
        "approved": True,
        "item": "release-1",
    }
    assert completed["events"][-1]["event"] == "run_completed"

    not_waiting = action.agentic_workflows(
        {"operation": "resume", "run_id": pending["run_id"]}
    )
    assert "'completed'" in not_waiting
    nonexistent = action.agentic_workflows(
        {"operation": "resume", "run_id": "missing-run"}
    )
    assert "run_id 'missing-run' does not exist" in nonexistent


def test_registration_operation_requires_confirm_flag_and_valid_local_target(
    tmp_path,
    monkeypatch,
):
    import actions.agentic_workflows as action

    monkeypatch.setattr(action, "_ROOT", tmp_path / "Agentic_Workflows")
    monkeypatch.setattr(action, "_CONNECTORS", action.create_standard_registry())
    monkeypatch.setattr(action, "_ENGINE", None)
    rejected = action.agentic_workflows(
        {
            **action.APPROVAL_FLOW_REGISTER_EXAMPLE,
            "requires_confirmation": False,
        }
    )
    assert "requires_confirmation=true" in rejected

    rejected_target = action.agentic_workflows(
        {
            **action.APPROVAL_FLOW_REGISTER_EXAMPLE,
            "handler_target": "os:system",
        }
    )
    assert "Agentic_Workflows.connectors.<module>:<function>" in rejected_target


def test_validation_diagnostics_show_rejected_fields_values_and_expected_formats(
    tmp_path,
    monkeypatch,
):
    with pytest.raises(WorkflowValidationError) as workflow_error:
        WorkflowDefinition.from_dict(
            {
                "workflow_id": "Approval Flow",
                "name": "Bad ID",
                "steps": [{"step_id": "step-one", "connector": "data.identity"}],
            }
        )
    assert "workflow_id" in str(workflow_error.value)
    assert "'Approval Flow'" in str(workflow_error.value)
    assert "^[a-z][a-z0-9_-]{0,63}$" in str(workflow_error.value)

    with pytest.raises(WorkflowValidationError) as step_error:
        WorkflowDefinition.from_dict(
            {
                "workflow_id": "bad-step",
                "name": "Bad step",
                "steps": [{"step_id": "Bad Step", "connector": "data.identity"}],
            }
        )
    assert "step_id" in str(step_error.value)
    assert "'Bad Step'" in str(step_error.value)
    assert "^[a-z][a-z0-9_-]{0,63}$" in str(step_error.value)

    import actions.agentic_workflows as action

    monkeypatch.setattr(action, "_ROOT", tmp_path / "Agentic_Workflows")
    monkeypatch.setattr(action, "_CONNECTORS", action.create_standard_registry())
    monkeypatch.setattr(action, "_ENGINE", None)
    invalid = action.agentic_workflows(
        {
            "operation": "create",
            "definition": {
                "workflow_id": "needs-connector",
                "name": "Missing connector",
                "steps": [
                    {
                        "step_id": "publish",
                        "connector": "external.missing",
                        "inputs": {},
                    }
                ],
            },
        }
    )
    assert "steps[].connector" in invalid
    assert "external.missing" in invalid
    assert "data.identity" in invalid


def test_step_and_run_inputs_require_json_object_values_with_actionable_errors(
    tmp_path,
    monkeypatch,
):
    with pytest.raises(WorkflowValidationError, match="field 'inputs'.*object/dictionary"):
        WorkflowDefinition.from_dict(
            {
                "workflow_id": "bad-inputs",
                "name": "Bad step inputs",
                "steps": [
                    {
                        "step_id": "first",
                        "connector": "data.identity",
                        "inputs": ["$input.value"],
                    }
                ],
            }
        )

    with pytest.raises(WorkflowValidationError, match="object keys to be strings"):
        WorkflowDefinition.from_dict(
            {
                "workflow_id": "bad-key",
                "name": "Bad input key",
                "steps": [
                    {
                        "step_id": "first",
                        "connector": "data.identity",
                        "inputs": {1: "$input.value"},
                    }
                ],
            }
        )

    import actions.agentic_workflows as action

    monkeypatch.setattr(action, "_ROOT", tmp_path / "Agentic_Workflows")
    monkeypatch.setattr(action, "_CONNECTORS", action.create_standard_registry())
    monkeypatch.setattr(action, "_ENGINE", None)
    created = action.agentic_workflows(
        {
            "operation": "create",
            "definition": {
                "workflow_id": "run-inputs",
                "name": "Run input validation",
                "steps": [
                    {
                        "step_id": "copy",
                        "connector": "data.identity",
                        "inputs": {"value": "$input.value"},
                    }
                ],
            },
        }
    )
    assert "Workflow created: run-inputs" in created
    rejected = action.agentic_workflows(
        {
            "operation": "run",
            "workflow_id": "run-inputs",
            "inputs": {"value": object()},
        }
    )
    assert "run field 'inputs'.value" in rejected
    assert "JSON-compatible" in rejected


def test_missing_run_input_reports_reference_and_available_input_keys(tmp_path):
    engine = _engine(tmp_path)
    engine.create(
        {
            "workflow_id": "a",
            "name": "Single-letter ID",
            "steps": [
                {
                    "step_id": "copy",
                    "connector": "data.identity",
                    "inputs": {"value": "$input.item"},
                }
            ],
        }
    )

    result = engine.run("a", {"other": "value"})

    assert result["status"] == "failed"
    assert "$input.item" in result["error"]["detail"]
    assert "'item'" in result["error"]["detail"]
    assert "['other']" in result["error"]["detail"]


def test_runtime_modules_do_not_import_protected_jarvis_features():
    root = Path(__file__).resolve().parents[1] / "Agentic_Workflows"
    protected = {
        "core.smc_engine",
        "core.market_data_client",
        "core.watchdog",
        "core.document_writer",
        "actions.document_creator",
    }

    for path in root.rglob("*.py"):
        source = path.read_text(encoding="utf-8")
        assert not any(module in source for module in protected)


def test_workflow_definitions_reject_non_json_data():
    with pytest.raises(WorkflowValidationError, match="JSON-compatible"):
        WorkflowDefinition.from_dict(
            {
                "id": "bad-data",
                "name": "Bad data",
                "steps": [
                    {
                        "id": "one",
                        "connector": "data.identity",
                        "inputs": {"value": object()},
                    }
                ],
            }
        )

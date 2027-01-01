"""JARVIS ActionRegistry adapter for the isolated workflow runtime."""

from __future__ import annotations

import ast
import importlib
import json
import os
import re
import tempfile
from pathlib import Path

from Agentic_Workflows.connectors.registry import ConnectorHandler, ConnectorRegistry
from Agentic_Workflows.connectors.standard import create_standard_registry
from Agentic_Workflows.workflows.definition import (
    WorkflowDefinition,
    WorkflowValidationError,
)
from Agentic_Workflows.workflows.engine import WorkflowEngine
from core.action_gateway import ActionGateway

_ROOT = Path(__file__).resolve().parents[1] / "Agentic_Workflows"
_CONNECTORS_DIR = Path(__file__).resolve().parents[1] / "Agentic_Workflows" / "connectors"
_CONNECTORS: ConnectorRegistry = create_standard_registry()
_ENGINE: WorkflowEngine | None = None
_CONNECTOR_CONFIG_LOADED: tuple[Path, int] | None = None
_HANDLER_TARGET = re.compile(
    r"^Agentic_Workflows\.connectors\.([A-Za-z_][A-Za-z0-9_]*):"
    r"([A-Za-z_][A-Za-z0-9_]*)$"
)
OPERATIONS = (
    "register_connector",
    "create",
    "list",
    "validate",
    "run",
    "resume",
    "status",
)
WORKFLOW_EXAMPLE = {
    "workflow_id": "approval-flow",
    "name": "Approval-gated publish",
    "steps": [
        {
            "step_id": "prepare-item",
            "connector": "data.identity",
            "inputs": {"value": "$input.item"},
        },
        {
            "step_id": "publish-item",
            "connector": "external.publish",
            "inputs": {"item": "$steps.prepare-item.output"},
        },
    ],
}
APPROVAL_FLOW_REGISTER_EXAMPLE = {
    "operation": "register_connector",
    "connector_name": "external.publish",
    "handler_target": "Agentic_Workflows.connectors.approval_example:publish",
    "requires_confirmation": True,
}
APPROVAL_FLOW_RUN_EXAMPLE = {
    "operation": "run",
    "workflow_id": "approval-flow",
    "inputs": {"item": "release-1"},
}
INVOICE_AUDIT_RUN_EXAMPLE = {
    "operation": "run",
    "workflow_id": "invoice-audit-flow",
    "inputs": {
        "invoice_path": "Agentic_Workflows/samples/invoices/invoice-valid.json",
        "purchase_order": {
            "po_number": "PO-2026-1042",
            "vendor": "Northstar Office Supply",
            "tax_id": "US-84-2719503",
            "tax_rate": 0.08,
            "line_items": [
                {
                    "sku": "PAPER-A4",
                    "description": "A4 copy paper, case",
                    "quantity": 10,
                    "unit_price": 4.5,
                }
            ],
        },
        "prior_invoice_ids": [],
    },
}


def register_workflow_connector(
    name: str,
    handler: ConnectorHandler,
    *,
    requires_confirmation: bool = False,
    retry_safe: bool = False,
) -> None:
    """Register an application-owned adapter before workflow create/run.

    The handler receives ``(step_inputs, context)``. Set
    ``requires_confirmation=True`` for external or high-impact side effects;
    set ``retry_safe=True`` only when repeating that operation is safe.
    """
    _CONNECTORS.register(
        name,
        handler,
        requires_confirmation=requires_confirmation,
        retry_safe=retry_safe,
    )


def _validate_handler_target(target: str) -> tuple[str, str]:
    match = _HANDLER_TARGET.fullmatch(str(target or "").strip())
    if not match:
        raise WorkflowValidationError(
            f"handler_target has value {target!r}; expected "
            "'Agentic_Workflows.connectors.<module>:<function>'."
        )
    module_name, function_name = match.groups()
    connectors_dir = _CONNECTORS_DIR.resolve()
    module_path = (connectors_dir / f"{module_name}.py").resolve()
    if module_path.parent != connectors_dir or not module_path.is_file():
        raise WorkflowValidationError(
            f"Connector handler module does not exist under connectors/: {module_name}"
        )
    try:
        module_ast = ast.parse(module_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, SyntaxError) as exc:
        raise WorkflowValidationError(
            f"Could not inspect connector handler module {module_name}: {exc}"
        ) from exc
    for node in module_ast.body:
        if isinstance(node, ast.FunctionDef) and node.name == function_name:
            positional = [*node.args.posonlyargs, *node.args.args]
            if len(positional) == 2 and not node.args.kwonlyargs:
                return module_name, function_name
            break
    raise WorkflowValidationError(
        f"Connector target {target!r} must name a synchronous top-level function "
        "with exactly two positional arguments: (step_inputs, context)."
    )


def _register_connector_target(
    connector_name: str,
    handler_target: str,
    *,
    requires_confirmation: bool,
    persist: bool = True,
) -> None:
    if requires_confirmation is not True:
        raise WorkflowValidationError(
            "register_connector requires requires_confirmation=true for external "
            "or high-impact connectors."
        )
    module_name, function_name = _validate_handler_target(handler_target)
    if not isinstance(connector_name, str):
        raise WorkflowValidationError(
            f"connector_name has value {connector_name!r}; expected a lowercase "
            "connector identifier such as 'external.publish'."
        )
    try:
        _CONNECTORS.get(connector_name.strip())
    except ValueError:
        pass
    else:
        raise WorkflowValidationError(
            f"connector_name {connector_name!r} is already registered; choose a "
            "unique lowercase connector name."
        )

    def lazy_handler(step_inputs, context):
        module = importlib.import_module(
            f"Agentic_Workflows.connectors.{module_name}"
        )
        handler = getattr(module, function_name, None)
        if not callable(handler):
            raise WorkflowValidationError(
                f"Connector target is no longer callable: {handler_target}"
            )
        return handler(step_inputs, context)

    normalized_name = connector_name.strip()
    _CONNECTORS.register(
        normalized_name,
        lazy_handler,
        requires_confirmation=True,
    )
    if persist:
        try:
            _persist_connector_target(normalized_name, handler_target)
        except (OSError, WorkflowValidationError) as exc:
            # Do not keep a registration active when it could not be restored on restart.
            _CONNECTORS.unregister(normalized_name)
            if isinstance(exc, WorkflowValidationError):
                raise
            raise WorkflowValidationError(
                f"Could not persist connector '{normalized_name}' to "
                f"{_ROOT / 'registered_connectors.json'}: {exc}"
            ) from exc


def _persist_connector_target(connector_name: str, handler_target: str) -> None:
    config_path = _ROOT / "registered_connectors.json"
    entries = []
    if config_path.is_file():
        try:
            entries = json.loads(config_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise WorkflowValidationError(
                f"Could not read persisted connector registry {config_path}: {exc}"
            ) from exc
        if not isinstance(entries, list):
            raise WorkflowValidationError(
                f"Persisted connector registry {config_path} has value "
                f"{entries!r}; expected an array of connector registration objects."
            )
        for index, entry in enumerate(entries):
            if not isinstance(entry, dict):
                raise WorkflowValidationError(
                    f"Persisted connector entry {index} has value {entry!r}; "
                    "expected an object."
                )
            required = {
                "connector_name",
                "handler_target",
                "requires_confirmation",
            }
            missing = sorted(required - entry.keys())
            if missing:
                raise WorkflowValidationError(
                    f"Persisted connector entry {index} is missing {missing!r}; "
                    f"expected keys {sorted(required)!r}."
                )
    entries = [entry for entry in entries if entry.get("connector_name") != connector_name]
    entries.append({
        "connector_name": connector_name,
        "handler_target": handler_target,
        "requires_confirmation": True,
    })
    config_path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=".registered-connectors-",
        suffix=".tmp",
        dir=config_path.parent,
        text=True,
    )
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            json.dump(entries, handle, indent=2)
            handle.write("\n")
        os.replace(temporary_name, config_path)
    finally:
        if os.path.exists(temporary_name):
            os.unlink(temporary_name)


def _load_persisted_connectors() -> None:
    global _CONNECTOR_CONFIG_LOADED
    config_path = (_ROOT / "registered_connectors.json").resolve()
    loaded_marker = (config_path, id(_CONNECTORS))
    if _CONNECTOR_CONFIG_LOADED == loaded_marker:
        return
    if not config_path.exists():
        _CONNECTOR_CONFIG_LOADED = loaded_marker
        return
    try:
        entries = json.loads(config_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise WorkflowValidationError(
            f"Could not load persisted connector registry {config_path}: {exc}"
        ) from exc
    if not isinstance(entries, list):
        raise WorkflowValidationError(
            f"Persisted connector registry {config_path} has value "
            f"{entries!r}; expected an array of connector registration objects."
        )
    loaded_names = []
    for index, entry in enumerate(entries):
        if not isinstance(entry, dict):
            raise WorkflowValidationError(
                f"Persisted connector entry {index} has value {entry!r}; "
                "expected an object with connector_name, handler_target, and "
                "requires_confirmation=true."
            )
        required = {"connector_name", "handler_target", "requires_confirmation"}
        missing = sorted(required - entry.keys())
        if missing:
            raise WorkflowValidationError(
                f"Persisted connector entry {index} is missing {missing!r}; "
                f"expected keys {sorted(required)!r}."
            )
        try:
            _register_connector_target(
                entry["connector_name"],
                entry["handler_target"],
                requires_confirmation=entry["requires_confirmation"],
                persist=False,
            )
            loaded_names.append(entry["connector_name"])
        except (WorkflowValidationError, TypeError, ValueError) as exc:
            for name in loaded_names:
                _CONNECTORS.unregister(name)
            raise WorkflowValidationError(
                f"Invalid persisted connector entry {index} in {config_path}: {exc}"
            ) from exc
    _CONNECTOR_CONFIG_LOADED = loaded_marker


def _engine() -> WorkflowEngine:
    global _ENGINE
    if _ENGINE is None:
        _load_persisted_connectors()
        _ENGINE = WorkflowEngine(
            str(_ROOT),
            _CONNECTORS,
            gateway=ActionGateway(),
        )
    return _ENGINE


def agentic_workflows(parameters=None, **_context) -> str:
    if not isinstance(parameters, dict):
        return (
            f"Workflow request rejected: parameters has value {parameters!r}; "
            "expected an object with an 'operation' field."
        )
    params = parameters
    raw_operation = params.get("operation")
    if not isinstance(raw_operation, str) or raw_operation.strip().lower() not in OPERATIONS:
        return (
            f"Workflow request rejected: field 'operation' has value "
            f"{raw_operation!r}; expected one of {list(OPERATIONS)!r}."
        )
    operation = raw_operation.strip().lower()
    try:
        runtime = _engine()
        if operation == "register_connector":
            required = ("connector_name", "handler_target", "requires_confirmation")
            missing = [key for key in required if key not in params]
            if missing:
                raise WorkflowValidationError(
                    "register_connector is missing required field(s) "
                    f"{missing!r}; expected keys are {list(required)!r}."
                )
            _register_connector_target(
                params["connector_name"],
                params["handler_target"],
                requires_confirmation=params["requires_confirmation"],
            )
            return (
                f"Confirmation-gated connector registered: "
                f"{params['connector_name']}"
            )
        if operation in {"create", "validate"}:
            definition = WorkflowDefinition.from_dict(params.get("definition"))
            report = runtime.validate(definition)
            if operation == "create":
                report = runtime.create(definition)
                return f"Workflow created: {definition.id} ({report['step_count']} steps)."
            return json.dumps(report, ensure_ascii=True)
        if operation == "list":
            return json.dumps(runtime.store.list_definitions(), ensure_ascii=True)
        if operation == "run":
            raw_workflow_id = params.get("workflow_id")
            if not isinstance(raw_workflow_id, str) or not raw_workflow_id.strip():
                raise WorkflowValidationError(
                    f"run field 'workflow_id' has value {raw_workflow_id!r}; expected "
                    "a non-empty 1-64 character lowercase identifier, e.g. "
                    "'approval-flow'."
                )
            workflow_id = raw_workflow_id.strip()
            run_inputs = params.get("inputs", {})
            if not isinstance(run_inputs, dict):
                raise WorkflowValidationError(
                    f"run field 'inputs' has value {run_inputs!r}; expected an object "
                    "mapping string input names to JSON-compatible values."
                )
            result = runtime.run(workflow_id, run_inputs)
            return json.dumps(result, ensure_ascii=True)
        if operation == "resume":
            raw_run_id = params.get("run_id")
            if not isinstance(raw_run_id, str) or not raw_run_id.strip():
                raise WorkflowValidationError(
                    f"resume field 'run_id' has value {raw_run_id!r}; expected a "
                    "non-empty run ID returned by operation='run'."
                )
            result = runtime.resume(raw_run_id.strip())
            return json.dumps(result, ensure_ascii=True)
        if operation == "status":
            raw_run_id = params.get("run_id")
            if not isinstance(raw_run_id, str) or not raw_run_id.strip():
                raise WorkflowValidationError(
                    f"status field 'run_id' has value {raw_run_id!r}; expected a "
                    "non-empty run ID returned by operation='run'."
                )
            run_id = raw_run_id.strip()
            return json.dumps(runtime.status(run_id), ensure_ascii=True)
    except WorkflowValidationError as exc:
        return f"Workflow request rejected: {exc}"
    except (TypeError, ValueError) as exc:
        return f"Workflow request rejected: {exc}"
    return f"Supported operations: {', '.join(OPERATIONS)}."


TOOL = {
    "name": "agentic_workflows",
    "description": (
        "Build, validate, run, resume, and inspect declarative multi-step workflows in the "
        "isolated Agentic_Workflows runtime. Canonical definition keys are "
        "{workflow_id, name, optional description, steps:[{step_id, connector, "
        "optional inputs:{...}, optional attempts, "
        "optional retry_delay_seconds}]}; step IDs are unique, 1-100 steps are allowed, "
        "attempts are 1-5, and delay is 0-5 seconds. The built-in registered connector "
        "names are exactly data.identity (returns inputs.value), data.merge "
        "(merges inputs.items, an array of objects), text.render (formats "
        "inputs.template using inputs.values), invoice.extract (normalizes invoice "
        "files/data), invoice.verify (audits invoice arithmetic and purchase-order "
        "limits), and ledger.post (appends a PASS audit record after HUD approval). "
        "Only ledger.post requires confirmation. Connector names are case-sensitive. "
        "Use '$input.key' to reference a run input and '$steps.step_id.output' "
        "(also '$steps.step_id') to reference the complete output of a completed "
        "earlier step; references must occupy the whole string. No connector beyond "
        "those built-ins is available unless application code explicitly registers "
        "it with register_workflow_connector(name, handler). Never invent connector "
        "names. invoice.extract and invoice.verify do not require confirmation; "
        "ledger.post always requires ActionGateway confirmation. Any registered connector "
        "with requires_confirmation=True pauses the run in awaiting_confirmation and "
        "submits it through ActionGateway; it runs and the workflow resumes only after "
        "HUD approval. Connector retries are honored only when that registered "
        "connector is retry_safe. Definitions cannot execute Python or shell code. "
        "The bundled invoice-audit-flow is already saved and chains "
        "invoice.extract -> invoice.verify -> ledger.post. Run inputs must include "
        "invoice_path, purchase_order (po_number, vendor, optional tax_id, tax_rate, "
        "and line_items with sku/description, quantity, unit_price), and "
        "prior_invoice_ids (an array of invoice-number strings). invoice.extract "
        "accepts JSON/text files and PDFs when pypdf or pdfplumber is installed. "
        "invoice.verify returns PASS or FLAGGED with discrepancies; ledger.post "
        "refuses FLAGGED records and only writes after HUD approval. Exact sample "
        f"run request: {json.dumps(INVOICE_AUDIT_RUN_EXAMPLE, separators=(',', ':'))}. "
        "To register an external connector, first create a trusted synchronous "
        "function under Agentic_Workflows/connectors/ with exactly this signature: "
        "def handler(step_inputs: dict, context: dict) -> JSON-compatible value. "
        "Then call operation='register_connector' with required arguments "
        "connector_name (lowercase connector identifier), handler_target "
        "('Agentic_Workflows.connectors.<module>:<function>'), and "
        "requires_confirmation=true. The target module is inspected without "
        "importing it; it is loaded only after HUD approval invokes the connector. "
        "Exact registration request: "
        f"{json.dumps(APPROVAL_FLOW_REGISTER_EXAMPLE, separators=(',', ':'))}. "
        "The sample target approval_example:publish is a local demonstration only; "
        "it does not publish externally. After registration, create this workflow: "
        f"{json.dumps(WORKFLOW_EXAMPLE, separators=(',', ':'))}. "
        "It uses built-in data.identity then external.publish, and publish-item "
        "pauses in ActionGateway awaiting HUD approval. To run it, call "
        f"{json.dumps(APPROVAL_FLOW_RUN_EXAMPLE, separators=(',', ':'))}. The "
        "run operation's top-level inputs is a JSON object of run input names to "
        "values (here item='release-1'); this is distinct from each step's "
        "inputs object, where '$input.item' resolves from the run input map. If run "
        "returns status='awaiting_confirmation', call operation='resume' with the "
        "returned run_id. This restores or reuses the pending approval wait; after a "
        "runtime restart it re-requests HUD approval, and does not execute the "
        "connector until approval. Resume is rejected if the run does not exist or "
        "its status is not 'awaiting_confirmation'."
    ),
    "parameters": {
        "type": "OBJECT",
        "properties": {
            "operation": {
                "type": "STRING",
                "enum": list(OPERATIONS),
                "description": (
                    "create/validate require definition; run requires workflow_id and "
                    "optional inputs; resume requires run_id of an awaiting_confirmation "
                    "run; status requires run_id; register_connector requires "
                    "connector_name, handler_target, and requires_confirmation=true; "
                    "list takes no additional fields."
                ),
            },
            "connector_name": {
                "type": "STRING",
                "pattern": "^[a-z][a-z0-9_.-]{0,95}$",
                "minLength": 1,
                "maxLength": 96,
                "description": (
                    "Required for register_connector; lowercase connector name, "
                    "for example external.publish."
                ),
            },
            "handler_target": {
                "type": "STRING",
                "pattern": "^Agentic_Workflows\\.connectors\\.[A-Za-z_][A-Za-z0-9_]*:[A-Za-z_][A-Za-z0-9_]*$",
                "description": (
                    "Required for register_connector. Exact format "
                    "Agentic_Workflows.connectors.<module>:<function>; function "
                    "must be synchronous and accept (step_inputs, context)."
                ),
            },
            "requires_confirmation": {
                "type": "BOOLEAN",
                "description": (
                    "Required for register_connector and must be true. The connector "
                    "will pause through ActionGateway until HUD approval."
                ),
            },
            "definition": {
                "type": "OBJECT",
                "description": (
                    "For create/validate: an object with workflow_id (1-64 lowercase "
                    "identifier), name, optional description, and steps (1-100 entries). "
                    "Use these exact property names."
                ),
                "properties": {
                    "workflow_id": {
                        "type": "STRING",
                        "pattern": "^[a-z][a-z0-9_-]{0,63}$",
                        "minLength": 1,
                        "maxLength": 64,
                    },
                    "name": {"type": "STRING", "minLength": 1, "maxLength": 120},
                    "description": {"type": "STRING", "maxLength": 1000},
                    "steps": {
                        "type": "ARRAY",
                        "minItems": 1,
                        "maxItems": 100,
                        "items": {
                            "type": "OBJECT",
                            "properties": {
                                "step_id": {
                                    "type": "STRING",
                                    "pattern": "^[a-z][a-z0-9_-]{0,63}$",
                                    "minLength": 1,
                                    "maxLength": 64,
                                },
                                "connector": {
                                    "type": "STRING",
                                    "pattern": "^[a-z][a-z0-9_.-]{0,95}$",
                                    "minLength": 1,
                                    "maxLength": 96,
                                    "description": (
                                        "Must already be registered. Built-ins: "
                                        "data.identity, data.merge, text.render, "
                                        "invoice.extract, invoice.verify, ledger.post. "
                                        "ledger.post requires confirmation; custom "
                                        "connectors must be registered first."
                                    ),
                                },
                                "inputs": {
                                    "type": "OBJECT",
                                    "description": (
                                        "Connector arguments. Full-string references may be "
                                        "'$input.<key>' or '$steps.<earlier_step_id>.output'."
                                    ),
                                },
                                "attempts": {
                                    "type": "INTEGER",
                                    "minimum": 1,
                                    "maximum": 5,
                                },
                                "retry_delay_seconds": {
                                    "type": "NUMBER",
                                    "minimum": 0,
                                    "maximum": 5,
                                },
                            },
                            "required": ["step_id", "connector"],
                        },
                    },
                },
                "required": ["workflow_id", "name", "steps"],
            },
            "workflow_id": {
                "type": "STRING",
                "pattern": "^[a-z][a-z0-9_-]{0,63}$",
                "minLength": 1,
                "maxLength": 64,
                "description": (
                    "ID from a saved definition; 1-64 characters, starts with a "
                    "lowercase letter, then lowercase letters, digits, '_' or '-'."
                ),
            },
            "run_id": {
                "type": "STRING",
                "description": (
                    "Required by resume/status. Use the run_id returned from run; "
                    "resume only accepts a run whose persisted status is "
                    "'awaiting_confirmation'."
                ),
            },
            "inputs": {
                "type": "OBJECT",
                "description": (
                    "Only used by operation='run': a dictionary/object mapping "
                    "string input names to JSON-compatible values (nested objects, "
                    "arrays, strings, numbers, booleans, or null), e.g. "
                    "{\"item\":\"release-1\"}. "
                    "For invoice-audit-flow, provide invoice_path, purchase_order, "
                    "and prior_invoice_ids as shown in the tool description. "
                    "A step input '$input.item' resolves from this object. This is "
                    "not the same as a workflow definition step's inputs object."
                ),
            },
        },
        "required": ["operation"],
    },
    "handler": agentic_workflows,
    "tier": "extra",
    "brief": "Build, validate, run, or inspect a multi-step workflow.",
}

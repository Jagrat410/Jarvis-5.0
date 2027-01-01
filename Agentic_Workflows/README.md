# Agentic Workflows

An isolated, standard-library workflow runtime for building and running
validated multi-step workflows. Runtime definitions and run snapshots are kept
in this directory; JARVIS reaches it through the `agentic_workflows` action.

## Setup

Run `setup_venv.bat` to create the local `.venv` and install the isolated
requirements. There are currently no third-party runtime dependencies.

## Workflow model

Definitions are declarative JSON: each ordered step names an explicitly
registered connector and JSON inputs. Inputs may reference run data with
`$input.key` or an earlier step result with `$steps.step_id.output`. No Python
or shell code is evaluated from a workflow definition.

Built-in connectors are local and deterministic: `data.identity`, `data.merge`,
`text.render`, `invoice.extract`, `invoice.verify`, and `ledger.post`.
`invoice.extract` and `invoice.verify` do not require confirmation;
`ledger.post` is confirmation-gated.
Integrators may register adapters on `ConnectorRegistry` (or use
`register_workflow_connector` in the JARVIS process), but workflow definitions
must use the exact registered name. Any connector performing an external or
high-impact action must be registered with `requires_confirmation=True`; the
runtime submits it to the existing `ActionGateway`, puts the run in
`awaiting_confirmation`, and pauses until the HUD confirmation callback executes.

An example definition is:

```json
{
  "workflow_id": "welcome-flow",
  "name": "Welcome workflow",
  "steps": [
    {
      "step_id": "copy-name",
      "connector": "data.identity",
      "inputs": {"value": "$input.customer"}
    },
    {
      "step_id": "render-message",
      "connector": "text.render",
      "inputs": {
        "template": "Welcome, {customer}!",
        "values": {"customer": "$steps.copy-name.output"}
      }
    }
  ]
}
```

References must be the whole input string: `$input.key`,
`$steps.step_id.output` (or the equivalent `$steps.step_id`).

## Confirmation-gated example

Register a connector first with the action operation `register_connector` and
all three required fields:

```json
{
  "operation": "register_connector",
  "connector_name": "external.publish",
  "handler_target": "Agentic_Workflows.connectors.approval_example:publish",
  "requires_confirmation": true
}
```

The target must name a synchronous top-level function in a module under
`Agentic_Workflows/connectors/`, with exactly two positional arguments:
`handler(step_inputs: dict, context: dict) -> JSON-compatible value`. The
included `approval_example.publish` only returns a local approval receipt; it
does not publish externally. The target module is loaded only after approval.
After registration, create this definition:

```json
{
  "workflow_id": "approval-flow",
  "name": "Approval-gated publish",
  "steps": [
    {
      "step_id": "prepare-item",
      "connector": "data.identity",
      "inputs": {"value": "$input.item"}
    },
    {
      "step_id": "publish-item",
      "connector": "external.publish",
      "inputs": {"item": "$steps.prepare-item.output"}
    }
  ]
}
```

The `publish-item` step pauses with `awaiting_confirmation`; ActionGateway runs
it and advances the next step only after HUD approval.

Run it with operation `run`, `workflow_id` set to `approval-flow`, and top-level
`inputs` set to `{"item":"release-1"}`. This run-level map provides the value
referenced by `$input.item`.

Connector registrations are persisted atomically in
`registered_connectors.json` using connector names and local handler targets.
The registry is reloaded and revalidated when the action runtime starts; handler
modules are still imported only when the confirmation callback is approved.
Workflow definitions use `workflow_id` and each step uses `step_id`,
`connector`, and an optional `inputs` dictionary. Step/run input objects accept
nested JSON values; references such as `$input.item` and
`$steps.prepare-item.output` are resolved only when they occupy the entire
string value.

Retries are bounded to five attempts and only applied to connectors explicitly
marked `retry_safe`. Every run writes structured state and event records under
`runs/`. Failed connectors produce a persisted failure status and error detail.
If a run is persisted with `status="awaiting_confirmation"`, call `resume` with
its `run_id`. In the same runtime this reuses the pending HUD confirmation; after
a runtime restart it reconstructs the waiting connector from the persisted run,
definition, and connector registration, then requests HUD approval again. It
does not execute the connector without approval.

## Invoice audit workflow

The ready-to-run definition is `workflows/invoice-audit-flow.json`. It chains
`invoice.extract` -> `invoice.verify` -> `ledger.post`. Its run inputs are:

- `invoice_path`: path to an invoice file. JSON and labeled text are supported;
  PDF text extraction uses `pypdf` or `pdfplumber` when either is installed.
- `purchase_order`: the expected PO object, including `po_number`, `vendor`,
  `tax_rate`, and `line_items` with `sku`/`description`, `quantity`, and
  `unit_price`.
- `prior_invoice_ids`: an array of previously processed invoice-number strings.

The sample pair is in `samples/invoices/purchase-order.json` and
`samples/invoices/invoice-valid.json`. `invoice-mismatch.json` deliberately
exceeds the PO unit price and uses an incorrect tax rate and tax amount. The
bundled definition is already present in the default runtime's workflow
directory; use operation `list` to confirm it is available, then call operation
`run`. If using a separate runtime root, create the definition there once from
this JSON template. A `FLAGGED` audit is never written to the ledger;
`ledger.post` rejects it even if a confirmation callback is invoked. Passing
audits pause at
`ledger.post` until ActionGateway/HUD approval. Approved entries are atomically
persisted to `data/approved_ledger.json`; posting is idempotent by invoice
number, and verification also checks that ledger for previously approved
invoices.

## JARVIS action

`agentic_workflows` supports `register_connector`, `create`, `list`, `validate`,
`run`, `resume`, and `status`.
Creating definitions only persists declarative workflow data; running one
requires every connector to be present in the process-local allowlist.

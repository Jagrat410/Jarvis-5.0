import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from Agentic_Workflows.connectors.invoice_audit import (
    extract_invoice,
    post_ledger_entry,
    verify_invoice,
)
from Agentic_Workflows.connectors.standard import create_standard_registry
from Agentic_Workflows.workflows.engine import WorkflowEngine

_PROJECT_ROOT = Path(__file__).resolve().parents[1]
_WORKFLOW_ROOT = _PROJECT_ROOT / "Agentic_Workflows"
_SAMPLE_ROOT = _WORKFLOW_ROOT / "samples" / "invoices"


def _read_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def _sample_inputs(invoice_name="invoice-valid.json"):
    return {
        "invoice_path": str(_SAMPLE_ROOT / invoice_name),
        "purchase_order": _read_json(_SAMPLE_ROOT / "purchase-order.json"),
        "prior_invoice_ids": [],
    }


def test_invoice_extraction_normalizes_sample_and_labeled_text():
    extracted = extract_invoice(
        {"invoice_path": str(_SAMPLE_ROOT / "invoice-valid.json")},
        {},
    )
    assert extracted == {
        "vendor": "Northstar Office Supply",
        "tax_id": "US-84-2719503",
        "invoice_number": "NS-INV-2026-0881",
        "invoice_date": "2026-11-18",
        "line_items": [
            {
                "description": "A4 copy paper, case",
                "quantity": 10,
                "unit_price": 4.5,
                "line_total": 45,
                "sku": "PAPER-A4",
            }
        ],
        "subtotal": 45,
        "tax_amount": 3.6,
        "tax_rate": 0.08,
        "total_amount": 48.6,
    }

    text_invoice = extract_invoice(
        {
            "text": (
                "Vendor: Northstar Office Supply\n"
                "Tax ID: US-84-2719503\n"
                "Invoice Number: TEXT-100\n"
                "Invoice Date: 11/18/2026\n"
                "Tax Rate: 8%\n"
                "Line Item: Paper | 2 | 4.50 | 9.00\n"
                "Subtotal: 9.00\n"
                "Tax Amount: 0.72\n"
                "Total Amount: 9.72\n"
            )
        },
        {},
    )
    assert text_invoice["invoice_number"] == "TEXT-100"
    assert text_invoice["invoice_date"] == "2026-11-18"
    assert text_invoice["line_items"][0]["line_total"] == 9


def test_invoice_verification_flags_overcharge_tax_mismatch_and_duplicate(tmp_path):
    invoice = extract_invoice(
        {"invoice_path": str(_SAMPLE_ROOT / "invoice-mismatch.json")},
        {"runtime_root": str(tmp_path / "Agentic_Workflows")},
    )
    po = _read_json(_SAMPLE_ROOT / "purchase-order.json")

    result = verify_invoice(
        {"invoice": invoice, "purchase_order": po, "prior_invoice_ids": []},
        {"runtime_root": str(tmp_path / "Agentic_Workflows")},
    )

    assert result["status"] == "FLAGGED"
    assert any("exceeds PO limit 4.50" in issue for issue in result["discrepancies"])
    assert any("does not match PO tax rate 8%" in issue for issue in result["discrepancies"])
    assert any("requires 4.20" in issue for issue in result["discrepancies"])
    assert result["audit_summary"].startswith("FLAGGED:")
    with pytest.raises(ValueError, match="status must be 'PASS'"):
        post_ledger_entry(
            {"audit_record": result},
            {"runtime_root": str(_WORKFLOW_ROOT)},
        )

    duplicate = verify_invoice(
        {
            "invoice": {
                **invoice,
                "invoice_number": "NS-INV-2026-0881",
            },
            "purchase_order": po,
            "prior_invoice_ids": ["NS-INV-2026-0881"],
        },
        {"runtime_root": str(tmp_path / "Agentic_Workflows")},
    )
    assert duplicate["status"] == "FLAGGED"
    assert any("already appears in prior_invoice_ids" in issue for issue in duplicate["discrepancies"])


def test_invoice_verification_flags_quantity_limit_and_vendor_tax_id_mismatch(tmp_path):
    invoice = extract_invoice(
        {"invoice_path": str(_SAMPLE_ROOT / "invoice-valid.json")},
        {},
    )
    invoice["line_items"][0]["quantity"] = 11
    invoice["line_items"][0]["line_total"] = 49.5
    invoice["subtotal"] = 49.5
    invoice["tax_amount"] = 3.96
    invoice["total_amount"] = 53.46
    purchase_order = _read_json(_SAMPLE_ROOT / "purchase-order.json")
    purchase_order["tax_id"] = "US-00-0000000"

    result = verify_invoice(
        {
            "invoice": invoice,
            "purchase_order": purchase_order,
            "prior_invoice_ids": [],
        },
        {"runtime_root": str(tmp_path / "Agentic_Workflows")},
    )

    assert result["status"] == "FLAGGED"
    assert any("exceeds PO quantity limit 10" in issue for issue in result["discrepancies"])
    assert any("does not match PO" in issue and "tax_id" in issue
               for issue in result["discrepancies"])


def test_invoice_audit_workflow_pauses_then_persists_approved_ledger(tmp_path):
    class PendingGateway:
        callback = None

        def request_confirmed_external(self, name, details, callback):
            assert "post-ledger-entry" in name
            assert "ledger.post" in details
            self.callback = callback
            return SimpleNamespace(status="confirmation_pending", message="pending")

    root = tmp_path / "Agentic_Workflows"
    gateway = PendingGateway()
    registry = create_standard_registry()
    assert registry.get("ledger.post").requires_confirmation is True
    assert registry.get("invoice.extract").requires_confirmation is False
    assert registry.get("invoice.verify").requires_confirmation is False
    engine = WorkflowEngine(str(root), registry, gateway=gateway)
    definition = _read_json(_WORKFLOW_ROOT / "workflows" / "invoice-audit-flow.json")
    engine.create(definition)

    pending = engine.run("invoice-audit-flow", _sample_inputs())

    assert pending["status"] == "awaiting_confirmation"
    assert pending["pending_step_id"] == "post-ledger-entry"
    assert pending["steps"]["extract-invoice"]["output"]["invoice_number"] == (
        "NS-INV-2026-0881"
    )
    assert pending["steps"]["verify-invoice"]["output"]["status"] == "PASS"
    ledger_path = root / "data" / "approved_ledger.json"
    assert not ledger_path.exists()

    assert gateway.callback() == "Workflow invoice-audit-flow completed."
    completed = engine.status(pending["run_id"])
    assert completed["status"] == "completed"
    assert completed["steps"]["post-ledger-entry"]["output"]["status"] == "posted"
    entries = _read_json(ledger_path)
    assert len(entries) == 1
    assert entries[0]["invoice_number"] == "NS-INV-2026-0881"
    assert entries[0]["audit_record"]["status"] == "PASS"
    duplicate = verify_invoice(
        {
            "invoice": completed["steps"]["extract-invoice"]["output"],
            "purchase_order": _sample_inputs()["purchase_order"],
            "prior_invoice_ids": [],
        },
        {"runtime_root": str(root)},
    )
    assert duplicate["status"] == "FLAGGED"
    assert any(
        "already exists in the approved ledger" in issue
        for issue in duplicate["discrepancies"]
    )

    assert "no action was repeated" in gateway.callback()
    assert len(_read_json(ledger_path)) == 1


def test_ledger_post_is_idempotent_by_invoice_number(tmp_path):
    audit_record = {
        "status": "PASS",
        "audit_summary": "PASS: test audit.",
        "invoice": {"invoice_number": "INV-IDEMPOTENT-1"},
    }
    context = {"runtime_root": str(tmp_path / "Agentic_Workflows")}

    first = post_ledger_entry({"audit_record": audit_record}, context)
    second = post_ledger_entry({"audit_record": audit_record}, context)

    assert first["status"] == "posted"
    assert second["status"] == "already_posted"
    entries = _read_json(
        tmp_path / "Agentic_Workflows" / "data" / "approved_ledger.json"
    )
    assert len(entries) == 1


def test_action_invoice_example_matches_bundled_workflow_template():
    from actions.agentic_workflows import INVOICE_AUDIT_RUN_EXAMPLE, TOOL

    definition = _read_json(_WORKFLOW_ROOT / "workflows" / "invoice-audit-flow.json")
    connectors = [step["connector"] for step in definition["steps"]]

    assert connectors == ["invoice.extract", "invoice.verify", "ledger.post"]
    assert INVOICE_AUDIT_RUN_EXAMPLE["workflow_id"] == definition["workflow_id"]
    assert set(INVOICE_AUDIT_RUN_EXAMPLE["inputs"]) == {
        "invoice_path",
        "purchase_order",
        "prior_invoice_ids",
    }
    assert "ledger.post refuses FLAGGED records" in TOOL["description"]
    assert "Only ledger.post requires confirmation" in TOOL["description"]

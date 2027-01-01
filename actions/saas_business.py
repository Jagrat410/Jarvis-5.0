"""HUD ActionRegistry entry point for the isolated SaaS lifecycle tools."""

from __future__ import annotations

from pathlib import Path

from SaaS_Microservices_Business.autonomous_marketer import AutonomousMarketer
from SaaS_Microservices_Business.billing_gateway import BillingGateway
from SaaS_Microservices_Business.saas_factory import SaaSFactory

_ROOT = Path(__file__).resolve().parents[1] / "SaaS_Microservices_Business"


def _resolve_name(params: dict) -> str:
    for key in ("name", "product_name", "project_name"):
        value = params.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def saas_business(parameters=None, **_context):
    params = parameters or {}
    operation = str(params.get("operation") or "").strip().lower()
    factory = SaaSFactory(_ROOT)
    if operation == "scaffold":
        project = factory.scaffold_project(
            _resolve_name(params),
            params.get("description", ""),
            params.get("files", {}),
        )
        return f"Scaffolded isolated Micro-SaaS project at {project}."
    if operation == "verify":
        report = factory.verify_project(_resolve_name(params))
        message = (
            f"Verification {'passed' if report['release_ready'] else 'failed'} "
            f"for {report['project']}: lint and unit tests "
            f"{'both passed' if report['release_ready'] else 'must both pass before release'}."
        )
        if report.get("is_default_scaffold"):
            message += (
                " WARNING: app.py is still the untouched starter scaffold; "
                "no custom application logic has been built."
            )
        if not report["release_ready"]:
            gates = report.get("gates", {})
            details = []
            for label, key, gate_name in (
                ("lint", "lint_output", "lint"),
                ("tests", "test_output", "tests"),
            ):
                output = str(report.get(key) or "").strip()
                if not output:
                    gate = gates.get(gate_name, {})
                    output = str(gate.get("error") or gate.get("output") or "").strip()
                if output:
                    details.append(f"{label}: {' '.join(output.split())[-400:]}")
            if details:
                message += " Failure details: " + " | ".join(details)
        return message
    if operation == "package":
        name = _resolve_name(params)
        package = factory.package_project(name, windowed=params.get("windowed"))
        executable = package["executable"]
        message = f"Verified Windows package created: {executable}"
        if package["windowed"]:
            message += " (windowed GUI build)"
        if factory.is_default_scaffold(name):
            message += (
                " WARNING: this package contains the untouched starter scaffold; "
                "no custom application logic has been built."
            )
        return message
    if operation in {"stage_marketing", "stage_campaign"}:
        path = AutonomousMarketer(_ROOT).research_and_stage(
            _resolve_name(params),
            params.get("problem_solved", ""),
            lambda *_args: params.get("leads", []),
            limit=int(params.get("limit", 25)),
        )
        return f"Campaign draft staged locally and not sent: {path}"
    if operation == "publish":
        result = factory.publish_project(
            _resolve_name(params),
            params.get("remote_url", ""),
        )
        return f"{result.status}: {result.message}"
    if operation == "stage_schema":
        migration = factory.stage_supabase_schema(
            _resolve_name(params),
            params.get("schema_sql", ""),
        )
        return f"Supabase schema staged locally; it has not been applied: {migration}"
    if operation == "create_price":
        result = BillingGateway().request_price_creation(
            _resolve_name(params),
            params.get("unit_amount"),
            params.get("currency", "usd"),
            interval=params.get("interval", "month"),
        )
        return f"{result.status}: {result.message}"
    if operation == "create_checkout":
        result = BillingGateway().request_checkout_link(
            params.get("price_id", ""),
            params.get("success_url", ""),
            params.get("cancel_url", ""),
        )
        return f"{result.status}: {result.message}"
    return (
        "Supported operations: scaffold, verify, package, publish, stage_schema, "
        "create_price, create_checkout, stage_marketing. "
        "Publishing, billing, and delivery require configured adapters and HUD confirmation."
    )


TOOL = {
    "name": "saas_business",
    "description": (
        "ONLY manages SaaS lifecycle operations: scaffold, verify, package, publish, "
        "stage_schema, create_price, create_checkout, and stage_marketing. "
        "It NEVER edits or modifies application source code or tests inside "
        "SaaS_Microservices_Business\\micro_repos\\<project>\\. "
        "If asked to implement, update, or fix application logic or tests, FIRST call "
        "code_helper with action='edit' and the target file_path, or file_controller "
        "with action='write' on the target files in that project directory before "
        "calling saas_business verify or package. Never claim source edits unless the "
        "editing tool confirms the file was saved. It can stage marketing drafts but "
        "does not send them. External publishing, payment, database, email, and "
        "marketing delivery always require configured adapters and explicit "
        "ActionGateway HUD confirmation."
    ),
    "parameters": {
        "type": "OBJECT",
        "properties": {
            "operation": {
                "type": "STRING",
                "enum": [
                    "scaffold", "verify", "package", "stage_marketing",
                    "publish", "stage_schema", "create_price", "create_checkout",
                ],
            },
            "name": {"type": "STRING"},
            "windowed": {"type": "BOOLEAN"},
            "description": {"type": "STRING"},
            "files": {"type": "OBJECT"},
            "product_name": {"type": "STRING"},
            "project_name": {"type": "STRING"},
            "problem_solved": {"type": "STRING"},
            "leads": {"type": "ARRAY", "items": {"type": "OBJECT"}},
            "limit": {"type": "INTEGER", "minimum": 1, "maximum": 50},
            "remote_url": {"type": "STRING"},
            "schema_sql": {"type": "STRING"},
            "unit_amount": {"type": "INTEGER"},
            "currency": {"type": "STRING"},
            "interval": {"type": "STRING", "enum": ["month", "year"]},
            "price_id": {"type": "STRING"},
            "success_url": {"type": "STRING"},
            "cancel_url": {"type": "STRING"},
        },
        "required": ["operation"],
    },
    "handler": saas_business,
    "tier": "extra",
    "brief": "Scaffold, verify, package, or stage a Micro-SaaS product.",
}

"""Small deterministic connectors suitable for local workflow composition."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from .invoice_audit import extract_invoice, post_ledger_entry, verify_invoice
from .registry import ConnectorRegistry


def _identity(inputs: dict[str, Any], _context: dict[str, Any]) -> Any:
    return inputs.get("value")


def _merge(inputs: dict[str, Any], _context: dict[str, Any]) -> dict[str, Any]:
    merged: dict[str, Any] = {}
    items = inputs.get("items", [])
    if not isinstance(items, list):
        raise TypeError("'items' must be a list of objects.")
    for item in items:
        if not isinstance(item, Mapping):
            raise TypeError("Every item to merge must be an object.")
        merged.update(item)
    return merged


def _render(inputs: dict[str, Any], _context: dict[str, Any]) -> str:
    template = inputs.get("template")
    values = inputs.get("values", {})
    if not isinstance(template, str) or not isinstance(values, Mapping):
        raise TypeError("'template' must be text and 'values' must be an object.")
    return template.format_map(dict(values))


def create_standard_registry() -> ConnectorRegistry:
    """Return local workflow connectors, including a confirmation-gated ledger writer."""
    registry = ConnectorRegistry()
    registry.register("data.identity", _identity, retry_safe=True)
    registry.register("data.merge", _merge, retry_safe=True)
    registry.register("text.render", _render, retry_safe=True)
    registry.register("invoice.extract", extract_invoice, retry_safe=True)
    registry.register("invoice.verify", verify_invoice, retry_safe=True)
    registry.register(
        "ledger.post",
        post_ledger_entry,
        requires_confirmation=True,
    )
    return registry

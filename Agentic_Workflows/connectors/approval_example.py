"""Local-only handler used to demonstrate confirmation-gated registration."""

from __future__ import annotations

from typing import Any


def publish(step_inputs: dict[str, Any], _context: dict[str, Any]) -> dict[str, Any]:
    """Return a local approval receipt; this example does not publish externally."""
    if "item" not in step_inputs:
        raise ValueError("step_inputs.item is required.")
    return {"approved": True, "item": step_inputs["item"]}

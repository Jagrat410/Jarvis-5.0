"""Allowlisted connector registry used by workflow steps."""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

_CONNECTOR_NAME = re.compile(r"^[a-z][a-z0-9_.-]{0,95}$")
ConnectorHandler = Callable[[dict[str, Any], dict[str, Any]], Any]


class ConnectorError(ValueError):
    """Raised for invalid or unknown connector registrations."""


@dataclass(frozen=True)
class ConnectorSpec:
    name: str
    handler: ConnectorHandler
    requires_confirmation: bool = False
    retry_safe: bool = False


class ConnectorRegistry:
    """Holds only explicitly registered in-process connector handlers."""

    def __init__(self) -> None:
        self._connectors: dict[str, ConnectorSpec] = {}

    def register(
        self,
        name: str,
        handler: ConnectorHandler,
        *,
        requires_confirmation: bool = False,
        retry_safe: bool = False,
        replace: bool = False,
    ) -> ConnectorSpec:
        normalized = str(name or "").strip()
        if not _CONNECTOR_NAME.fullmatch(normalized):
            raise ConnectorError("Connector names must be 2-96 lowercase identifier characters.")
        if not callable(handler):
            raise ConnectorError("Connector handler must be callable.")
        if normalized in self._connectors and not replace:
            raise ConnectorError(f"Connector is already registered: {normalized}")
        spec = ConnectorSpec(
            name=normalized,
            handler=handler,
            requires_confirmation=bool(requires_confirmation),
            retry_safe=bool(retry_safe),
        )
        self._connectors[normalized] = spec
        return spec

    def get(self, name: str) -> ConnectorSpec:
        try:
            return self._connectors[name]
        except KeyError as exc:
            raise ConnectorError(f"Connector is not registered: {name}") from exc

    def unregister(self, name: str) -> None:
        try:
            del self._connectors[name]
        except KeyError as exc:
            raise ConnectorError(f"Connector is not registered: {name}") from exc

    def names(self) -> list[str]:
        return sorted(self._connectors)

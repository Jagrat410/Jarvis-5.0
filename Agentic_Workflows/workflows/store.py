"""Safe JSON persistence for workflow definitions and execution snapshots."""

from __future__ import annotations

import json
import os
import re
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .definition import WorkflowDefinition, WorkflowValidationError

_SAFE_ID = re.compile(r"^[a-z][a-z0-9_-]{0,63}$")


class WorkflowStore:
    def __init__(self, root: str | Path) -> None:
        self.root = Path(root).resolve()
        self.definitions_dir = self.root / "workflows"
        self.runs_dir = self.root / "runs"
        self.definitions_dir.mkdir(parents=True, exist_ok=True)
        self.runs_dir.mkdir(parents=True, exist_ok=True)

    @staticmethod
    def _validate_id(identifier: Any, *, field: str = "workflow_id") -> str:
        value = identifier.strip() if isinstance(identifier, str) else identifier
        if not isinstance(value, str) or not _SAFE_ID.fullmatch(value):
            raise WorkflowValidationError(
                f"field '{field}' has value {identifier!r}; expected a "
                "1-64 character lowercase identifier matching "
                "'^[a-z][a-z0-9_-]{0,63}$'."
            )
        return value

    def save_definition(self, definition: WorkflowDefinition) -> Path:
        definition.validate()
        target = self.definitions_dir / f"{self._validate_id(definition.id)}.json"
        try:
            with target.open("x", encoding="utf-8") as handle:
                json.dump(definition.to_dict(), handle, indent=2)
                handle.write("\n")
        except FileExistsError as exc:
            raise WorkflowValidationError(
                f"Workflow already exists: {definition.id}"
            ) from exc
        return target

    def get_definition(self, workflow_id: str) -> WorkflowDefinition:
        path = self.definitions_dir / f"{self._validate_id(workflow_id)}.json"
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError as exc:
            raise WorkflowValidationError(
                f"workflow_id {workflow_id!r} is valid but no saved workflow exists; "
                "create it first with operation='create'."
            ) from exc
        except (OSError, json.JSONDecodeError) as exc:
            raise WorkflowValidationError(
                f"Could not read workflow {workflow_id}: {exc}"
            ) from exc
        return WorkflowDefinition.from_dict(payload)

    def list_definitions(self) -> list[dict[str, str]]:
        items = []
        for path in sorted(self.definitions_dir.glob("*.json")):
            try:
                definition = WorkflowDefinition.from_dict(
                    json.loads(path.read_text(encoding="utf-8"))
                )
            except (OSError, json.JSONDecodeError, WorkflowValidationError) as exc:
                raise WorkflowValidationError(
                    f"Could not list workflow definition {path.name}: {exc}"
                ) from exc
            items.append(
                {
                    "workflow_id": definition.id,
                    "name": definition.name,
                    "description": definition.description,
                }
            )
        return items

    def save_run(self, record: dict[str, Any]) -> None:
        run_id = self._validate_id(record.get("run_id"), field="run_id")
        target = self.runs_dir / f"{run_id}.json"
        payload = json.dumps(record, indent=2, ensure_ascii=True)
        descriptor, temporary_name = tempfile.mkstemp(
            prefix=f".{run_id}-",
            suffix=".tmp",
            dir=self.runs_dir,
            text=True,
        )
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
                handle.write(payload)
                handle.write("\n")
            os.replace(temporary_name, target)
        finally:
            if os.path.exists(temporary_name):
                os.unlink(temporary_name)

    def get_run(self, run_id: str) -> dict[str, Any]:
        path = self.runs_dir / f"{self._validate_id(run_id, field='run_id')}.json"
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError as exc:
            raise WorkflowValidationError(
                f"run_id {run_id!r} does not exist in persisted runs; use a run_id "
                "returned by operation='run'."
            ) from exc
        except (OSError, json.JSONDecodeError) as exc:
            raise WorkflowValidationError(f"Could not read run {run_id}: {exc}") from exc

    def list_runs(self, limit: int = 50) -> list[dict[str, Any]]:
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 100:
            raise WorkflowValidationError("Run list limit must be from 1 to 100.")
        paths = sorted(
            self.runs_dir.glob("*.json"),
            key=lambda path: path.stat().st_mtime,
            reverse=True,
        )
        records = []
        for path in paths[:limit]:
            try:
                records.append(json.loads(path.read_text(encoding="utf-8")))
            except (OSError, json.JSONDecodeError) as exc:
                raise WorkflowValidationError(
                    f"Could not list workflow run {path.name}: {exc}"
                ) from exc
        return records


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()

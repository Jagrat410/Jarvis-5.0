"""Public facade for multi-step repository orchestration."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from repo_commander.agent_loop import execute_repo_task
from repo_commander.context_store import (
    check_prerequisites,
    load_context,
    update_context,
)
from repo_commander.sandbox import sandbox_for


class RepoCommander:
    """Bind the repository orchestrator to one JARVIS project root."""

    def __init__(self, project_root: str | os.PathLike[str]):
        self.project_root = Path(project_root).resolve()

    def execute(
        self,
        repo_name: str,
        goal: str,
        *,
        max_steps: int = 8,
        steps: list[dict[str, Any]] | None = None,
        confirmed: bool = False,
        timeout: int = 60,
    ) -> dict[str, Any]:
        return execute_repo_task(
            repo_name,
            goal,
            max_steps,
            project_root=self.project_root,
            steps=steps,
            confirmed=confirmed,
            timeout=timeout,
        )

    def prerequisites(self, repo_name: str) -> dict[str, Any]:
        sandbox = sandbox_for(self.project_root, repo_name)
        sandbox.ensure_layout()
        return check_prerequisites(sandbox)

    def context(self, repo_name: str, *, refresh: bool = False) -> str:
        sandbox = sandbox_for(self.project_root, repo_name)
        sandbox.ensure_layout()
        if refresh:
            update_context(sandbox)
        return load_context(sandbox)


def execute(
    repo_name: str,
    goal: str,
    *,
    project_root: str | os.PathLike[str],
    max_steps: int = 8,
    steps: list[dict[str, Any]] | None = None,
    confirmed: bool = False,
    timeout: int = 60,
) -> dict[str, Any]:
    """Functional entrypoint mirroring :meth:`RepoCommander.execute`."""
    return execute_repo_task(
        repo_name,
        goal,
        max_steps,
        project_root=project_root,
        steps=steps,
        confirmed=confirmed,
        timeout=timeout,
    )

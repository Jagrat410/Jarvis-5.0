"""Scaffold, install, and preview an application from a bounded stack template."""

from __future__ import annotations

from pathlib import Path

from core import outcome
from core.output_paths import EXTERNAL_WORKSPACE_ROOT
from core.stack_architect import build_project_manifest, supported_stacks
from core.terminal_executor import (
    TerminalExecutionError,
    install_dependencies,
    start_preview,
)
from core.workspace_manager import WorkspaceManager


_PROJECT_ROOT = EXTERNAL_WORKSPACE_ROOT / "generated_projects"


def build_fullstack_app(parameters: dict, **_context) -> str:
    if not isinstance(parameters, dict):
        return outcome.failed("build_fullstack_app", "application specifications are missing")
    description = parameters.get("app_description")
    if not isinstance(description, str) or not description.strip():
        return outcome.failed("build_fullstack_app", "app_description is required")
    project_name = parameters.get("project_name")
    preferred_stack = parameters.get("preferred_stack")
    project_dir = None
    try:
        manifest = build_project_manifest(
            description,
            project_name=project_name,
            preferred_stack=preferred_stack,
        )
        project_dir = WorkspaceManager(_PROJECT_ROOT).scaffold(manifest)
        installed = install_dependencies(project_dir)
        preview = start_preview(project_dir)
    except (ValueError, FileExistsError, TerminalExecutionError, OSError) as exc:
        return outcome.failed(
            "build_fullstack_app",
            str(exc),
            project=(
                project_name.strip()
                if isinstance(project_name, str) and project_name.strip()
                else None
            ),
            path=str(project_dir) if project_dir else None,
        )
    except Exception as exc:
        return outcome.failed(
            "build_fullstack_app",
            f"project build failed ({type(exc).__name__})",
            project=manifest.get("project_name") if "manifest" in locals() else None,
            path=str(project_dir) if project_dir else None,
        )

    ports = ",".join(str(server["port"]) for server in preview["servers"])
    return outcome.done(
        "build_fullstack_app",
        project=manifest["project_name"],
        stack=manifest["stack_type"],
        path=str(project_dir),
        preview_url=preview["preview_url"],
        ports=ports,
        dependencies=",".join(f"{key}:{value}" for key, value in installed.items())
        or "none",
    )


TOOL = {
    "name": "build_fullstack_app",
    "description": (
        "Architect, scaffold, install and launch a local application starter "
        "from the user's description. Choose an appropriate supported stack "
        "unless they name one: FastAPI with React/Vite, FastAPI with a simple "
        "frontend, Flask with SQLite, or Node/Express with a vanilla frontend. "
        "Creates a new directory under the external workspace's "
        "generated_projects folder (outside the JARVIS source tree), installs only the "
        "template's fixed dependencies, launches loopback-only preview "
        "server(s), and opens the preview. Do not separately call open_app, "
        "browser_control, or run shell commands. Existing project folders are "
        "never overwritten."
    ),
    "parameters": {
        "type": "OBJECT",
        "properties": {
            "app_description": {
                "type": "STRING",
                "description": "Natural-language description of the application, audience, and desired behavior.",
            },
            "project_name": {
                "type": "STRING",
                "description": "Optional short project name; otherwise derived from the description.",
            },
            "preferred_stack": {
                "type": "STRING",
                "enum": list(supported_stacks()),
                "description": "Optional supported stack preference explicitly requested by the user.",
            },
        },
        "required": ["app_description"],
    },
    "handler": build_fullstack_app,
}

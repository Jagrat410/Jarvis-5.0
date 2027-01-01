"""Deterministic stack selection and manifests for supported JARVIS templates."""

from __future__ import annotations

import re
import unicodedata
from typing import Any

from core.page_design import resolve_page_type, resolve_theme


_STACK_FILES: dict[str, list[str]] = {
    "fastapi_react": [
        ".jarvis-project.json",
        ".gitignore",
        "backend/__init__.py",
        "backend/main.py",
        "frontend/index.html",
        "frontend/package.json",
        "frontend/vite.config.js",
        "frontend/src/App.jsx",
        "frontend/src/main.jsx",
        "requirements.txt",
        "README.md",
    ],
    "fastapi_vanilla": [
        ".jarvis-project.json",
        ".gitignore",
        "backend/__init__.py",
        "backend/main.py",
        "frontend/index.html",
        "requirements.txt",
        "README.md",
    ],
    "flask_sqlite": [
        ".jarvis-project.json",
        ".gitignore",
        "backend/__init__.py",
        "backend/main.py",
        "backend/templates/index.html",
        "requirements.txt",
        "README.md",
    ],
    "node_express_vanilla": [
        ".jarvis-project.json",
        ".gitignore",
        "server.js",
        "package.json",
        "public/index.html",
        "README.md",
    ],
}

_PIP_DEPENDENCIES = {
    "fastapi_react": ["fastapi>=0.115,<1", "uvicorn[standard]>=0.30,<1"],
    "fastapi_vanilla": ["fastapi>=0.115,<1", "uvicorn[standard]>=0.30,<1"],
    "flask_sqlite": ["Flask>=3.0,<4"],
    "node_express_vanilla": [],
}
_NPM_DEPENDENCIES = {
    "fastapi_react": {
        "dependencies": {"react": "^19.0.0", "react-dom": "^19.0.0"},
        "devDependencies": {"@vitejs/plugin-react": "^4.3.4", "vite": "^6.0.0"},
    },
    "fastapi_vanilla": {},
    "flask_sqlite": {},
    "node_express_vanilla": {"dependencies": {"express": "^4.21.2"}},
}


def sanitize_project_name(name: str) -> str:
    if not isinstance(name, str) or not name.strip():
        raise ValueError("project_name must be a non-empty string.")
    normalized = unicodedata.normalize("NFKD", name.strip())
    ascii_name = normalized.encode("ascii", "ignore").decode("ascii").lower()
    slug = re.sub(r"[^a-z0-9]+", "-", ascii_name).strip("-")
    slug = slug[:60].strip("-")
    if not slug:
        raise ValueError("project_name must contain at least one ASCII letter or digit.")
    return slug


def _choose_stack(description: str, preferred_stack: str | None) -> str:
    if preferred_stack is not None and not isinstance(preferred_stack, str):
        raise ValueError("preferred_stack must be a supported stack name.")
    if preferred_stack:
        if preferred_stack not in _STACK_FILES:
            raise ValueError(
                f"Unsupported stack_type {preferred_stack!r}; choose from "
                f"{', '.join(sorted(_STACK_FILES))}."
            )
        return preferred_stack

    text = description.casefold()
    requests_react = any(word in text for word in ("react", "vite", "jsx"))
    requests_node = any(word in text for word in ("node", "express", "javascript backend"))
    requests_database = any(
        word in text for word in ("sqlite", "database", "datastore", "crud", "records")
    )
    requests_python = any(
        word in text for word in ("python", "fastapi", "flask", "api", "backend")
    )

    if requests_node and not requests_react:
        return "node_express_vanilla"
    if requests_react:
        return "fastapi_react"
    if requests_database and not requests_python:
        return "flask_sqlite"
    if "flask" in text:
        return "flask_sqlite"
    return "fastapi_vanilla"


def build_project_manifest(
    app_description: str,
    project_name: str | None = None,
    preferred_stack: str | None = None,
) -> dict[str, Any]:
    """Return a JSON-compatible manifest for one supported application stack."""
    if not isinstance(app_description, str) or not app_description.strip():
        raise ValueError("app_description must be a non-empty string.")
    description = app_description.strip()
    if len(description) > 4000:
        raise ValueError("app_description exceeds the 4000-character limit.")
    display_name = project_name.strip() if isinstance(project_name, str) else ""
    if not display_name:
        display_name = " ".join(description.split()[:5]).strip(" ,.!?:;")
    slug = sanitize_project_name(display_name)
    stack_type = _choose_stack(description, preferred_stack)
    page_type = resolve_page_type(context=description)
    theme, _ = resolve_theme(context=description)
    npm = _NPM_DEPENDENCIES[stack_type]
    return {
        "project_name": slug,
        "display_name": display_name[:100],
        "description": description,
        "stack_type": stack_type,
        "page_type": page_type,
        "style": theme,
        "directory_structure": list(_STACK_FILES[stack_type]),
        "dependencies": {
            "pip": list(_PIP_DEPENDENCIES[stack_type]),
            "npm": {
                "dependencies": dict(npm.get("dependencies", {})),
                "devDependencies": dict(npm.get("devDependencies", {})),
            },
        },
        "version": 1,
    }


def supported_stacks() -> tuple[str, ...]:
    return tuple(sorted(_STACK_FILES))

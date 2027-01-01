"""Create validated Word documents and PDFs in the external workspace."""

from __future__ import annotations

import re
from pathlib import Path

from core import outcome
from core.document_writer import DocumentGenerationError, generate_document
from core.output_paths import EXTERNAL_WORKSPACE_ROOT, resolve_safe_output_path


def _default_path(title: str, output_format: str) -> Path:
    name = re.sub(r"[^\w .-]+", "", title, flags=re.UNICODE)
    name = re.sub(r"[\s.]+", "_", name.strip()).strip("_") or "document"
    return EXTERNAL_WORKSPACE_ROOT / "generated_documents" / f"{name}.{output_format}"


def create_document(parameters: dict, **_context) -> str:
    if not isinstance(parameters, dict):
        return outcome.failed("create_document", "document parameters are missing")
    unsupported = set(parameters) - {
        "title", "subtitle", "format", "output_path", "sections",
    }
    if unsupported:
        return outcome.failed(
            "create_document",
            "unsupported document parameters: " + ", ".join(sorted(unsupported)),
        )
    title = parameters.get("title")
    output_format = parameters.get("format", "docx")
    specification = {
        key: parameters[key]
        for key in ("title", "subtitle", "sections")
        if key in parameters
    }
    if not isinstance(title, str) or not title.strip():
        return outcome.failed("create_document", "title is required")
    if not isinstance(output_format, str) or output_format.casefold() not in {"docx", "pdf"}:
        return outcome.failed("create_document", "format must be DOCX or PDF")
    try:
        output_path = parameters.get("output_path")
        if output_path is not None and (
            not isinstance(output_path, str) or not output_path.strip()
        ):
            raise DocumentGenerationError("output_path must be a non-empty path string.")
        target = (
            resolve_safe_output_path(output_path)
            if output_path is not None
            else resolve_safe_output_path(_default_path(title, output_format.casefold()))
        )
        path = generate_document(target, output_format, specification)
    except (DocumentGenerationError, ValueError, OSError) as exc:
        return outcome.failed(
            "create_document",
            f"document was not created: {type(exc).__name__}: {exc}",
            title=title,
        )
    return outcome.done(
        "create_document",
        title=title,
        format=output_format.casefold(),
        path=str(path),
    )


TOOL = {
    "name": "create_document",
    "description": (
        "Create a valid Word DOCX or PDF document from a title, optional subtitle, "
    "and supported sections containing a heading, one paragraph or a paragraphs "
    "list, and optional bullet strings. "
        "Unsupported custom structures are rejected clearly instead of being saved "
        "as malformed files. Output defaults to the external workspace's "
        "generated_documents folder."
    ),
    "tier": "core",
    "parameters": {
        "type": "OBJECT",
        "properties": {
            "title": {
                "type": "STRING",
                "description": "Document title.",
            },
            "subtitle": {
                "type": "STRING",
                "description": "Optional subtitle, such as a course or assignment name.",
            },
            "format": {
                "type": "STRING",
                "enum": ["docx", "pdf"],
                "description": "Output document format.",
            },
            "output_path": {
                "type": "STRING",
                "description": (
                    "Optional output path inside the external workspace; relative paths "
                    "are anchored there regardless of the app's working directory."
                ),
            },
            "sections": {
                "type": "ARRAY",
                "description": "Supported sections with optional heading, paragraphs, and bullets.",
                "items": {
                    "type": "OBJECT",
                    "properties": {
                        "heading": {"type": "STRING"},
                        "paragraph": {
                            "type": "STRING",
                            "description": "Optional section paragraph.",
                        },
                        "paragraphs": {
                            "type": "ARRAY",
                            "items": {"type": "STRING"},
                        },
                        "bullets": {
                            "type": "ARRAY",
                            "items": {"type": "STRING"},
                        },
                    },
                },
            },
        },
        "required": ["title"],
    },
    "handler": create_document,
}

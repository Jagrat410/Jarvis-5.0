"""Fast single-file website generation and local browser preview."""

from __future__ import annotations

import re
import unicodedata
import webbrowser
from pathlib import Path

from core.output_paths import EXTERNAL_WORKSPACE_ROOT, resolve_safe_output_path


_FILENAME_RE = re.compile(r"[^A-Za-z0-9_-]+")


def _safe_project_filename(project_name: str) -> str:
    if not isinstance(project_name, str) or not project_name.strip():
        raise ValueError("project_name must be a non-empty string.")
    normalized = unicodedata.normalize("NFKD", project_name.strip())
    ascii_name = normalized.encode("ascii", "ignore").decode("ascii")
    filename = _FILENAME_RE.sub("-", ascii_name).strip("-_")
    filename = re.sub(r"-{2,}", "-", filename)[:80].strip("-_")
    return filename or "website"


def generate_and_preview_website(
    project_name: str,
    html_content: str,
    output_dir: str | Path | None = None,
) -> str:
    """Write one UTF-8 HTML file and open its local file URL in the browser."""
    if not isinstance(html_content, str) or not html_content.strip():
        raise ValueError("html_content must be a non-empty string.")
    directory = resolve_safe_output_path(
        output_dir if output_dir is not None
        else EXTERNAL_WORKSPACE_ROOT / "generated_sites"
    )
    directory.mkdir(parents=True, exist_ok=True)
    output_path = resolve_safe_output_path(
        directory / f"{_safe_project_filename(project_name)}.html"
    )
    output_path.write_text(html_content, encoding="utf-8")
    file_url = output_path.as_uri()
    if not webbrowser.open(file_url):
        raise RuntimeError(
            f"Website was saved to {output_path}, but the default browser "
            "did not open the preview."
        )
    return str(output_path)

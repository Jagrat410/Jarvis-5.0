"""Offline teardown-report and original scaffold build pipeline."""

from __future__ import annotations

import os
import re
import runpy
from pathlib import Path
from typing import Any

from core.security_guard import validate_parameter_paths
from repo_commander.context_store import update_context
from repo_commander.sandbox import sandbox_for

_SLUG_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,78}[a-z0-9])?$")
_MAX_REPORT_CHARS = 32_000


def _validate_slug(target_slug: str) -> str:
    if not isinstance(target_slug, str) or not _SLUG_RE.fullmatch(target_slug.casefold()):
        raise ValueError("target_slug must contain only lowercase letters, digits, and hyphens.")
    return target_slug.casefold()


def _report_sections(inspection: str | dict[str, Any]) -> dict[str, str]:
    if isinstance(inspection, str):
        source = {"Evidence": inspection}
    elif isinstance(inspection, dict):
        source = inspection
    else:
        raise TypeError("inspection must be report text or a mapping of report sections.")
    normalized = {}
    for section in ("Architecture", "Stack", "Evidence", "Rebuild Blueprint"):
        value = source.get(section, source.get(section.casefold().replace(" ", "_"), ""))
        if isinstance(value, (list, tuple)):
            value = "\n".join(f"- {item}" for item in value)
        if not isinstance(value, str):
            value = str(value)
        normalized[section] = value.strip()[:8000]
    return normalized


def create_teardown_report(
    repo_name: str,
    target_slug: str,
    inspection: str | dict[str, Any] | None = None,
    *,
    project_root: str | os.PathLike[str],
    inspector: dict[str, Any] | None = None,
    confirmed: bool = False,
    working_memory: Any | None = None,
) -> dict[str, Any]:
    """Write a structured teardown report under work_output/teardowns."""
    slug = _validate_slug(target_slug)
    validate_parameter_paths(inspection)
    if inspector is not None:
        validate_parameter_paths(inspector)
    sandbox = sandbox_for(project_root, repo_name)
    sandbox.ensure_layout()
    report_path = sandbox.resolve_output_path(Path("teardowns") / f"{slug}.md")
    if report_path.exists() and not confirmed:
        return {
            "status": "awaiting_confirmation",
            "confirmation_required": True,
            "report_path": str(report_path),
            "message": "Replacing an existing teardown report requires confirmed=True.",
        }
    if inspector is not None:
        if not isinstance(inspector, dict):
            raise TypeError("inspector must be an indexed CLI task description.")
        inspector_repo = inspector.get("repo_name", repo_name)
        kind = inspector.get("kind")
        entrypoint = inspector.get("entrypoint")
        args = inspector.get("args", [])
        if (
            not isinstance(inspector_repo, str)
            or not isinstance(kind, str)
            or not isinstance(entrypoint, str)
            or not isinstance(args, list)
            or not all(isinstance(item, str) for item in args)
        ):
            raise ValueError("inspector requires repo_name, kind, entrypoint, and string-list args.")
        if not confirmed:
            return {
                "status": "awaiting_confirmation",
                "confirmation_required": True,
                "report_path": str(report_path),
                "message": (
                    "Running the indexed teardown inspection entrypoint requires "
                    "confirm_execution=true."
                ),
                "inspector": {
                    "repo_name": inspector_repo,
                    "kind": kind,
                    "entrypoint": entrypoint,
                    "args": args,
                },
            }
        from repo_commander.runner import run_task

        inspection_result = run_task(
            inspector_repo,
            project_root=project_root,
            kind=kind,
            entrypoint=entrypoint,
            args=args,
            confirmed=True,
            timeout=inspector.get("timeout", 300),
            use_cdp=inspector.get("use_cdp") is True,
        )
        if inspection_result.get("status") != "completed":
            return {
                "status": inspection_result.get("status", "failed"),
                "phase": "teardown",
                "report_path": str(report_path),
                "inspection_result": inspection_result,
            }
        sections = _report_sections(inspection or {})
        evidence = sections["Evidence"]
        captured = str(inspection_result.get("stdout", "")).strip()
        if captured:
            evidence = "\n\n".join(value for value in (evidence, captured) if value)
        artifact_paths = inspection_result.get("artifact_paths", [])
        if artifact_paths:
            evidence = "\n\n".join([
                value for value in (
                    evidence,
                    "Inspection artifacts:\n" + "\n".join(f"- {path}" for path in artifact_paths),
                ) if value
            ])
        sections["Evidence"] = evidence[:8000]
    else:
        if inspection is None:
            raise ValueError("Provide structured inspection evidence or an indexed inspector.")
        validate_parameter_paths(inspection)
        sections = _report_sections(inspection)
    lines = [f"# Teardown Report: {slug}", ""]
    for heading, content in sections.items():
        lines.extend([f"## {heading}", "", content or "Not established from available evidence.", ""])
    report = "\n".join(lines).strip() + "\n"
    if len(report.encode("utf-8")) > _MAX_REPORT_CHARS:
        raise ValueError("Teardown report exceeds the 32 KB limit.")
    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text(report, encoding="utf-8", newline="\n")
    context_path = update_context(sandbox, teardown_report=report_path)
    if working_memory is not None:
        working_memory.record_resolved_path(report_path, "file", f"{slug} teardown report")
        working_memory.record_action("repo_commander.teardown", str(report_path))
    return {
        "status": "completed",
        "phase": "teardown",
        "target_slug": slug,
        "report_path": str(report_path),
        "context_path": str(context_path),
        "artifact_paths": [str(report_path), str(context_path)],
    }


def build_from_teardown(
    repo_name: str,
    target_slug: str,
    *,
    project_root: str | os.PathLike[str],
    confirmed: bool = False,
    working_memory: Any | None = None,
) -> dict[str, Any]:
    """Scaffold and smoke-verify an original implementation from a saved report."""
    slug = _validate_slug(target_slug)
    sandbox = sandbox_for(project_root, repo_name)
    sandbox.ensure_layout()
    report_path = sandbox.resolve_output_path(Path("teardowns") / f"{slug}.md")
    if not report_path.is_file():
        raise FileNotFoundError(f"Teardown report must exist before build phase: {report_path}")
    build_path = sandbox.resolve_output_path(Path("builds") / slug)
    if build_path.exists():
        raise FileExistsError(f"Build output already exists; refusing to overwrite: {build_path}")
    if not confirmed:
        return {
            "status": "awaiting_confirmation",
            "confirmation_required": True,
            "report_path": str(report_path),
            "output_path": str(build_path),
            "message": "Creating a build scaffold requires confirmed=True.",
        }
    report = report_path.read_text(encoding="utf-8")
    blueprint = report.partition("## Rebuild Blueprint")[2].strip()[:8000]
    package_name = slug.replace("-", "_")
    build_path.mkdir(parents=True, exist_ok=False)
    source_dir = build_path / "src" / package_name
    test_dir = build_path / "tests"
    source_dir.mkdir(parents=True)
    test_dir.mkdir(parents=True)

    app_source = (
        '"""Original starter module generated from a teardown blueprint."""\n\n'
        f"PROJECT_NAME = {slug!r}\n\n"
        "def describe_build() -> dict[str, str]:\n"
        '    """Return a stable summary for the original scaffold."""\n'
        '    return {"name": PROJECT_NAME, "status": "scaffolded"}\n'
    )
    smoke_test = (
        "from src."
        + package_name
        + ".app import describe_build\n\n"
        "def test_scaffold_smoke():\n"
        f"    assert describe_build() == {{'name': {slug!r}, 'status': 'scaffolded'}}\n"
    )
    readme = (
        f"# Original build scaffold: {slug}\n\n"
        "This is a new, minimal implementation scaffold; it does not copy inspected "
        "source code. Expand it using the saved teardown report as a design reference.\n\n"
        "## Rebuild blueprint\n\n"
        f"{blueprint or 'No detailed rebuild blueprint was supplied.'}\n"
    )
    (source_dir / "__init__.py").write_text("", encoding="utf-8")
    (source_dir / "app.py").write_text(app_source, encoding="utf-8", newline="\n")
    (test_dir / "test_smoke.py").write_text(smoke_test, encoding="utf-8", newline="\n")
    (build_path / "README.md").write_text(readme, encoding="utf-8", newline="\n")

    checks = []
    for path in (source_dir / "app.py", test_dir / "test_smoke.py"):
        compile(path.read_text(encoding="utf-8"), str(path), "exec")
    checks.append({"name": "syntax", "status": "passed"})
    namespace = runpy.run_path(str(source_dir / "app.py"))
    expected = {"name": slug, "status": "scaffolded"}
    if namespace["describe_build"]() != expected:
        raise RuntimeError("Generated scaffold smoke check did not match its expected result.")
    checks.append({"name": "smoke", "status": "passed"})

    context_path = update_context(sandbox, teardown_report=report_path)
    if working_memory is not None:
        working_memory.record_resolved_path(build_path, "folder", f"{slug} build output")
        working_memory.record_resolved_path(report_path, "file", f"{slug} teardown report")
        working_memory.record_action("repo_commander.build_from_teardown", str(build_path))
    return {
        "status": "completed",
        "phase": "build_and_verify",
        "target_slug": slug,
        "report_path": str(report_path),
        "output_path": str(build_path),
        "context_path": str(context_path),
        "checks": checks,
        "artifact_paths": [
            str(build_path / "README.md"),
            str(source_dir / "app.py"),
            str(test_dir / "test_smoke.py"),
        ],
    }

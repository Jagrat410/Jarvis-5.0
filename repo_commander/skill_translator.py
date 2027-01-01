"""Progressive disclosure for SKILL.md, CLAUDE.md and agent-pack instructions."""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any

_EXCLUDED = {".git", ".venv", "venv", "node_modules", "__pycache__", "work_output"}
_PACK_NAMES = {"skill.md", "claude.md", "agents.md"}
_MAX_SKILL_BYTES = 1_000_000
_MAX_RECORDS = 10_000
_WORD_RE = re.compile(r"[a-z0-9][a-z0-9_+-]{1,}", re.IGNORECASE)


def _frontmatter(markdown: str) -> tuple[dict[str, Any], str]:
    if not markdown.startswith("---"):
        return {}, markdown
    parts = markdown.splitlines()
    if len(parts) < 3:
        return {}, markdown
    try:
        end = next(index for index in range(1, len(parts)) if parts[index].strip() == "---")
    except StopIteration:
        return {}, markdown
    raw = "\n".join(parts[1:end])
    try:
        import yaml
    except ImportError:
        metadata = {}
        for line in raw.splitlines():
            key, separator, value = line.partition(":")
            if separator and key.strip() in {"name", "description", "compatibility", "allowed-tools"}:
                metadata[key.strip()] = value.strip().strip("\"'")
    else:
        try:
            parsed = yaml.safe_load(raw)
            metadata = parsed if isinstance(parsed, dict) else {}
        except yaml.YAMLError:
            metadata = {}
    return metadata, "\n".join(parts[end + 1 :])


def _sections(body: str) -> list[str]:
    return [
        match.group(1).strip()
        for match in re.finditer(r"(?m)^#{1,4}\s+(.+?)\s*$", body)
    ][:80]


def _scan_paths(root: Path):
    seen = 0
    for current, dirs, filenames in os.walk(root, followlinks=False):
        current_path = Path(current)
        dirs[:] = [
            name for name in dirs
            if name.casefold() not in _EXCLUDED
            and not (current_path / name).is_symlink()
            and not bool(getattr(current_path / name, "is_junction", lambda: False)())
            and name.casefold() not in {".env", "credentials", "secrets"}
        ]
        for filename in sorted(filenames):
            path = current_path / filename
            relative = path.relative_to(root)
            if (
                path.suffix.casefold() != ".md"
                or path.is_symlink()
                or bool(getattr(path, "is_junction", lambda: False)())
                or any(part.casefold() == ".env" or part.casefold().startswith(".env.") for part in relative.parts)
                or any(
                    marker in path.name.casefold()
                    for marker in ("api_key", "credential", "secret", "private_key", "token")
                )
            ):
                continue
            name = path.name.casefold()
            if name in _PACK_NAMES or relative.parts[0].casefold() in {"agents", "skills"}:
                yield path
                seen += 1
                if seen >= _MAX_RECORDS:
                    return


def scan_specialists(root: str | Path) -> list[dict[str, Any]]:
    base = Path(root).resolve()
    records = []
    for path in _scan_paths(base):
        try:
            if base not in path.resolve().parents:
                continue
            if path.stat().st_size > _MAX_SKILL_BYTES:
                continue
            markdown = path.read_text(encoding="utf-8")
        except (OSError, UnicodeError):
            continue
        frontmatter, body = _frontmatter(markdown)
        relative = path.relative_to(base).as_posix()
        default_name = path.parent.name if path.name.casefold() in _PACK_NAMES else path.stem
        metadata = {
            "name": str(frontmatter.get("name") or default_name),
            "description": str(frontmatter.get("description") or _first_paragraph(body)),
            "compatibility": frontmatter.get("compatibility"),
            "allowed_tools": frontmatter.get("allowed-tools", frontmatter.get("allowed_tools")),
            "sections": _sections(body),
            "path": relative,
        }
        records.append({"metadata": metadata, "_body": body})
    return records


def _first_paragraph(body: str) -> str:
    for paragraph in re.split(r"\n\s*\n", body.strip()):
        clean = paragraph.strip()
        if clean and not clean.startswith("#") and not clean.startswith("```"):
            return clean[:500]
    return ""


def _terms(text: str) -> set[str]:
    return {word.casefold() for word in _WORD_RE.findall(text)}


def select_specialists(
    root: str | Path,
    task: str,
    *,
    top_k: int = 3,
) -> list[dict[str, Any]]:
    if not isinstance(task, str) or not task.strip():
        raise ValueError("A non-empty task is required to select specialists.")
    if not isinstance(top_k, int) or isinstance(top_k, bool) or not 1 <= top_k <= 3:
        raise ValueError("top_k must be an integer from 1 to 3.")
    task_terms = _terms(task)
    ranked = []
    for record in scan_specialists(root):
        metadata = record["metadata"]
        descriptor = " ".join(
            [metadata["name"], metadata["description"], *metadata["sections"], metadata["path"]]
        )
        terms = _terms(descriptor)
        overlap = task_terms & terms
        score = len(overlap) / max(1, len(task_terms))
        if score > 0:
            ranked.append((score, metadata["name"].casefold(), metadata["path"], metadata))
    ranked.sort(key=lambda item: (-item[0], item[1], item[2]))
    return [
        {"score": round(score, 4), "metadata": metadata}
        for score, _, _, metadata in ranked[:top_k]
    ]


def load_specialists(
    root: str | Path,
    task: str,
    *,
    top_k: int = 3,
) -> list[dict[str, Any]]:
    base = Path(root).resolve()
    selected = select_specialists(base, task, top_k=top_k)
    loaded = []
    for item in selected:
        metadata = item["metadata"]
        path = (base / metadata["path"]).resolve()
        if base not in path.parents:
            raise PermissionError("Selected specialist path escaped repository root.")
        markdown = path.read_text(encoding="utf-8")
        ancillary = []
        parent = path.parent
        for directory in ("scripts", "references"):
            candidate = parent / directory
            if (
                candidate.is_dir()
                and not candidate.is_symlink()
                and not bool(getattr(candidate, "is_junction", lambda: False)())
                and base in candidate.resolve().parents
            ):
                ancillary.extend(
                    child.relative_to(base).as_posix()
                    for child in candidate.rglob("*")
                    if child.is_file()
                    and not child.is_symlink()
                    and not bool(getattr(child, "is_junction", lambda: False)())
                    and base in child.resolve().parents
                    and not any(part.casefold() in _EXCLUDED for part in child.relative_to(base).parts)
                    and not any(
                        part.casefold() == ".env" or part.casefold().startswith(".env.")
                        for part in child.relative_to(base).parts
                    )
                )
        loaded.append({
            "score": item["score"],
            "metadata": metadata,
            "instructions": markdown,
            "scripts_and_references": sorted(ancillary)[:200],
        })
    return loaded

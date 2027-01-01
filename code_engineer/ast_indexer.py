"""Bounded AST indexing for Python definitions and cross-file references."""

from __future__ import annotations

import ast
import os
from pathlib import Path
from typing import Any

from core.security_guard import validate_not_private, validate_parameter_paths

_EXCLUDED_DIRS = {
    ".git",
    ".pytest_cache",
    ".ruff_cache",
    ".snapshots",
    ".staged",
    ".venv",
    "__pycache__",
    "node_modules",
    "venv",
}
_SENSITIVE_PARTS = {"credentials", "secrets", ".ssh"}
_SENSITIVE_SUFFIXES = {".der", ".key", ".pem", ".p12", ".pfx"}
_SENSITIVE_NAMES = {"api_keys.json", "long_term.json"}
_MAX_FILE_BYTES = 1_000_000
_MAX_FILES = 2_000


def _is_sensitive(path: Path) -> bool:
    parts = {part.casefold() for part in path.parts}
    name = path.name.casefold()
    return (
        bool(parts & _SENSITIVE_PARTS)
        or name in _SENSITIVE_NAMES
        or name == ".env"
        or name.startswith(".env.")
        or path.suffix.casefold() in _SENSITIVE_SUFFIXES
        or any(
            marker in name
            for marker in (
                "api_key",
                "api-key",
                "apikey",
                "credential",
                "private_key",
                "secret",
                "access_token",
                "refresh_token",
            )
        )
    )


def _within(path: Path, root: Path) -> bool:
    try:
        return os.path.commonpath((str(path), str(root))) == str(root)
    except ValueError:
        return False


def _safe_source(path: Path, root: Path) -> Path:
    candidate = validate_not_private(path)
    root = validate_not_private(root)
    validate_parameter_paths({"file_path": str(candidate)})
    if not _within(candidate, root):
        raise ValueError(f"Python source path escapes project root: {path}")
    relative = candidate.relative_to(root)
    if any(part.casefold() in _EXCLUDED_DIRS for part in relative.parts):
        raise ValueError(f"Python source is under an excluded directory: {relative}")
    if _is_sensitive(relative):
        raise ValueError("Python source path is sensitive and cannot be indexed.")
    if candidate.suffix.casefold() != ".py":
        raise ValueError(f"AST indexing supports Python files only: {relative}")
    if candidate.stat().st_size > _MAX_FILE_BYTES:
        raise ValueError(f"Python file exceeds the {_MAX_FILE_BYTES}-byte index limit: {relative}")
    return candidate


def _signature(node: ast.FunctionDef | ast.AsyncFunctionDef) -> str:
    arguments = ast.unparse(node.args)
    suffix = f" -> {ast.unparse(node.returns)}" if node.returns else ""
    return f"{node.name}({arguments}){suffix}"


def _collect_symbols(tree: ast.Module, relative: str) -> list[dict[str, Any]]:
    symbols: list[dict[str, Any]] = []

    def visit(node: ast.AST, scope: tuple[str, ...] = ()) -> None:
        if isinstance(node, ast.ClassDef):
            qualified = ".".join((*scope, node.name))
            symbols.append({
                "kind": "class",
                "name": node.name,
                "qualified_name": qualified,
                "signature": f"class {node.name}",
                "path": relative,
                "line": node.lineno,
                "end_line": getattr(node, "end_lineno", node.lineno),
                "references": [],
            })
            for child in node.body:
                visit(child, (*scope, node.name))
            return
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            qualified = ".".join((*scope, node.name))
            kind = "method" if scope and any(
                item["kind"] == "class"
                and item["qualified_name"] == ".".join(scope)
                for item in symbols
            ) else "function"
            symbols.append({
                "kind": kind,
                "name": node.name,
                "qualified_name": qualified,
                "signature": _signature(node),
                "path": relative,
                "line": node.lineno,
                "end_line": getattr(node, "end_lineno", node.lineno),
                "references": [],
            })
            for child in node.body:
                visit(child, (*scope, node.name))
            return
        for child in ast.iter_child_nodes(node):
            visit(child, scope)

    visit(tree)
    return symbols


def _reference_hits(
    tree: ast.Module,
    relative: str,
    symbols_by_name: dict[str, list[dict]],
) -> None:
    seen: set[tuple[str, str, int]] = set()
    for node in ast.walk(tree):
        names: list[str] = []
        if isinstance(node, ast.Name):
            names.append(node.id)
        elif isinstance(node, ast.Attribute):
            names.append(node.attr)
        elif isinstance(node, ast.alias):
            names.append(node.asname or node.name.rsplit(".", 1)[-1])
        for name in names:
            for symbol in symbols_by_name.get(name, []):
                hit = (symbol["qualified_name"], symbol["path"], getattr(node, "lineno", 0))
                if hit in seen or (
                    symbol["path"] == relative
                    and symbol["line"] == getattr(node, "lineno", -1)
                ):
                    continue
                seen.add(hit)
                symbol["references"].append({
                    "path": relative,
                    "line": getattr(node, "lineno", 0),
                })


def index_symbols(
    project_root: str | Path,
    path: str | Path = ".",
    query: str = "",
    *,
    max_files: int = _MAX_FILES,
    max_symbols: int = 500,
) -> dict[str, Any]:
    """Index Python definitions in a project and attach cross-file name usages."""
    root = validate_not_private(Path(project_root).resolve())
    target = Path(path)
    if not target.is_absolute():
        target = root / target
    target = validate_not_private(target)
    validate_parameter_paths({"path": str(target)})
    if not _within(target, root):
        raise ValueError("AST index path must resolve inside the project root.")

    if not isinstance(max_files, int) or max_files < 1:
        raise ValueError("max_files must be an integer >= 1.")
    if not isinstance(max_symbols, int) or max_symbols < 1:
        raise ValueError("max_symbols must be an integer >= 1.")
    if target.is_file():
        selected_path = target.relative_to(root).as_posix()
        scan_root = root
    elif target.is_dir():
        selected_path = None
        scan_root = target
    else:
        raise FileNotFoundError(f"AST index path does not exist: {target}")
    candidates = []
    for current, dirs, filenames in os.walk(scan_root):
        current_path = Path(current)
        dirs[:] = sorted(
            name for name in dirs
            if name.casefold() not in _EXCLUDED_DIRS
            and not _is_sensitive(Path(name))
            and not (current_path / name).is_symlink()
        )
        for filename in sorted(filenames):
            candidate = current_path / filename
            if candidate.suffix.casefold() == ".py" and not candidate.is_symlink():
                candidates.append(candidate)
                if len(candidates) >= max_files:
                    break
        if len(candidates) >= max_files:
            break

    parsed: list[tuple[Path, str, ast.Module]] = []
    skipped: list[dict[str, str]] = []
    for candidate in candidates:
        try:
            safe = _safe_source(candidate, root)
            source = safe.read_text(encoding="utf-8")
            tree = ast.parse(source, filename=str(safe))
            parsed.append((safe, safe.relative_to(root).as_posix(), tree))
        except (OSError, UnicodeError, SyntaxError, ValueError, PermissionError) as exc:
            skipped.append({
                "path": candidate.relative_to(root).as_posix(),
                "error": f"{type(exc).__name__}: {exc}",
            })

    symbols: list[dict[str, Any]] = []
    for _, relative, tree in parsed:
        symbols.extend(_collect_symbols(tree, relative))

    symbols_by_name: dict[str, list[dict]] = {}
    for symbol in symbols:
        symbols_by_name.setdefault(symbol["name"], []).append(symbol)
    for _, relative, tree in parsed:
        _reference_hits(tree, relative, symbols_by_name)

    if selected_path is not None:
        symbols = [symbol for symbol in symbols if symbol["path"] == selected_path]
    normalized_query = query.casefold().strip()
    if normalized_query:
        symbols = [
            symbol for symbol in symbols
            if normalized_query in symbol["name"].casefold()
            or normalized_query in symbol["qualified_name"].casefold()
        ]
    truncated_symbols = len(symbols) > max_symbols
    symbols = symbols[:max_symbols]
    return {
        "project_root": str(root),
        "indexed_files": len(parsed),
        "truncated": len(candidates) >= max_files,
        "symbols_truncated": truncated_symbols,
        "symbols": symbols,
        "skipped": skipped,
    }

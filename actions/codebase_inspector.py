"""Strictly read-only, bounded inspection of JARVIS source files."""

from __future__ import annotations

import json
import os
import re
from pathlib import Path, PureWindowsPath

from code_engineer import index_symbols
from core import outcome
from core.runtime_environment import project_root
from core.security_guard import SecurityError, validate_not_private

_PROJECT_ROOT = project_root(Path(__file__).resolve().parents[1] / "main.py")
_EXCLUDED_DIRS = {
    ".git",
    ".jarvis_backups",
    ".pytest_cache",
    ".venv",
    "__pycache__",
    "generated_projects",
    "jarvis-mvp",
    "venv",
}
_TEXT_SUFFIXES = {
    ".bat", ".cfg", ".css", ".csv", ".html", ".ini", ".js", ".json",
    ".md", ".ps1", ".py", ".sh", ".toml", ".ts", ".tsx", ".txt",
    ".xml", ".yaml", ".yml",
}
_MAX_READ_LINES = 200
_MAX_FILE_BYTES = 1_000_000
_MAX_SEARCH_FILES = 2_000
_MAX_RESULTS = 100
_MAX_LIST_ENTRIES = 200

_SECRET_NAME_PARTS = (
    "api_key",
    "api-key",
    "apikey",
    "credential",
    "id_ed25519",
    "id_rsa",
    "private_key",
    "secret",
    "access_token",
    "refresh_token",
)
_SECRET_EXTENSIONS = {".der", ".key", ".pem", ".p12", ".pfx"}
_SECRET_VALUE_PATTERNS = (
    re.compile(
        r"(?i)\b(api[_-]?key|access[_-]?token|refresh[_-]?token|client[_-]?secret|"
        r"password|passwd|secret[_-]?key)\b(\s*[:=]\s*)"
        r"(?:\"[^\"]*\"|'[^']*'|[^\s,;]+)"
    ),
    re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/-]+=*"),
    re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9_]{20,}|sk-[A-Za-z0-9_-]{20,})\b"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
)


def _is_within(path: Path, parent: Path) -> bool:
    try:
        common = os.path.normcase(os.path.commonpath((str(path), str(parent))))
        return common == os.path.normcase(str(parent))
    except ValueError:
        return False


def _is_sensitive(path: Path) -> bool:
    parts = [part.casefold() for part in path.parts]
    name = path.name.casefold()
    if name == "long_term.json" or name == "api_keys.json":
        return True
    if name == ".env" or name.startswith(".env."):
        return True
    if path.suffix.casefold() in _SECRET_EXTENSIONS:
        return True
    if any(part in {"credentials", "secrets", ".ssh"} for part in parts):
        return True
    return any(marker in name for marker in _SECRET_NAME_PARTS)


def _resolve_relative(raw_path: str, *, must_exist: bool = True) -> Path:
    if not isinstance(raw_path, str) or not raw_path.strip():
        raise ValueError("path must be a non-empty project-relative path")
    text = raw_path.strip()
    windows_path = PureWindowsPath(text)
    components = text.replace("\\", "/").split("/")
    if (
        Path(text).is_absolute()
        or windows_path.is_absolute()
        or windows_path.drive
        or any(part == ".." for part in components)
    ):
        raise ValueError("absolute paths and path traversal are not allowed")
    supplied_relative = Path(*[part for part in components if part])
    if any(part.casefold() in _EXCLUDED_DIRS for part in supplied_relative.parts):
        raise ValueError("access to excluded project directories is blocked")
    if _is_sensitive(supplied_relative):
        raise ValueError("access to sensitive local files is blocked")

    candidate = validate_not_private(_PROJECT_ROOT / Path(*[p for p in components if p]))
    root = validate_not_private(_PROJECT_ROOT)
    if not _is_within(candidate, root):
        raise ValueError("path resolves outside the project root")
    relative = candidate.relative_to(root)
    if any(part.casefold() in _EXCLUDED_DIRS for part in relative.parts):
        raise ValueError("access to excluded project directories is blocked")
    if _is_sensitive(relative):
        raise ValueError("access to sensitive local files is blocked")
    if must_exist and not candidate.exists():
        raise FileNotFoundError("the requested project path does not exist")
    return candidate


def _redact(line: str) -> str:
    for pattern in _SECRET_VALUE_PATTERNS:
        if pattern.pattern.startswith("(?i)\\b(api"):
            line = pattern.sub(
                lambda match: match.group(1) + match.group(2) + "[REDACTED]",
                line,
            )
        else:
            line = pattern.sub("[REDACTED]", line)
    return line


def _walk_files(base: Path):
    root = validate_not_private(_PROJECT_ROOT)
    base = Path(base)
    if base.is_file():
        try:
            safe_path = _resolve_relative(base.relative_to(root).as_posix())
        except (ValueError, SecurityError, FileNotFoundError):
            return
        if (
            safe_path.suffix.casefold() in _TEXT_SUFFIXES
            and not _is_sensitive(safe_path.relative_to(root))
        ):
            yield safe_path
        return

    for current, dirs, files in os.walk(base):
        current_path = validate_not_private(current)
        if not _is_within(current_path, root):
            dirs[:] = []
            continue
        dirs[:] = sorted(
            name for name in dirs
            if name.casefold() not in _EXCLUDED_DIRS
            and not _is_sensitive(Path(name))
        )
        for filename in sorted(files):
            file_path = Path(current) / filename
            try:
                safe_path = _resolve_relative(
                    file_path.relative_to(root).as_posix()
                )
            except (ValueError, SecurityError, FileNotFoundError):
                continue
            if safe_path.suffix.casefold() in _TEXT_SUFFIXES:
                yield safe_path


def _read_text(path: Path) -> str:
    if path.stat().st_size > _MAX_FILE_BYTES:
        raise ValueError("file exceeds the 1 MB inspection limit")
    return path.read_text(encoding="utf-8", errors="replace")


def _list_directory(path: Path) -> str:
    if not path.is_dir():
        return outcome.failed("inspect_codebase", "path is not a directory", path=path)
    entries = []
    for child in sorted(path.iterdir(), key=lambda item: item.name.casefold()):
        try:
            safe = _resolve_relative(child.relative_to(_PROJECT_ROOT).as_posix())
        except (ValueError, SecurityError, FileNotFoundError):
            continue
        if safe.is_dir():
            entries.append(f"DIR  {safe.relative_to(_PROJECT_ROOT).as_posix()}/")
        elif safe.is_file():
            entries.append(f"FILE {safe.relative_to(_PROJECT_ROOT).as_posix()}")
        if len(entries) >= _MAX_LIST_ENTRIES:
            entries.append(f"... truncated at {_MAX_LIST_ENTRIES} entries")
            break
    listing = "\n".join(entries) if entries else "(no inspectable entries)"
    return f"status=done action=inspect_codebase operation=list path={path.relative_to(_PROJECT_ROOT)}\n{listing}"


def _read_file(path: Path, start_line: int, max_lines: int) -> str:
    if not path.is_file():
        return outcome.failed("inspect_codebase", "path is not a file", path=path)
    if path.suffix.casefold() not in _TEXT_SUFFIXES:
        return outcome.failed("inspect_codebase", "file type is not an inspectable text file")
    lines = _read_text(path).splitlines()
    start = start_line - 1
    selected = lines[start:start + max_lines]
    output = "\n".join(
        f"{number}: {_redact(line)}"
        for number, line in enumerate(selected, start=start_line)
    )
    return (
        f"status=done action=inspect_codebase operation=read "
        f"path={path.relative_to(_PROJECT_ROOT).as_posix()} "
        f"start_line={start_line} returned_lines={len(selected)}\n{output}"
    )


def _search(base: Path, query: str, case_sensitive: bool) -> str:
    if not isinstance(query, str) or not query.strip():
        return outcome.failed("inspect_codebase", "search query must not be empty")
    if len(query) > 256:
        return outcome.failed("inspect_codebase", "search query exceeds 256 characters")
    needle = query if case_sensitive else query.casefold()
    matches = []
    scanned = 0
    for file_path in _walk_files(base):
        scanned += 1
        if scanned > _MAX_SEARCH_FILES:
            break
        try:
            lines = _read_text(file_path).splitlines()
        except (OSError, UnicodeError, ValueError):
            continue
        for line_number, line in enumerate(lines, start=1):
            haystack = line if case_sensitive else line.casefold()
            if needle in haystack:
                matches.append(
                    f"{file_path.relative_to(_PROJECT_ROOT).as_posix()}:{line_number}: "
                    f"{_redact(line.strip())[:500]}"
                )
                if len(matches) >= _MAX_RESULTS:
                    break
        if len(matches) >= _MAX_RESULTS:
            break
    body = "\n".join(matches) if matches else "(no matches)"
    suffix = " (result limit reached)" if len(matches) >= _MAX_RESULTS else ""
    return (
        f"status=done action=inspect_codebase operation=search "
        f"query={query!r} results={len(matches)}{suffix}\n{body}"
    )


def inspect_codebase(parameters: dict, **_context) -> str:
    """List safe paths, search source text, or read a bounded line range."""
    parameters = parameters or {}
    operation = str(parameters.get("operation", "")).casefold().strip()
    if operation not in {"list", "search", "read", "ast_symbols"}:
        return outcome.failed(
            "inspect_codebase", "operation must be list, search, read, or ast_symbols"
        )
    try:
        relative = parameters.get("path", ".")
        target = _resolve_relative(relative)
        if operation == "list":
            return _list_directory(target)
        if operation == "search":
            return _search(
                target,
                parameters.get("query", ""),
                bool(parameters.get("case_sensitive", False)),
            )
        if operation == "ast_symbols":
            if target.is_file() and target.suffix.casefold() != ".py":
                return outcome.failed(
                    "inspect_codebase",
                    "ast_symbols requires a Python file or directory.",
                )
            report = index_symbols(
                _PROJECT_ROOT,
                target,
                query=parameters.get("query", ""),
            )
            return (
                "status=done action=inspect_codebase operation=ast_symbols\n"
                + json.dumps(report, ensure_ascii=False, indent=2)
            )
        start_line = parameters.get("start_line", 1)
        max_lines = parameters.get("max_lines", 100)
        if not isinstance(start_line, int) or isinstance(start_line, bool) or start_line < 1:
            return outcome.failed("inspect_codebase", "start_line must be an integer >= 1")
        if not isinstance(max_lines, int) or isinstance(max_lines, bool) or max_lines < 1:
            return outcome.failed("inspect_codebase", "max_lines must be an integer >= 1")
        max_lines = min(max_lines, _MAX_READ_LINES)
        return _read_file(target, start_line, max_lines)
    except (ValueError, SecurityError) as exc:
        return outcome.failed("inspect_codebase", str(exc))
    except FileNotFoundError as exc:
        return outcome.failed("inspect_codebase", str(exc))
    except OSError as exc:
        return outcome.failed(
            "inspect_codebase", f"could not inspect path ({type(exc).__name__})"
        )


TOOL = {
    "name": "inspect_codebase",
    "description": (
        "Read-only inspection of JARVIS's own project source. Use operation=list "
        "to list one directory, search literal text, read a bounded line range, "
        "or ast_symbols to index Python classes/functions/signatures and cross-file "
        "name references. Never infer filenames, line numbers, symbols, or root "
        "causes from list output alone. For diagnosis, always chain list → search "
        "→ read with the exact start_line and max_lines (or ast_symbols) before "
        "naming a file, function, or cause. When escalating an edit to code_helper, "
        "provide the exact project-relative file path and inspected line range. "
        "Paths must be project-relative. "
        "Sensitive files and excluded/heavy directories are blocked; this tool "
        "cannot create, modify, or delete files."
    ),
    "tier": "core",
    "parameters": {
        "type": "OBJECT",
        "properties": {
            "operation": {
                "type": "STRING",
                "enum": ["list", "search", "read", "ast_symbols"],
            },
            "path": {
                "type": "STRING",
                "description": "Project-relative file or directory; defaults to project root.",
            },
            "query": {
                "type": "STRING",
                "description": "Text or symbol to search for (search operation only).",
            },
            "case_sensitive": {
                "type": "BOOLEAN",
                "description": "Whether search matching is case-sensitive.",
            },
            "start_line": {
                "type": "INTEGER",
                "description": "1-based first line for read; defaults to 1.",
            },
            "max_lines": {
                "type": "INTEGER",
                "description": "Number of lines to return, capped at 200.",
            },
        },
        "required": ["operation"],
    },
    "handler": inspect_codebase,
}

import os
import platform
import shutil
import subprocess
from datetime import datetime
from pathlib import Path

try:
    import send2trash
    _SEND2TRASH = True
except ImportError:
    _SEND2TRASH = False

from core import outcome
from core.security_guard import (
    SecurityError,
    validate_not_private,
    validate_parameter_paths,
)
from core.spreadsheet_writer import validate_xlsx_file, write_xlsx_content
from core.undo import push_undo
from core.working_memory import get_working_memory

_OS = platform.system()  # "Windows" | "Darwin" | "Linux"

# Undo keeps a file's previous contents in memory so `write` can be reversed.
# Above this size it does not — a 200 MB log would sit in RAM for the rest of
# the session to protect an edit nobody is going to take back.
_UNDO_CONTENT_LIMIT = 1_000_000
_PROJECT_ROOT = Path(__file__).resolve().parents[1]


def _undo_move(src: Path, dst: Path):
    """Reverse of a move: put it back where it came from."""
    def _fn():
        validate_not_private(src)
        validate_not_private(dst)
        if not dst.exists():
            return f"'{dst.name}' is no longer there — nothing moved back."
        src.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(dst), str(src))
        return f"'{src.name}' is back in {src.parent.name}/."
    return _fn


def _undo_create(target: Path):
    """Reverse of a create: remove what we made — and only if we still made it.

    Deliberately refuses to touch a directory that has since been filled: the
    undo for 'create a folder' is not 'delete whatever ended up in it'."""
    def _fn():
        validate_not_private(target)
        if not target.exists():
            return f"'{target.name}' is already gone."
        if target.is_dir():
            if any(target.iterdir()):
                return (f"'{target.name}' is not empty any more — "
                        f"leaving it alone rather than deleting your files.")
            target.rmdir()
        else:
            target.unlink()
        return f"Removed '{target.name}'."
    return _fn


def _undo_write(target: Path, previous: str | None):
    """Reverse of a write: restore the old contents, or remove a file that did
    not exist before the write created it."""
    def _fn():
        validate_not_private(target)
        if previous is None:
            if target.exists():
                target.unlink()
                return f"Removed '{target.name}' — it did not exist before."
            return f"'{target.name}' is already gone."
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(previous, encoding="utf-8")
        return f"Restored the previous contents of '{target.name}'."
    return _fn


def _undo_binary_write(target: Path, previous: bytes | None):
    """Restore a binary file snapshot without decoding it as text."""
    def _fn():
        validate_not_private(target)
        if previous is None:
            if target.exists():
                target.unlink()
                return f"Removed '{target.name}' — it did not exist before."
            return f"'{target.name}' is already gone."
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(previous)
        return f"Restored the previous contents of '{target.name}'."
    return _fn


def _restore_from_trash(original: Path) -> str:
    """Best-effort undelete.

    delete_file uses send2trash, which is the right call: the file lands in the
    Recycle Bin / Trash where the person can also find it themselves. Getting it
    back out again is shell work and only reliable on Windows, where pywin32 is
    already a dependency. Everywhere else this says where the file is instead of
    pretending it failed — the file is not lost either way."""
    validate_not_private(original)
    if _OS == "Windows":
        try:
            import win32com.client
            shell = win32com.client.Dispatch("Shell.Application")
            bin_folder = shell.NameSpace(10)      # ssfBITBUCKET
            for item in bin_folder.Items():
                if str(bin_folder.GetDetailsOf(item, 1)).strip().lower() == \
                        str(original.parent).strip().lower():
                    if str(item.Name).strip().lower() == original.name.strip().lower():
                        item.InvokeVerb("UNDELETE")
                        return f"'{original.name}' restored from the Recycle Bin."
        except Exception as e:
            print(f"[file] Recycle Bin restore failed: {e}")
    return (f"'{original.name}' is in the Recycle Bin — I could not pull it back "
            f"automatically, but it is there and can be restored by hand.")


def _is_safe_path(target: Path) -> bool:
    """Allow filesystem paths except the configured private tree."""
    try:
        validate_not_private(target)
        return True
    except SecurityError:
        return False
    except Exception:
        return False

def _get_desktop() -> Path:
    if _OS == "Linux":
        xdg = os.environ.get("XDG_DESKTOP_DIR", "")
        if xdg and Path(xdg).exists():
            return Path(xdg)
    return Path.home() / "Desktop"

def _get_downloads() -> Path:
    if _OS == "Linux":
        xdg = os.environ.get("XDG_DOWNLOAD_DIR", "")
        if xdg and Path(xdg).exists():
            return Path(xdg)
    return Path.home() / "Downloads"

def _get_documents() -> Path:
    if _OS == "Linux":
        xdg = os.environ.get("XDG_DOCUMENTS_DIR", "")
        if xdg and Path(xdg).exists():
            return Path(xdg)
    return Path.home() / "Documents"

def _get_pictures() -> Path:
    if _OS == "Linux":
        xdg = os.environ.get("XDG_PICTURES_DIR", "")
        if xdg and Path(xdg).exists():
            return Path(xdg)
    return Path.home() / "Pictures"

def _get_music() -> Path:
    if _OS == "Linux":
        xdg = os.environ.get("XDG_MUSIC_DIR", "")
        if xdg and Path(xdg).exists():
            return Path(xdg)
    return Path.home() / "Music"

def _get_videos() -> Path:
    if _OS == "Linux":
        xdg = os.environ.get("XDG_VIDEOS_DIR", "")
        if xdg and Path(xdg).exists():
            return Path(xdg)
    return Path.home() / "Videos"


def _resolve_path(raw: str) -> Path:
    shortcuts: dict[str, Path] = {
        "desktop":   _get_desktop(),
        "downloads": _get_downloads(),
        "documents": _get_documents(),
        "pictures":  _get_pictures(),
        "music":     _get_music(),
        "videos":    _get_videos(),
        "home":      Path.home(),
    }
    raw   = raw.strip().strip('"').strip("'")
    lower = raw.lower()
    if lower in shortcuts:
        candidate = validate_not_private(shortcuts[lower])
        validate_parameter_paths({"path": str(candidate)})
        candidate = candidate.resolve(strict=False)
        _record_location(candidate, "folder", "resolve")
        return candidate

    # "desktop/notes/a.md" and "desktop\notes\a.md" — a shortcut followed by a
    # sub-path.  Without this branch the whole string falls through to the
    # relative-path return below and is resolved against the process CWD instead
    # of the real Desktop: an "Access denied" when the project lives outside the
    # home directory, or — worse — a silent write into a stray "desktop" folder
    # inside the project when it lives inside it.
    head, sep, rest = raw.replace("\\", "/").partition("/")
    if sep and head.lower() in shortcuts:
        rest = rest.strip("/")
        candidate = shortcuts[head.lower()] / rest if rest else shortcuts[head.lower()]
        candidate = validate_not_private(candidate)
        validate_parameter_paths({"path": str(candidate)})
        candidate = candidate.resolve(strict=False)
        _record_location(candidate, "folder", "resolve")
        return candidate

    direct = Path(raw).expanduser()
    if direct.is_absolute():
        direct = validate_not_private(direct)
        validate_parameter_paths({"path": str(direct)})
        direct = direct.resolve(strict=False)
        _record_location(direct, "folder" if direct.is_dir() else "file", "resolve")
        return direct
    cwd_candidate = (Path.cwd() / direct).resolve(strict=False)
    if cwd_candidate.exists():
        cwd_candidate = validate_not_private(cwd_candidate)
        validate_parameter_paths({"path": str(cwd_candidate)})
        _record_location(cwd_candidate, "folder" if cwd_candidate.is_dir() else "file", "resolve")
        return cwd_candidate

    memory = get_working_memory()
    remembered = memory.resolve_reference(raw)
    if remembered:
        remembered_path = validate_not_private(Path(remembered).expanduser())
        validate_parameter_paths({"path": str(remembered_path)})
        if remembered_path.exists():
            return remembered_path.resolve(strict=False)

    roots = [
        _PROJECT_ROOT / "external_repos",
        _PROJECT_ROOT,
        _get_downloads(),
        _get_desktop(),
        _get_documents(),
    ]
    needle = raw.casefold()
    for root in roots:
        try:
            root = validate_not_private(root).resolve(strict=False)
            validate_parameter_paths({"path": str(root)})
        except (SecurityError, PermissionError, OSError):
            continue
        if not root.is_dir():
            continue
        for child in sorted(root.iterdir(), key=lambda item: item.name.casefold())[:2000]:
            try:
                if child.name.casefold() == needle:
                    resolved = validate_not_private(child)
                    validate_parameter_paths({"path": str(resolved)})
                    resolved = resolved.resolve(strict=False)
                    _record_location(resolved, "folder" if resolved.is_dir() else "file", "resolve")
                    return resolved
                if root == (_PROJECT_ROOT / "external_repos").resolve(strict=False):
                    suffix_match = child.name.casefold().endswith(f"--{needle}")
                    source_candidate = child / "source"
                    if suffix_match and source_candidate.is_dir():
                        resolved = validate_not_private(source_candidate)
                        validate_parameter_paths({"path": str(resolved)})
                        resolved = resolved.resolve(strict=False)
                        _record_location(resolved, "folder", "resolve")
                        return resolved
                    if source_candidate.is_dir() and source_candidate.name.casefold() == needle:
                        resolved = validate_not_private(source_candidate)
                        validate_parameter_paths({"path": str(resolved)})
                        resolved = resolved.resolve(strict=False)
                        _record_location(resolved, "folder", "resolve")
                        return resolved
            except (SecurityError, PermissionError, OSError):
                continue

    for root in roots:
        try:
            root = validate_not_private(root).resolve(strict=False)
        except (SecurityError, PermissionError, OSError):
            continue
        if not root.is_dir():
            continue
        scanned = 0
        for current, dirnames, filenames in os.walk(root, topdown=True):
            dirnames[:] = [
                dirname for dirname in dirnames
                if _is_safe_path(Path(current) / dirname)
            ][:100]
            candidates = list(dirnames) + filenames
            for name in candidates:
                if name.casefold() == needle:
                    candidate = validate_not_private(Path(current) / name)
                    validate_parameter_paths({"path": str(candidate)})
                    if candidate.exists():
                        candidate = candidate.resolve(strict=False)
                        _record_location(candidate, "folder" if candidate.is_dir() else "file", "resolve")
                        return candidate
            scanned += len(candidates)
            if scanned >= 2000:
                break

    candidate = validate_not_private((Path.cwd() / direct).resolve(strict=False))
    validate_parameter_paths({"path": str(candidate)})
    return candidate


def _record_location(target: Path, kind: str, action: str) -> None:
    try:
        resolved = target.expanduser().resolve(strict=False)
        validate_parameter_paths({"path": str(resolved)})
        memory = get_working_memory()
        memory.record_resolved_path(resolved, kind, resolved.name)
        memory.record_action(action, f"Resolved {kind}: {resolved}")
    except (SecurityError, OSError, ValueError, TypeError):
        return

def _format_size(b: int) -> str:
    for unit in ["B", "KB", "MB", "GB", "TB"]:
        if b < 1024:
            return f"{b:.1f} {unit}"
        b /= 1024
    return f"{b:.1f} TB"

def _safe_trash(target: Path) -> str:

    validate_not_private(target)
    if not _SEND2TRASH:
        return (
            "send2trash is not installed. "
            "Run: pip install send2trash — "
            "Permanent deletion is disabled for safety."
        )
    send2trash.send2trash(str(target))
    return f"Moved to Trash: {target.name}"


def list_files(path: str = "desktop", show_hidden: bool = False) -> str:
    try:
        target = _resolve_path(path)
        if not _is_safe_path(target):
            return f"Access denied: {target}"
        if not target.exists():
            return f"Path not found: {target}"
        if not target.is_dir():
            return f"Not a directory: {target}"

        items = []
        for item in sorted(target.iterdir()):
            if not _is_safe_path(item):
                continue
            if not show_hidden and item.name.startswith("."):
                continue
            if item.is_dir():
                items.append(f"📁 {item.name}/")
            else:
                size = _format_size(item.stat().st_size)
                items.append(f"📄 {item.name} ({size})")

        if not items:
            return f"Directory is empty: {target.name}/"

        return f"Contents of {target.name}/ ({len(items)} items):\n" + "\n".join(items)

    except PermissionError:
        return f"Permission denied: {path}"
    except Exception as e:
        return f"Error listing files: {e}"


def create_file(path: str, name: str = "", content: str = "") -> str:
    try:
        base   = _resolve_path(path)
        target = (base / name) if name else base
        if not _is_safe_path(target):
            return f"Access denied: {target}"
        target.parent.mkdir(parents=True, exist_ok=True)
        _record_location(target, "file", "create_file")
        existed = target.exists()
        if target.suffix.casefold() == ".xlsx":
            previous = target.read_bytes() if existed else None
            write_xlsx_content(content, target)
            push_undo(
                f"created {target.name}",
                _undo_binary_write(target, previous) if existed else _undo_create(target),
            )
            return f"Workbook created: {target.name}"
        previous = None
        if existed:
            try:
                previous = target.read_text(encoding="utf-8", errors="ignore")
            except Exception:
                previous = None
        target.write_text(content, encoding="utf-8")
        push_undo(f"created {target.name}",
                  _undo_write(target, previous) if existed else _undo_create(target))
        return f"File created: {target.name}"
    except Exception as e:
        return f"Could not create file: {e}"


def create_folder(path: str, name: str = "") -> str:
    try:
        base   = _resolve_path(path)
        target = (base / name) if name else base
        if not _is_safe_path(target):
            return f"Access denied: {target}"
        already = target.exists()
        target.mkdir(parents=True, exist_ok=True)
        _record_location(target, "folder", "create_folder")
        # Only offer to undo a folder we actually made. "mkdir -p" on something
        # that was already there is not a change, and undoing it would delete a
        # directory the user has had for years.
        if not already:
            push_undo(f"created folder {target.name}", _undo_create(target))
        return f"Folder created: {target.name}"
    except Exception as e:
        return f"Could not create folder: {e}"


def delete_file(path: str, name: str = "") -> str:
    try:
        base   = _resolve_path(path)
        target = (base / name) if name else base
        if not _is_safe_path(target):
            return f"Access denied: {target}"
        if not target.exists():
            return f"Not found: {target.name}"

        # Safe-directory check — protect critical user folders
        protected = {
            _get_desktop(), _get_downloads(), _get_documents(),
            _get_pictures(), _get_music(), _get_videos(), Path.home()
        }
        if target.resolve() in {p.resolve() for p in protected}:
            return f"Protected directory, cannot delete: {target.name}"

        _record_location(target, "folder" if target.is_dir() else "file", "delete")
        original = target.resolve()
        result   = _safe_trash(target)
        if result.startswith("Moved to Trash"):
            push_undo(f"deleted {original.name}",
                      lambda p=original: _restore_from_trash(p))
        return result

    except PermissionError:
        return f"Permission denied: {path}"
    except Exception as e:
        return f"Could not delete: {e}"


def move_file(path: str, name: str = "", destination: str = "") -> str:
    try:
        base   = _resolve_path(path)
        src    = (base / name) if name else base
        dst    = _resolve_path(destination) if destination else None

        if not _is_safe_path(src):
            return f"Access denied (source): {src}"
        if dst is None:
            return "No destination specified."
        if not _is_safe_path(dst):
            return f"Access denied (destination): {dst}"
        if not src.exists():
            return f"Source not found: {src.name}"

        if dst.is_dir():
            dst = dst / src.name

        if dst.suffix.casefold() == ".xlsx":
            validate_xlsx_file(src)
        dst.parent.mkdir(parents=True, exist_ok=True)
        origin = src.resolve()
        shutil.move(str(src), str(dst))
        _record_location(dst, "folder" if dst.is_dir() else "file", "move")
        _record_location(origin, "folder" if origin.is_dir() else "file", "move")
        push_undo(f"moved {origin.name} to {dst.parent.name}/",
                  _undo_move(origin, dst.resolve()))
        return f"Moved: {src.name} → {dst.parent.name}/"

    except Exception as e:
        return f"Could not move: {e}"


def copy_file(path: str, name: str = "", destination: str = "") -> str:
    try:
        base = _resolve_path(path)
        src  = (base / name) if name else base
        dst  = _resolve_path(destination) if destination else None

        if not _is_safe_path(src):
            return f"Access denied (source): {src}"
        if dst is None:
            return "No destination specified."
        if not _is_safe_path(dst):
            return f"Access denied (destination): {dst}"
        if not src.exists():
            return f"Source not found: {src.name}"

        if dst.is_dir():
            dst = dst / src.name

        if dst.suffix.casefold() == ".xlsx":
            if src.is_dir():
                return "Could not copy: a directory cannot be saved as an XLSX workbook."
            validate_xlsx_file(src)
        dst.parent.mkdir(parents=True, exist_ok=True)

        if src.is_dir():
            shutil.copytree(str(src), str(dst), symlinks=True)
        else:
            shutil.copy2(str(src), str(dst))

        # The undo for a copy is deleting the copy — never the original.
        _copy = dst.resolve()
        _record_location(_copy, "folder" if _copy.is_dir() else "file", "copy")
        def _undo_copy():
            if not _copy.exists():
                return f"The copy '{_copy.name}' is already gone."
            if _copy.is_dir():
                shutil.rmtree(_copy)
            else:
                _copy.unlink()
            return f"Removed the copy in {_copy.parent.name}/."
        push_undo(f"copied {src.name} to {dst.parent.name}/", _undo_copy)

        return f"Copied: {src.name} → {dst.parent.name}/"

    except Exception as e:
        return f"Could not copy: {e}"


def rename_file(path: str, name: str = "", new_name: str = "") -> str:
    try:
        base     = _resolve_path(path)
        target   = (base / name) if name else base
        if not _is_safe_path(target):
            return f"Access denied: {target}"
        if not target.exists():
            return f"Not found: {target.name}"
        if not new_name:
            return "No new name provided."

        new_path = target.parent / new_name
        if new_path.exists():
            return f"A file named '{new_name}' already exists here."

        if new_path.suffix.casefold() == ".xlsx":
            validate_xlsx_file(target)
        old_path = target.resolve()
        target.rename(new_path)
        _record_location(new_path, "folder" if new_path.is_dir() else "file", "rename")
        push_undo(f"renamed {old_path.name} to {new_name}",
                  _undo_move(old_path, new_path.resolve()))
        return f"Renamed: {target.name} → {new_name}"

    except Exception as e:
        return f"Could not rename: {e}"


def read_file(path: str, name: str = "", max_chars: int = 4000) -> str:
    try:
        base   = _resolve_path(path)
        target = (base / name) if name else base
        if not _is_safe_path(target):
            return f"Access denied: {target}"
        if not target.exists():
            return f"File not found: {target.name}"
        if not target.is_file():
            return f"Not a file: {target.name}"

        content = target.read_text(encoding="utf-8", errors="ignore")
        _record_location(target, "file", "read")
        if len(content) > max_chars:
            content = content[:max_chars] + f"\n\n[Truncated — {len(content)} total chars]"
        return content

    except SecurityError as e:
        return f"Access denied: {e}"
    except Exception as e:
        return f"Could not read file: {e}"


def write_file(path: str, name: str = "", content: str = "",
               append: bool = False) -> str:
    try:
        base   = _resolve_path(path)
        target = (base / name) if name else base
        if not _is_safe_path(target):
            return f"Access denied: {target}"
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.suffix.casefold() == ".xlsx":
            if append:
                return (
                    "Could not write file: appending raw text to an XLSX workbook "
                    "is unsupported; provide the complete workbook content."
                )
            previous_bytes = None
            undoable = True
            if target.exists():
                try:
                    if target.stat().st_size > _UNDO_CONTENT_LIMIT:
                        undoable = False
                    else:
                        previous_bytes = target.read_bytes()
                except OSError:
                    undoable = False
            write_xlsx_content(content, target)
            _record_location(target, "file", "write")
            if undoable:
                push_undo(
                    f"wrote to {target.name}",
                    _undo_binary_write(target, previous_bytes),
                )
                return f"Workbook written: {target.name}"
            return (
                f"Workbook written: {target.name}. "
                "(The previous file was too large to keep a copy of, so this "
                "write cannot be undone.)"
            )

        # Snapshot before writing. None means "did not exist", which is a
        # different undo (delete it) from "existed and had this in it".
        previous: str | None = None
        undoable = True
        if target.exists():
            try:
                if target.stat().st_size > _UNDO_CONTENT_LIMIT:
                    undoable = False       # too large to hold in memory
                else:
                    previous = target.read_text(encoding="utf-8", errors="ignore")
            except Exception:
                undoable = False           # binary, locked, unreadable

        mode = "a" if append else "w"
        with open(target, mode, encoding="utf-8") as f:
            f.write(content)
        _record_location(target, "file", "write")

        action = "Appended to" if append else "Written to"
        if undoable:
            push_undo(f"wrote to {target.name}", _undo_write(target, previous))
            return f"{action}: {target.name}"
        return (f"{action}: {target.name}. "
                f"(Too large to keep a copy of the old contents, so this one "
                f"cannot be undone.)")
    except Exception as e:
        return f"Could not write file: {e}"


def find_files(name: str = "", extension: str = "",
               path: str = "home", max_results: int = 20) -> str:
    try:
        search_path = _resolve_path(path)
        if not _is_safe_path(search_path):
            return f"Access denied: {search_path}"
        if not search_path.exists():
            return f"Search path not found: {path}"
        _record_location(search_path, "folder", "find")

        results    = []
        dir_count  = 0
        max_dirs   = 500  # performance + safety limit

        stop_search = False
        for root, dirnames, filenames in os.walk(search_path, topdown=True):
            root_path = Path(root)
            dirnames[:] = [
                dirname for dirname in dirnames
                if _is_safe_path(root_path / dirname)
            ]
            dir_count += len(dirnames)
            if dir_count > max_dirs:
                dirnames[:] = []
                dir_count = max_dirs
            for filename in filenames:
                item = root_path / filename
                if not _is_safe_path(item):
                    continue
                if extension and item.suffix.lower() != extension.lower():
                    continue
                if name and name.lower() not in item.name.lower():
                    continue
                size = _format_size(item.stat().st_size)
                results.append(f"📄 {item.name} ({size}) — {item.parent}")
                _record_location(item, "file", "find")
                if len(results) >= max_results:
                    stop_search = True
                    break
            if stop_search:
                break

        if not results:
            query = name or extension or "files"
            return f"No {query} found in {search_path.name}/"

        return f"Found {len(results)} file(s):\n" + "\n".join(results)

    except Exception as e:
        return f"Search error: {e}"


def get_largest_files(path: str = "downloads", count: int = 10) -> str:
    count = min(count, 50)  # maksimum 50
    try:
        search_path = _resolve_path(path)
        if not _is_safe_path(search_path):
            return f"Access denied: {search_path}"
        if not search_path.exists():
            return f"Path not found: {path}"

        files = []
        for root, dirnames, filenames in os.walk(search_path, topdown=True):
            root_path = Path(root)
            dirnames[:] = [
                dirname for dirname in dirnames
                if _is_safe_path(root_path / dirname)
            ]
            for filename in filenames:
                item = root_path / filename
                if not _is_safe_path(item):
                    continue
                try:
                    files.append((item.stat().st_size, item))
                except Exception:
                    continue

        files.sort(reverse=True)
        top = files[:count]

        if not top:
            return "No files found."

        lines = [f"Top {len(top)} largest files in {search_path.name}/:"]
        for size, f in top:
            lines.append(f"  {_format_size(size):>10}  {f.name}  ({f.parent})")

        return "\n".join(lines)

    except Exception as e:
        return f"Error: {e}"


def get_disk_usage(path: str = "home") -> str:
    try:
        target = _resolve_path(path)
        usage  = shutil.disk_usage(target)
        pct    = usage.used / usage.total * 100
        return (
            f"Disk usage ({target}):\n"
            f"  Total : {_format_size(usage.total)}\n"
            f"  Used  : {_format_size(usage.used)} ({pct:.1f}%)\n"
            f"  Free  : {_format_size(usage.free)}"
        )
    except Exception as e:
        return f"Could not get disk usage: {e}"


def organize_desktop() -> str:
    type_map = {
        "Images":    {".jpg", ".jpeg", ".png", ".gif", ".bmp", ".webp", ".svg", ".ico", ".heic"},
        "Documents": {".pdf", ".doc", ".docx", ".txt", ".xls", ".xlsx",
                      ".ppt", ".pptx", ".csv", ".odt", ".ods", ".odp"},
        "Videos":    {".mp4", ".avi", ".mkv", ".mov", ".wmv", ".flv", ".webm", ".m4v"},
        "Music":     {".mp3", ".wav", ".flac", ".aac", ".ogg", ".wma", ".m4a"},
        "Archives":  {".zip", ".rar", ".7z", ".tar", ".gz", ".bz2", ".xz"},
        "Code":      {".py", ".js", ".ts", ".html", ".css", ".json", ".xml",
                      ".cpp", ".java", ".cs", ".go", ".rs", ".sh"},
    }

    desktop = _get_desktop()
    validate_not_private(desktop)
    moved, skipped = [], []
    journal: list[tuple[Path, Path]] = []   # (where it was, where it went)

    try:
        for item in desktop.iterdir():
            if not _is_safe_path(item):
                continue
            # Leave folders, hidden files and organize-folders untouched
            if item.is_dir() or item.name.startswith("."):
                continue
            if item.name in {k for k in type_map}:
                continue

            ext        = item.suffix.lower()
            target_dir = desktop / "Others"
            for folder, exts in type_map.items():
                if ext in exts:
                    target_dir = desktop / folder
                    break

            validate_not_private(target_dir)
            target_dir.mkdir(exist_ok=True)
            new_path = target_dir / item.name

            if new_path.exists():
                skipped.append(item.name)
                continue

            origin = item.resolve()
            shutil.move(str(item), str(new_path))
            journal.append((origin, new_path.resolve()))
            moved.append(f"{item.name} → {target_dir.name}/")

        # One command, dozens of moves — so one undo that reverses all of them.
        # Without this, "organize my desktop" is the single least reversible
        # thing the assistant can do to a person's files, and it was completely
        # ungated.
        if journal:
            def _undo_organize(entries=tuple(journal)):
                restored = 0
                for origin, moved_to in entries:
                    try:
                        validate_not_private(origin)
                        validate_not_private(moved_to)
                        if moved_to.exists():
                            origin.parent.mkdir(parents=True, exist_ok=True)
                            shutil.move(str(moved_to), str(origin))
                            restored += 1
                    except Exception as e:
                        print(f"[file] undo organize: {moved_to.name}: {e}")
                # Clear away the folders we created, but only while they are
                # empty — anything the user put in since stays.
                for folder in {m.parent for _o, m in entries}:
                    try:
                        validate_not_private(folder)
                        if folder.exists() and folder.is_dir() and not any(folder.iterdir()):
                            folder.rmdir()
                    except Exception:
                        pass
                return f"{restored} file(s) put back on the desktop."
            push_undo(f"organized the desktop ({len(journal)} files)", _undo_organize)

        result = f"Desktop organized: {len(moved)} files moved."
        if moved:
            preview = moved[:8]
            result += "\n" + "\n".join(preview)
            if len(moved) > 8:
                result += f"\n... and {len(moved) - 8} more."
        if skipped:
            result += f"\n{len(skipped)} file(s) skipped (name conflict)."
        return result

    except Exception as e:
        return f"Could not organize desktop: {e}"


def get_file_info(path: str, name: str = "") -> str:
    try:
        base   = _resolve_path(path)
        target = (base / name) if name else base
        if not _is_safe_path(target):
            return f"Access denied: {target}"
        if not target.exists():
            return f"Not found: {target.name}"
        _record_location(target, "folder" if target.is_dir() else "file", "info")

        stat = target.stat()
        info = {
            "Name":      target.name,
            "Type":      "Folder" if target.is_dir() else "File",
            "Size":      _format_size(stat.st_size),
            "Location":  str(target.parent),
            "Created":   datetime.fromtimestamp(stat.st_ctime).strftime("%Y-%m-%d %H:%M"),
            "Modified":  datetime.fromtimestamp(stat.st_mtime).strftime("%Y-%m-%d %H:%M"),
            "Extension": target.suffix or "—",
        }
        return "\n".join(f"  {k}: {v}" for k, v in info.items())

    except Exception as e:
        return f"Could not get file info: {e}"


def open_folder(path: str = "downloads", player=None) -> str:
    """Open a safe local directory and confirm the actual Explorer location."""
    try:
        if not isinstance(path, str) or not path.strip():
            return outcome.failed("open_folder", "no directory path was provided")
        target = _resolve_path(path).expanduser().resolve(strict=True)
        if not _is_safe_path(target):
            return outcome.failed(
                "open_folder", "the requested directory is outside the permitted home folder",
                path=target,
            )
        if not target.is_dir():
            return outcome.failed(
                "open_folder", "the requested path is not a directory", path=target,
            )
        _record_location(target, "folder", "open_folder")

        if _OS == "Windows":
            os.startfile(str(target))
        elif _OS == "Darwin":
            subprocess.Popen(
                ["open", str(target)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        elif _OS == "Linux":
            subprocess.Popen(
                ["xdg-open", str(target)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        else:
            return outcome.failed(
                "open_folder", f"unsupported operating system: {_OS}", path=target,
            )

        try:
            from actions.computer_control import _get_api_key
            from engines.folder_path_verifier import verify_folder_path

            api_key = _get_api_key()
        except Exception as exc:
            print(f"[File] Folder verifier setup failed: {type(exc).__name__}: {exc}")
            api_key = ""
            verify_folder_path = None

        if verify_folder_path is None:
            return outcome.unverified(
                "open_folder",
                "the folder open request was sent, but the local verifier is unavailable",
                path=target,
                verified=False,
            )

        verification = verify_folder_path(
            target,
            api_key=api_key,
            timeout=75.0,
        )
        if verification.get("verified") is True:
            return outcome.done(
                "open_folder",
                path=target,
                verified=True,
                method=verification.get("method"),
            )
        return outcome.unverified(
            "open_folder",
            str(
                verification.get("reason")
                or "the current File Explorer path was not confirmed"
            ),
            path=target,
            verified=False,
            method=verification.get("method"),
        )
    except FileNotFoundError:
        return outcome.failed(
            "open_folder", "the requested directory does not exist", path=path,
        )
    except Exception as exc:
        return outcome.failed(
            "open_folder", f"the directory could not be opened ({type(exc).__name__})",
            path=path,
        )


def file_controller(
    parameters: dict = None,
    response=None,
    player=None,
    session_memory=None,
) -> str:
    params = parameters or {}
    action = params.get("action", "").lower().strip()
    path   = params.get("path", "desktop")
    name   = params.get("name", "")

    if player:
        print(f"[File] {action} {name or path}")  # terminal, not the HUD

    try:
        if action == "open_folder":
            return open_folder(path, player=player)

        elif action == "list":
            return list_files(path)

        elif action == "create_file":
            return create_file(path, name=name, content=params.get("content", ""))

        elif action == "create_folder":
            return create_folder(path, name=name)

        elif action == "delete":
            return delete_file(path, name=name)

        elif action == "move":
            return move_file(path, name=name, destination=params.get("destination", ""))

        elif action == "copy":
            return copy_file(path, name=name, destination=params.get("destination", ""))

        elif action == "rename":
            return rename_file(path, name=name, new_name=params.get("new_name", ""))

        elif action == "read":
            return read_file(path, name=name)

        elif action == "write":
            return write_file(
                path, name=name,
                content=params.get("content", ""),
                append=params.get("append", False)
            )

        elif action == "find":
            return find_files(
                name=name or params.get("name", ""),
                extension=params.get("extension", ""),
                path=path,
                max_results=min(int(params.get("max_results", 20)), 50),
            )

        elif action == "largest":
            return get_largest_files(
                path=path,
                count=int(params.get("count", 10)),
            )

        elif action == "disk_usage":
            return get_disk_usage(path)

        elif action == "organize_desktop":
            return organize_desktop()

        elif action == "info":
            return get_file_info(path, name=name)

        else:
            return f"Unknown action: '{action}'"

    except Exception as e:
        return f"File controller error ({action}): {e}"


# ── Tool declaration (auto-discovered by core/action_loader.py) ──────────────
TOOL = {
    "name": "file_controller",
    "description": "Manages files and folders: open and verify a folder in the file browser; list, create, delete, move, copy, rename, read, write, find, disk usage.",
    "parameters": {
        "type": "OBJECT",
        "properties": {
            "action": {
                "type": "STRING",
                "description": "open_folder | list | create_file | create_folder | delete | move | copy | rename | read | write | find | largest | disk_usage | organize_desktop | info"
            },
            "path": {
                "type": "STRING",
                "description": "File/folder path or shortcut: desktop, downloads, documents, home"
            },
            "destination": {
                "type": "STRING",
                "description": "Destination path for move/copy"
            },
            "new_name": {
                "type": "STRING",
                "description": "New name for rename"
            },
            "content": {
                "type": "STRING",
                "description": "Content for create_file/write"
            },
            "name": {
                "type": "STRING",
                "description": "File name to search for"
            },
            "extension": {
                "type": "STRING",
                "description": "File extension to search (e.g. .pdf)"
            },
            "count": {
                "type": "INTEGER",
                "description": "Number of results for largest"
            }
        },
        "required": [
            "action"
        ]
    },
    "handler": file_controller,
}

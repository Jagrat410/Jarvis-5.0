import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

from code_engineer import (
    apply_verified_changes,
    architect_feature,
    engineer_file,
    run_python_file,
)
from code_engineer.architect import _parse_files
from core import confirm, outcome
from core.security_guard import (
    validate_command_not_private,
    validate_not_private,
    validate_parameter_paths,
)
from core.spreadsheet_writer import write_xlsx_content


def get_base_dir():
    if getattr(sys, "frozen", False):
        return Path(sys.executable).parent
    return Path(__file__).resolve().parent.parent

BASE_DIR           = get_base_dir()
API_CONFIG_PATH    = BASE_DIR / "config" / "api_keys.json"
DESKTOP            = Path.home() / "Desktop"
MAX_BUILD_ATTEMPTS = 3
MAX_BACKUPS_PER_FILE = 5
EDIT_CHECK_TIMEOUT_SECONDS = 90
CORE_RUNTIME_FILES = frozenset({
    "main.py",
    "ui.py",
    "actions/computer_control.py",
    "actions/browser_control.py",
    "core/visual_loop.py",
    "core/gemini.py",
    "core/outcome.py",
    "core/window_oracle.py",
    "actions/codebase_inspector.py",
    "actions/code_helper.py",
})
# Model choice lives in core/gemini.py, and so does the timeout and the
# fallback ladder. Writing a model name here is what left this file hanging
# forever whenever that one alias was unwell.
from core import gemini


def _get_api_key() -> str:
    with open(API_CONFIG_PATH, "r", encoding="utf-8") as f:
        return json.load(f)["gemini_api_key"]


def _get_gemini(tier: str = gemini.SMART):
    """Writing and fixing code is the reasoning tier; a 60s deadline because a
    whole file can come back."""
    class _W:
        def generate_content(self, contents):
            resp = gemini.call(contents, tier=tier, timeout_ms=60000)
            if resp is None:
                raise RuntimeError("every Gemini model on the ladder failed")
            return resp

    return _W()


def _clean_code(text: str) -> str:
    text = text.strip()
    text = re.sub(r"^```[a-zA-Z]*\n?", "", text)
    text = re.sub(r"\n?```$", "", text)
    return text.strip()


def _resolve_save_path(output_path: str, language: str) -> Path:
    ext_map = {
        "python": ".py", "py": ".py",
        "javascript": ".js", "js": ".js",
        "typescript": ".ts", "ts": ".ts",
        "html": ".html", "css": ".css",
        "java": ".java", "cpp": ".cpp", "c": ".c",
        "bash": ".sh", "shell": ".sh", "powershell": ".ps1",
        "sql": ".sql", "json": ".json", "rust": ".rs", "go": ".go",
        "excel": ".xlsx", "xlsx": ".xlsx",
    }
    if output_path:
        p = Path(output_path)
        return validate_not_private(p if p.is_absolute() else DESKTOP / p)
    ext = ext_map.get((language or "python").lower(), ".py")
    return validate_not_private(DESKTOP / f"jarvis_code{ext}")


def _read_file(file_path: str) -> tuple[str, str]:
    if not file_path:
        return "", "No file path provided."
    try:
        p = validate_not_private(Path(file_path))
    except PermissionError as e:
        return "", f"Access denied: {e}"
    if not p.exists():
        return "", f"File not found: {file_path}"
    if p.suffix.casefold() == ".xlsx":
        return "", (
            "Excel workbooks cannot be edited as source text. Use the spreadsheet "
            "writer or file_controller with complete CSV/JSON workbook content."
        )
    try:
        return p.read_text(encoding="utf-8"), ""
    except Exception as e:
        return "", f"Could not read file: {e}"


def _save_file(path: Path, content: str, test_path: str = "") -> str:
    try:
        path = validate_not_private(path)
        if path.suffix.casefold() == ".xlsx":
            backup = _backup_existing_file(path)
            try:
                saved_path = write_xlsx_content(content, path)
            except Exception:
                if backup is not None:
                    _restore_backup(backup, path)
                raise
            return (
                f"Saved validated XLSX workbook to: {saved_path}"
                + (f" (backup: {backup})" if backup else "")
            )
        if path.suffix.casefold() == ".py":
            return _guarded_content_edit(path, content, test_path=test_path)
        root, relative, verification_root = _engineering_location(path)
        backup = _backup_existing_file(path)
        try:
            result = apply_verified_changes(
                root,
                {relative: content},
                expected_new={relative} if not path.exists() else set(),
                verification_root=verification_root,
            )
        except Exception:
            if backup is not None and (
                not path.is_file() or path.read_bytes() != backup.read_bytes()
            ):
                _restore_backup(backup, path)
            raise
        if result.get("status") != "verified":
            if backup is not None and (
                not path.is_file() or path.read_bytes() != backup.read_bytes()
            ):
                _restore_backup(backup, path)
            return outcome.failed(
                "code_helper",
                f"file write verification failed: {json.dumps(result, ensure_ascii=False, default=str)[:4000]}",
                operation="edit",
                path=path,
                backup=backup,
                verified=False,
            )
        return outcome.done(
            "code_helper",
            operation="edit",
            path=path,
            backup=backup or "not_required",
            verification=json.dumps(result.get("verification", {}), ensure_ascii=False, default=str)[:4000],
        )
    except Exception as e:
        return f"Could not save: {e}"


def _preview(code: str, lines: int = 10) -> str:
    all_lines = code.splitlines()
    preview   = "\n".join(all_lines[:lines])
    suffix    = f"\n... ({len(all_lines) - lines} more lines)" if len(all_lines) > lines else ""
    return preview + suffix


def _has_error(output: str) -> bool:
    error_signals = ["error", "exception", "traceback", "syntaxerror",
                     "nameerror", "typeerror", "stderr", "failed", "crash"]
    return any(s in output.lower() for s in error_signals)


def _take_screenshot() -> Path | None:
    try:
        import pyautogui
        screenshot_path = validate_not_private(
            Path.home() / "Desktop" / f"jarvis_debug_{int(time.time())}.png"
        )
        screenshot = pyautogui.screenshot()
        screenshot.save(str(screenshot_path))
        print(f"[Code] 📸 Screenshot: {screenshot_path}")
        return screenshot_path
    except Exception as e:
        print(f"[Code] ⚠️ Screenshot failed: {e}")
        return None


_VALID_INTENTS = {
    "write", "edit", "explain", "run", "build", "screen_debug",
    "optimize", "fix", "architect",
}


def _detect_intent(description: str, file_path: str, code: str) -> str:
    """
    Language-independent intent detection — NO fixed keyword list.
    Whatever language the user speaks, the description is classified by
    Gemini. If the API is unreachable, it falls back to language-agnostic
    structural hints (does the file exist on disk, was code provided).
    """
    desc        = (description or "").strip()
    file_exists = bool(file_path) and Path(file_path).exists()

    if desc:
        try:
            ctx = []
            if file_path:
                ctx.append(f"a file path is provided (exists on disk: {file_exists})")
            if code:
                ctx.append("an inline code snippet is provided")
            prompt = (
                "Classify a coding assistant request into exactly ONE intent word.\n"
                "The request may be written in ANY language.\n\n"
                f"Request: {desc}\n"
                + (f"Context: {'; '.join(ctx)}\n" if ctx else "")
                + "\nIntents:\n"
                "  write        = create new code from scratch\n"
                "  edit         = modify an existing file\n"
                "  explain      = describe what given code/file does\n"
                "  run          = execute an existing file\n"
                "  build        = write code, run it, and iterate until it works\n"
                "  fix         = repair an existing code file\n"
                "  architect   = plan and implement a multi-file feature\n"
                "  screen_debug = analyze an error currently visible on the user's screen\n"
                "  optimize     = refactor / clean up / speed up existing code\n\n"
                "Reply with ONLY the intent word, nothing else."
            )
            ans = _get_gemini().generate_content(prompt).text.strip().lower()
            ans = ans.strip("`'\". \n")
            if ans in _VALID_INTENTS:
                return ans
        except Exception as e:
            print(f"[Code] Intent classification failed ({e}) — structural fallback")

    # Structural fallback — not tied to any language
    if file_exists:
        return "edit" if desc else "explain"
    if code:
        return "explain"
    return "write"

def _write(description: str, language: str, output_path: str, player=None) -> tuple[str, Path]:
    lang  = language or "python"
    path = _resolve_save_path(output_path, lang)
    model = _get_gemini()

    if path.suffix.casefold() == ".xlsx":
        prompt = f"""Create an Excel workbook for the request below.
Return only CSV rows or a JSON array of objects/arrays. Do not return code,
markdown fences, or explanatory prose. Include a header row when appropriate.

Request: {description}

Workbook data:"""
    else:
        prompt = f"""You are an expert {lang} developer.
Write clean, working, well-commented {lang} code for the description below.

Rules:
- Output ONLY the code. No explanation, no markdown, no backticks.
- Add helpful inline comments.
- Handle errors and edge cases properly.
- Use modern best practices.

Description: {description}

Code:"""

    response = model.generate_content(prompt)
    code     = _clean_code(response.text)
    status = _save_file(path, code)
    if status.startswith("Could not save:"):
        raise OSError(status)
    return code, path


def _fix_code(code: str, error_output: str, description: str) -> str:
    model  = _get_gemini()
    prompt = f"""You are an expert debugger.
The code below failed with the following error. Fix it.
Return ONLY the corrected code — no explanation, no markdown, no backticks.

Original goal: {description}

Error:
{error_output[:2000]}

Broken code:
{code}

Fixed code:"""

    response = model.generate_content(prompt)
    return _clean_code(response.text)


def _run_file(path: Path, args: list, timeout: int) -> str:
    path = validate_not_private(path)
    validate_not_private(path.parent)
    interpreters = {
        ".py":  [sys.executable],
        ".js":  ["node"],
        ".ts":  ["ts-node"],
        ".sh":  ["bash"],
        ".ps1": ["powershell", "-File"],
        ".rb":  ["ruby"],
        ".php": ["php"],
    }
    interp = interpreters.get(path.suffix.lower())
    if not interp:
        return f"No interpreter for {path.suffix}."

    try:
        validate_command_not_private([*interp, str(path), *(args or [])])
        validate_command_not_private(path.read_text(encoding="utf-8", errors="ignore"))
        result = subprocess.run(
            interp + [str(path)] + (args or []),
            capture_output=True, text=True,
            encoding="utf-8", errors="replace",
            timeout=timeout, cwd=str(path.parent), check=False
        )
        output = result.stdout.strip()
        error  = result.stderr.strip()
        parts  = []
        if output: parts.append(f"Output:\n{output}")
        if error:  parts.append(f"Stderr:\n{error}")
        return "\n\n".join(parts) if parts else "Executed with no output."

    except subprocess.TimeoutExpired:
        return f"Timed out after {timeout}s."
    except FileNotFoundError:
        return f"Interpreter not found: {interp[0]}."
    except Exception as e:
        return f"Execution error: {e}"


def _build(description, language, output_path, args, timeout, speak=None, player=None) -> str:
    if not description:
        return "Please describe what you want me to build, sir."

    lang = language or "python"
    if _resolve_save_path(output_path, lang).suffix.casefold() == ".xlsx":
        return (
            "The build action creates executable source code and cannot target "
            "an XLSX workbook. Use the write action with tabular data instead."
        )

    path = _resolve_save_path(output_path, lang)
    if player:
        player.write_log("[Code] Build started; verifying generated code...")
    try:
        root, relative, verification_root = _engineering_location(path)

        def execute_candidate(check_root: Path, changed_files: list[str]) -> dict:
            target = Path(changed_files[0])
            if not target.is_absolute():
                target = check_root / target
            if target.suffix.casefold() != ".py":
                return {
                    "passed": False,
                    "returncode": None,
                    "error": "Verified build execution currently requires a Python target.",
                }
            return run_python_file(target, args or [], timeout=timeout)

        result = engineer_file(
            root,
            relative,
            description,
            _generate_engineering_text,
            mode="build",
            language=lang,
            create=True,
            verification_root=verification_root,
            post_check=execute_candidate,
            timeout=max(1, int(timeout)),
        )
        if speak:
            speak(f"Code build completed with status {result['status']}.")
        return _format_engineering_result(result)
    except Exception as exc:
        message = f"Code build failed: {type(exc).__name__}: {exc}"
        if speak:
            speak(message)
        return message


def _generate_engineering_text(prompt: str) -> str:
    return _get_gemini().generate_content(prompt).text


def _engineering_location(target: str | Path) -> tuple[Path, str, Path]:
    path = validate_not_private(Path(target).expanduser().resolve())
    project_root = validate_not_private(BASE_DIR.resolve())
    try:
        common = Path(os.path.commonpath((str(path), str(project_root))))
    except ValueError:
        common = Path()
    if os.path.normcase(str(common)) == os.path.normcase(str(project_root)):
        return project_root, path.relative_to(project_root).as_posix(), project_root
    return path.parent, path.name, project_root


def _format_engineering_result(result: dict) -> str:
    telemetry = {
        key: result.get(key)
        for key in (
            "status",
            "files_changed",
            "files_staged",
            "snapshot_id",
            "ruff",
            "pytest",
            "verification",
            "staged_path",
        )
        if key in result
    }
    if result.get("diff"):
        telemetry["diff"] = result["diff"][:20000]
    return json.dumps(telemetry, ensure_ascii=False, indent=2, default=str)


def _engineer_one_file(
    target: str | Path,
    instruction: str,
    *,
    mode: str,
    language: str = "python",
    create: bool = False,
    initial_content: str | None = None,
    post_check=None,
    timeout: int = 300,
) -> str:
    root, relative, verification_root = _engineering_location(target)
    result = engineer_file(
        root,
        relative,
        instruction,
        _generate_engineering_text,
        mode=mode,
        language=language,
        create=create,
        initial_content=initial_content,
        post_check=post_check,
        verification_root=verification_root,
        timeout=timeout,
    )
    return _format_engineering_result(result)


def _relative_project_path(path: Path) -> str | None:
    path = validate_not_private(path).resolve()
    root = validate_not_private(BASE_DIR).resolve()
    try:
        if os.path.normcase(os.path.commonpath((str(path), str(root)))) != os.path.normcase(str(root)):
            return None
    except ValueError:
        return None
    return path.relative_to(root).as_posix().casefold()


def _is_core_runtime_file(path: Path) -> bool:
    if _relative_project_path(path) in CORE_RUNTIME_FILES:
        return True
    root = os.path.abspath(BASE_DIR)
    lexical_path = os.path.abspath(Path(path).expanduser())
    try:
        if os.path.normcase(os.path.commonpath((lexical_path, root))) != os.path.normcase(root):
            return False
    except ValueError:
        return False
    return Path(lexical_path).relative_to(root).as_posix().casefold() in CORE_RUNTIME_FILES


def _backup_existing_file(path: Path) -> Path | None:
    path = validate_not_private(path).resolve()
    if not path.is_file():
        return None
    backup_root = validate_not_private(BASE_DIR / ".jarvis_backups")
    project_root = validate_not_private(BASE_DIR)
    try:
        if os.path.normcase(os.path.commonpath((str(backup_root), str(project_root)))) != os.path.normcase(str(project_root)):
            raise PermissionError("backup directory resolves outside the project root")
    except ValueError as exc:
        raise PermissionError("backup directory resolves outside the project root") from exc
    backup_root.mkdir(parents=True, exist_ok=True)
    identity = hashlib.sha256(
        str(path).casefold().encode("utf-8")
    ).hexdigest()
    timestamp = time.strftime("%Y%m%dT%H%M%S", time.gmtime())
    timestamp += f"{time.time_ns() % 1_000_000_000:09d}Z"
    backup = backup_root / f"{identity}__{timestamp}.bak"
    shutil.copy2(path, backup)
    backups = sorted(
        backup_root.glob(f"{identity}__*.bak"),
        key=lambda item: item.name,
        reverse=True,
    )
    for stale in backups[MAX_BACKUPS_PER_FILE:]:
        stale.unlink()
    return backup


def _restore_backup(backup: Path, target: Path) -> None:
    target = validate_not_private(target).resolve()
    temporary = target.with_name(f".{target.name}.{time.time_ns()}.restore")
    try:
        shutil.copy2(backup, temporary)
        os.replace(temporary, target)
    finally:
        if temporary.exists():
            temporary.unlink()


def _resolve_test_path(target: Path, requested: str, check_root: Path) -> Path | None:
    root = validate_not_private(BASE_DIR).resolve()
    if requested:
        candidate = Path(requested)
        candidate = validate_not_private(
            candidate if candidate.is_absolute() else root / candidate
        )
        try:
            if os.path.normcase(os.path.commonpath((str(candidate), str(root)))) != os.path.normcase(str(root)):
                raise ValueError("test_path must stay inside the project root")
        except ValueError as exc:
            raise ValueError("test_path must stay inside the project root") from exc
        if not candidate.exists():
            raise FileNotFoundError(f"requested test_path does not exist: {requested}")
        relative = candidate.relative_to(root)
    else:
        candidates = []
        if target.name.startswith("test_") and target.suffix.casefold() == ".py":
            candidates.append(target)
        candidates.extend((
            root / "tests" / f"test_{target.stem}.py",
            target.parent / f"test_{target.stem}.py",
        ))
        candidate = next((item for item in candidates if item.is_file()), None)
        if candidate is None:
            return None
        relative = candidate.resolve().relative_to(root)

    checked = validate_not_private(check_root / relative).resolve()
    if not checked.exists():
        raise FileNotFoundError(f"targeted test is unavailable in verification workspace: {relative}")
    return checked


def _python_edit_post_check(test_path: str, target: Path):
    def run(check_root: Path, changed_files: list[str]) -> dict:
        changed = Path(changed_files[0])
        candidate = validate_not_private(
            changed if changed.is_absolute() else check_root / changed
        ).resolve()
        if candidate.suffix.casefold() != ".py":
            return {"passed": True, "py_compile": "not_applicable", "pytest": "not_applicable"}
        try:
            compile_result = subprocess.run(
                [sys.executable, "-m", "py_compile", str(candidate)],
                cwd=str(check_root),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=EDIT_CHECK_TIMEOUT_SECONDS,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            return {
                "passed": False,
                "py_compile": {
                    "error": f"{type(exc).__name__}: {exc}",
                },
                "pytest": "not_run",
            }
        compile_output = (compile_result.stderr or compile_result.stdout).strip()
        compile_status = {
            "returncode": compile_result.returncode,
            "output": compile_output[:2000],
        }
        if compile_result.returncode != 0:
            return {
                "passed": False,
                "py_compile": compile_status,
                "pytest": "not_run",
            }
        try:
            test_candidate = _resolve_test_path(target, test_path, check_root)
        except (OSError, ValueError) as exc:
            return {
                "passed": False,
                "py_compile": compile_status,
                "pytest": {"error": f"{type(exc).__name__}: {exc}"},
            }
        if test_candidate is None:
            return {
                "passed": True,
                "py_compile": compile_status,
                "pytest": "no_matching_test_found",
            }
        try:
            validate_command_not_private([
                sys.executable, "-m", "pytest", "-q", str(test_candidate),
            ])
            test_result = subprocess.run(
                [sys.executable, "-m", "pytest", "-q", str(test_candidate)],
                cwd=str(check_root),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=EDIT_CHECK_TIMEOUT_SECONDS,
                check=False,
            )
            test_status = {
                "returncode": test_result.returncode,
                "output": (test_result.stdout + "\n" + test_result.stderr).strip()[-4000:],
                "path": str(test_candidate),
            }
            return {
                "passed": test_result.returncode == 0,
                "py_compile": compile_status,
                "pytest": test_status,
            }
        except (OSError, subprocess.TimeoutExpired) as exc:
            return {
                "passed": False,
                "py_compile": compile_status,
                "pytest": {"error": f"{type(exc).__name__}: {exc}"},
            }

    return run


def _apply_single_candidate(
    target: Path,
    instruction: str,
    *,
    mode: str,
    language: str,
    create: bool,
    initial_content: str | None,
    post_check,
) -> dict:
    root, relative, verification_root = _engineering_location(target)
    if target.suffix.casefold() == ".xlsx":
        raise ValueError("Code engineering does not edit XLSX workbooks.")
    if create and target.exists():
        raise FileExistsError(f"New-file creation refuses to overwrite: {relative}")
    if not create and not target.is_file():
        raise FileNotFoundError(f"Edit target does not exist: {relative}")
    original = (initial_content or "") if create else target.read_text(encoding="utf-8")
    if len(original.encode("utf-8")) > 1_000_000:
        raise ValueError(f"Edit target exceeds the 1 MB engineering limit: {relative}")
    prompt = (
        f"You are a careful {language} software engineer. {mode.capitalize()} the "
        "requested source file. Return only the complete updated file contents, "
        "without markdown fences or explanation. Preserve unrelated behavior and "
        "make the smallest coherent change.\n\n"
        f"File: {relative}\nTask: {instruction}\n\n"
        f"Current file:\n{original}\n\nUpdated file:"
    )
    candidate = _clean_code(_generate_engineering_text(prompt))
    if candidate and not candidate.endswith("\n"):
        candidate += "\n"
    return apply_verified_changes(
        root,
        {relative: candidate},
        expected_new={relative} if create else set(),
        verification_root=verification_root,
        post_check=post_check,
        timeout=EDIT_CHECK_TIMEOUT_SECONDS,
    )


def _run_guarded_edit(
    target: Path,
    operation: str,
    callback,
) -> str:
    if not _is_core_runtime_file(target):
        return callback()
    return confirm.request(
        key=f"code-helper-{operation}",
        title=f"Modify core runtime file: {target.name}",
        detail=(
            f"JARVIS is requesting permission to {operation} "
            f"{_relative_project_path(target)}. No file will be changed unless "
            "you approve this request on the HUD."
        ),
        run=callback,
    )


def _guarded_engineering_edit(
    target: str | Path,
    instruction: str,
    *,
    mode: str,
    language: str = "python",
    create: bool = False,
    initial_content: str | None = None,
    test_path: str = "",
) -> str:
    path = validate_not_private(Path(target).expanduser().resolve())

    def perform() -> str:
        backup = _backup_existing_file(path)
        try:
            result = _apply_single_candidate(
                path,
                instruction,
                mode=mode,
                language=language,
                create=create,
                initial_content=initial_content,
                post_check=(
                    _python_edit_post_check(test_path, path)
                    if path.suffix.casefold() == ".py"
                    else None
                ),
            )
            verification = result.get("verification", {})
            status = result.get("status")
            if status == "staged_for_approval":
                if verification.get("passed") is not True:
                    raise RuntimeError(
                        f"staged verification failed: "
                        f"{json.dumps(verification, ensure_ascii=False, default=str)[:4000]}"
                    )
                return outcome.unverified(
                    "code_helper",
                    "the verified change is staged for the existing approval workflow; the live file has not been modified",
                    operation=mode,
                    path=path,
                    backup=backup or "not_required",
                    verification=json.dumps(verification, ensure_ascii=False, default=str)[:4000],
                )
            if status != "verified":
                raise RuntimeError(
                    f"verification status={status}: "
                    f"{json.dumps(verification, ensure_ascii=False, default=str)[:4000]}"
                )
            return outcome.done(
                "code_helper",
                operation=mode,
                path=path,
                backup=backup or "not_required",
                verification=json.dumps(verification, ensure_ascii=False, default=str)[:4000],
            )
        except Exception as exc:
            rollback_error = None
            if backup is not None:
                try:
                    if not path.is_file() or path.read_bytes() != backup.read_bytes():
                        _restore_backup(backup, path)
                except OSError as rollback_exc:
                    rollback_error = (
                        f"; backup restore failed ({type(rollback_exc).__name__}: "
                        f"{rollback_exc})"
                    )
            reason = f"{type(exc).__name__}: {exc}{rollback_error or ''}"
            return outcome.failed(
                "code_helper",
                reason,
                operation=mode,
                path=path,
                backup=backup,
                verified=False,
            )

    return _run_guarded_edit(path, mode, perform)


def _guarded_content_edit(
    target: Path,
    content: str,
    *,
    test_path: str = "",
) -> str:
    path = validate_not_private(target.expanduser().resolve())

    def perform() -> str:
        backup = _backup_existing_file(path)
        try:
            root, relative, verification_root = _engineering_location(path)
            result = apply_verified_changes(
                root,
                {relative: content},
                expected_new={relative} if not path.exists() else set(),
                verification_root=verification_root,
                post_check=(
                    _python_edit_post_check(test_path, path)
                    if path.suffix.casefold() == ".py"
                    else None
                ),
                timeout=EDIT_CHECK_TIMEOUT_SECONDS,
            )
            if result.get("status") == "staged_for_approval":
                if result.get("verification", {}).get("passed") is not True:
                    raise RuntimeError(
                        f"staged verification failed: "
                        f"{json.dumps(result.get('verification', {}), ensure_ascii=False, default=str)[:4000]}"
                    )
                return outcome.unverified(
                    "code_helper",
                    "the verified change is staged for the existing approval workflow; the live file has not been modified",
                    operation="edit",
                    path=path,
                    backup=backup or "not_required",
                    verification=json.dumps(result.get("verification", {}), ensure_ascii=False, default=str)[:4000],
                )
            if result.get("status") != "verified":
                raise RuntimeError(
                    f"verification status={result.get('status')}: "
                    f"{json.dumps(result.get('verification', {}), ensure_ascii=False, default=str)[:4000]}"
                )
            return outcome.done(
                "code_helper",
                operation="edit",
                path=path,
                backup=backup or "not_required",
                verification=json.dumps(result.get("verification", {}), ensure_ascii=False, default=str)[:4000],
            )
        except Exception as exc:
            rollback_error = None
            if backup is not None:
                try:
                    if not path.is_file() or path.read_bytes() != backup.read_bytes():
                        _restore_backup(backup, path)
                except OSError as rollback_exc:
                    rollback_error = (
                        f"; backup restore failed ({type(rollback_exc).__name__}: "
                        f"{rollback_exc})"
                    )
            return outcome.failed(
                "code_helper",
                f"{type(exc).__name__}: {exc}{rollback_error or ''}",
                operation="edit",
                path=path,
                backup=backup,
                verified=False,
            )

    return _run_guarded_edit(path, "edit", perform)


def _guarded_architect_edit(
    description: str,
    *,
    test_path: str = "",
) -> str:
    def perform() -> str:
        backups: dict[Path, Path] = {}
        created: set[Path] = set()
        root = validate_not_private(BASE_DIR).resolve()

        def generate(prompt: str) -> str:
            response = _generate_engineering_text(prompt)
            for relative in _parse_files(response):
                target = validate_not_private(root / relative).resolve()
                try:
                    if os.path.normcase(os.path.commonpath((str(target), str(root)))) != os.path.normcase(str(root)):
                        raise PermissionError("architect target resolves outside the project root")
                except ValueError as exc:
                    raise PermissionError("architect target resolves outside the project root") from exc
                if target.is_file() and target not in backups:
                    backup = _backup_existing_file(target)
                    if backup is not None:
                        backups[target] = backup
                elif not target.exists():
                    created.add(target)
            return response

        try:
            result = architect_feature(
                description,
                root,
                generate,
                timeout=EDIT_CHECK_TIMEOUT_SECONDS,
            )
            status = result.get("status")
            verification = result.get("verification", {})
            if status == "staged_for_approval":
                if verification.get("passed") is not True:
                    raise RuntimeError(
                        f"staged verification failed: "
                        f"{json.dumps(verification, ensure_ascii=False, default=str)[:4000]}"
                    )
                return outcome.unverified(
                    "code_helper",
                    "the verified multi-file change is staged for the existing approval workflow",
                    operation="architect",
                    backup=";".join(str(item) for item in backups.values()) or "not_required",
                    verification=json.dumps(verification, ensure_ascii=False, default=str)[:4000],
                )
            if status != "verified":
                raise RuntimeError(
                    f"verification status={status}: "
                    f"{json.dumps(verification, ensure_ascii=False, default=str)[:4000]}"
                )

            post_checks = {}
            for relative in result.get("files_changed", []):
                target = validate_not_private(root / relative).resolve()
                if target.suffix.casefold() == ".py":
                    check = _python_edit_post_check(test_path, target)(
                        root,
                        [relative],
                    )
                    post_checks[relative] = check
                    if check.get("passed") is not True:
                        raise RuntimeError(
                            f"post-write verification failed for {relative}: "
                            f"{json.dumps(check, ensure_ascii=False, default=str)[:4000]}"
                        )
            return outcome.done(
                "code_helper",
                operation="architect",
                files_changed=",".join(result.get("files_changed", [])),
                backup=";".join(str(item) for item in backups.values()) or "not_required",
                verification=json.dumps(
                    {"transaction": verification, "post_checks": post_checks},
                    ensure_ascii=False,
                    default=str,
                )[:4000],
            )
        except Exception as exc:
            rollback_error = None
            try:
                for target, backup in backups.items():
                    if not target.is_file() or target.read_bytes() != backup.read_bytes():
                        _restore_backup(backup, target)
                for target in created:
                    if target.is_file():
                        target.unlink()
            except OSError as rollback_exc:
                rollback_error = (
                    f"; backup restore failed ({type(rollback_exc).__name__}: "
                    f"{rollback_exc})"
                )
            return outcome.failed(
                "code_helper",
                f"{type(exc).__name__}: {exc}{rollback_error or ''}",
                operation="architect",
                backup=";".join(str(item) for item in backups.values()) or None,
                verified=False,
            )

    return confirm.request(
        key="code-helper-architect",
        title="Confirm multi-file project edit",
        detail=(
            "JARVIS is requesting approval for an architect-mode repository edit. "
            "The planned files will be backed up and verified; no change starts "
            "unless you approve this request on the HUD."
        ),
        run=perform,
    )


def _write_action(description, language, output_path, player) -> str:
    if not description:
        return "Please describe what you want me to write, sir."
    if player:
        player.write_log("[Code] Writing code...")
    try:
        path = _resolve_save_path(output_path, language or "python")
        if path.suffix.casefold() == ".xlsx":
            _code, saved = _write(description, language, output_path, player)
            return f"Workbook created and validated. Saved to: {saved}"
        return _engineer_one_file(
            path,
            description,
            mode="write",
            language=language or "python",
            create=True,
        )
    except Exception as exc:
        return f"Could not generate code: {type(exc).__name__}: {exc}"


def _edit_action(file_path, instruction, player, test_path="") -> str:
    if not file_path:
        return "Please provide a file path to edit, sir."
    if not instruction:
        return "Please describe what change to make, sir."

    if player:
        player.write_log("[Code] Editing and verifying file...")
    try:
        return _guarded_engineering_edit(
            file_path,
            instruction,
            mode="edit",
            test_path=test_path,
        )
    except Exception as exc:
        return f"Could not edit code: {type(exc).__name__}: {exc}"


def _explain_action(file_path, code, player) -> str:
    if file_path and not code:
        code, err = _read_file(file_path)
        if err:
            return err
    if not code:
        return "Please provide code or a file path to explain, sir."

    if player:
        player.write_log("[Code] Analyzing code...")

    model  = _get_gemini()
    prompt = f"""Explain what this code does in simple, clear language.
Focus on: what it does, how it works, and any important details.
Be concise — 3 to 6 sentences maximum.

Code:
{code[:4000]}

Explanation:"""

    try:
        response = model.generate_content(prompt)
        return response.text.strip()
    except Exception as e:
        return f"Could not explain code: {e}"


def _run_action(file_path, args, timeout, player) -> str:
    if not file_path:
        return "Please provide a file path to run, sir."
    p = validate_not_private(Path(file_path))
    if not p.exists():
        return f"File not found: {file_path}"
    if player:
        player.write_log(f"[Code] Running {p.name}...")
    return _run_file(p, args, timeout)


def _optimize_action(file_path, code, language, output_path, player, test_path="") -> str:
    if not file_path and not code:
        return "Please provide code or a file path to optimize, sir."

    if player:
        player.write_log("[Code] Optimizing and verifying code...")
    target = file_path or _resolve_save_path(output_path, language or "python")
    try:
        return _guarded_engineering_edit(
            target,
            "Optimize for correctness, readability, and performance.",
            mode="optimize",
            language=language or "python",
            create=not bool(file_path),
            initial_content=code if not file_path else None,
            test_path=test_path,
        )
    except Exception as exc:
        return f"Could not optimize code: {type(exc).__name__}: {exc}"


def _screen_debug_action(description, file_path, player, speak=None, test_path="") -> str:

    if player:
        player.write_log("[Code] Taking screenshot for analysis...")

    print("[Code] 📸 Capturing screen for debug...")


    screenshot_path = _take_screenshot()
    if not screenshot_path:
        return "Could not take screenshot, sir. Please make sure PyAutoGUI is installed."


    file_content = ""
    if file_path:
        file_content, err = _read_file(file_path)
        if err:
            print(f"[Code] ⚠️ Could not read file: {err}")

    try:
        from google.genai import types

        image_bytes  = screenshot_path.read_bytes()
        user_question = description or "What error or problem do you see on the screen? How can it be fixed?"

        context = ""
        if file_content:
            context = f"\n\nAdditionally, here is the related file content:\n```\n{file_content[:4000]}\n```"

        analysis_prompt = f"""You are an expert programmer and debugger analyzing a screenshot.

User's question: {user_question}{context}

Please:
1. Identify any errors, exceptions, or problems visible on the screen
2. Explain what is causing the problem in simple terms
3. Provide a concrete fix or solution
4. If there's code visible, show the corrected version

Be specific and actionable. If you see an error message, quote it exactly."""

        contents = [
            types.Part.from_bytes(data=image_bytes, mime_type="image/png"),
            analysis_prompt,
        ]

        response = gemini.call(contents, tier=gemini.SMART, timeout_ms=45_000)
        if response is None:
            return "Sir, I couldn't reach Gemini to analyse that screenshot."

        analysis = (response.text or "").strip()
        print("[Code] ✅ Screen analysis complete")

        try:
            screenshot_path.unlink()
        except OSError as cleanup_error:
            print(f"[Code] Screenshot cleanup failed: {cleanup_error}")

        if file_path and file_content:

            code_match = re.search(r"```[a-zA-Z]*\n(.*?)```", analysis, re.DOTALL)
            if code_match:
                fixed_code = code_match.group(1).strip()
                save_path  = Path(file_path)
                save_result = _save_file(
                    save_path,
                    fixed_code,
                    test_path=test_path,
                )
                analysis += f"\n\nCode update result:\n{save_result}"
                print(f"[Code] Screen fix routed through code_engineer: {save_path}")

        return analysis

    except Exception as e:

        try:
            screenshot_path.unlink()
        except OSError as cleanup_error:
            print(f"[Code] Screenshot cleanup failed: {cleanup_error}")
        return f"Screen analysis failed: {e}"


def code_helper(
    parameters: dict,
    response=None,
    player=None,
    session_memory=None,
    speak=None
) -> str:
    """
    Called from main.py.

    parameters:
        action      : write | edit | explain | run | build | fix | architect | screen_debug | optimize | auto
        description : What the code should do / what change to make / what problem to analyze
        language    : Programming language (default: python)
        output_path : Where to save — user specifies full path or filename
        file_path   : Path to existing file (edit / explain / run / build / optimize)
        code        : Raw code string (explain/optimize without a file)
        args        : CLI argument list for run/build
        timeout     : Execution timeout in seconds (default: 30)
    """
    p           = parameters or {}
    action      = p.get("action", "auto").lower().strip()
    description = p.get("description", "").strip()
    language    = p.get("language", "python").strip()
    output_path = p.get("output_path", "").strip()
    file_path   = p.get("file_path", "").strip()
    test_path   = p.get("test_path", "").strip()
    try:
        validate_parameter_paths(p)
    except PermissionError as exc:
        return f"Access denied: {exc}"
    code        = p.get("code", "").strip()
    args        = p.get("args", [])
    timeout     = int(p.get("timeout", 30))

    if action == "auto":
        action = _detect_intent(description, file_path, code)
        print(f"[Code] 🤖 Auto-detected: {action}")

    if action == "write":
        return _write_action(description, language, output_path, player)

    elif action == "edit":
        return _edit_action(
            file_path,
            description or p.get("instruction", ""),
            player,
            test_path=test_path,
        )

    elif action == "explain":
        return _explain_action(file_path, code, player)

    elif action == "run":
        return _run_action(file_path, args, timeout, player)

    elif action == "build":
        return _build(description, language, output_path, args, timeout, speak, player)

    elif action == "optimize":
        return _optimize_action(
            file_path,
            code,
            language,
            output_path,
            player,
            test_path=test_path,
        )

    elif action == "fix":
        if not file_path and not code:
            return "Please provide a file path or inline code to fix."
        target = file_path or _resolve_save_path(output_path, language or "python")
        try:
            return _guarded_engineering_edit(
                target,
                description or "Fix defects while preserving intended behavior.",
                mode="fix",
                language=language or "python",
                create=not bool(file_path),
                initial_content=code if not file_path else None,
                test_path=test_path,
            )
        except Exception as exc:
            return f"Could not fix code: {type(exc).__name__}: {exc}"

    elif action == "architect":
        if not description:
            return "Please describe the multi-file feature to architect."
        return _guarded_architect_edit(
            description,
            test_path=test_path,
        )

    elif action == "screen_debug":
        return _screen_debug_action(
            description,
            file_path,
            player,
            speak,
            test_path=test_path,
        )

    else:
        return (
            f"Unknown action: '{action}'. Use write, edit, explain, run, build, "
            "fix, architect, optimize, or screen_debug."
        )


# ── Tool declaration (auto-discovered by core/action_loader.py) ──────────────
TOOL = {
    "name": "code_helper",
    "description": (
        "Writes, edits, fixes, optimizes, explains, runs, builds, or architects "
        "code through the isolated code_engineer package. Python changes are "
        "verified transactionally, backed up under the root .jarvis_backups folder, "
        "py_compiled, and run against a matching test or optional test_path when "
        "available; failed verification restores the backup. Editing any listed "
        "core runtime file always requires explicit HUD confirmation. Protected "
        "runtime files remain staged for the existing approval workflow. "
        "For an existing "
        "SaaS micro-repo source file or test, use action='edit' with its exact "
        "file_path and an edit instruction; confirm the returned save path before "
        "claiming the file changed."
    ),
    "parameters": {
        "type": "OBJECT",
        "properties": {
            "action": {
                "type": "STRING",
                "description": (
                    "write | edit | fix | optimize | explain | run | build | "
                    "architect | screen_debug | auto (default: auto)"
                )
            },
            "description": {
                "type": "STRING",
                "description": "What the code should do or what change to make"
            },
            "language": {
                "type": "STRING",
                "description": "Programming language (default: python)"
            },
            "output_path": {
                "type": "STRING",
                "description": "Where to save the file"
            },
            "file_path": {
                "type": "STRING",
                "description": "Path to existing file for edit/explain/run/build"
            },
            "test_path": {
                "type": "STRING",
                "description": (
                    "Optional project-relative targeted pytest file or directory "
                    "to run after a Python edit; when omitted, a matching test file "
                    "is detected automatically."
                ),
            },
            "code": {
                "type": "STRING",
                "description": "Raw code string for explain"
            },
            "args": {
                "type": "STRING",
                "description": "CLI arguments for run/build"
            },
            "timeout": {
                "type": "INTEGER",
                "description": "Execution timeout in seconds (default: 30)"
            }
        },
        "required": [
            "action"
        ]
    },
    "handler": code_helper,
}

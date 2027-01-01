"""Persistent, approval-gated background execution for indexed repository CLIs."""

from __future__ import annotations

import json
import os
import re
import subprocess
import threading
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

from repo_commander.process_utils import process_identity, terminate_verified_process
from repo_commander.runner import build_cli_command
from repo_commander.sandbox import RepoSandbox, sandbox_for

_JOB_ID_RE = re.compile(r"^[0-9a-f]{32}$")
_SENSITIVE_ARG_RE = re.compile(
    r"(?i)(token|secret|password|api[-_]?key|authorization|credential)"
)
_PROCESSES: dict[str, subprocess.Popen] = {}
_LOCK = threading.RLock()
_LOG_TAIL_BYTES = 20_000


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _jobs_dir(sandbox: RepoSandbox) -> Path:
    directory = sandbox.resolve_output_path(".jobs")
    if directory.is_symlink():
        raise PermissionError("Job metadata directory cannot be a symbolic link.")
    directory.mkdir(parents=True, exist_ok=True)
    return directory


def _job_path(sandbox: RepoSandbox, job_id: str) -> Path:
    if not isinstance(job_id, str) or not _JOB_ID_RE.fullmatch(job_id):
        raise ValueError("job_id must be a valid repository job identifier.")
    path = _jobs_dir(sandbox) / f"{job_id}.json"
    if path.is_symlink():
        raise PermissionError("Job metadata cannot be a symbolic link.")
    return path


def _write_record(path: Path, record: dict[str, Any]) -> None:
    temporary = path.with_suffix(".json.tmp")
    if temporary.is_symlink():
        raise PermissionError("Job metadata temporary path cannot be a symbolic link.")
    temporary.write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")
    temporary.replace(path)


def _load_record(sandbox: RepoSandbox, job_id: str) -> tuple[Path, dict[str, Any]]:
    path = _job_path(sandbox, job_id)
    if not path.is_file():
        raise FileNotFoundError(f"Unknown job_id {job_id!r} for this repository.")
    record = json.loads(path.read_text(encoding="utf-8"))
    if record.get("job_id") != job_id or record.get("repo_name") != sandbox.name:
        raise ValueError("Job metadata does not match the requested repository job.")
    return path, record


def _redact_args(command: list[str]) -> list[str]:
    redacted = []
    redact_next = False
    for argument in command:
        if redact_next:
            redacted.append("[REDACTED]")
            redact_next = False
            continue
        if argument.startswith("-") and _SENSITIVE_ARG_RE.search(argument):
            if "=" in argument:
                redacted.append(f"{argument.split('=', 1)[0]}=[REDACTED]")
            else:
                redacted.append(argument)
                redact_next = True
        elif "=" in argument and _SENSITIVE_ARG_RE.search(argument.split("=", 1)[0]):
            redacted.append(f"{argument.split('=', 1)[0]}=[REDACTED]")
        else:
            redacted.append(argument[:2000])
    return redacted


def _pid_is_running(pid: int) -> bool:
    if pid < 1:
        return False
    try:
        os.kill(pid, 0)
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def _tail(path: str) -> str:
    try:
        with Path(path).open("rb") as stream:
            stream.seek(0, os.SEEK_END)
            size = stream.tell()
            stream.seek(max(0, size - _LOG_TAIL_BYTES))
            return stream.read(_LOG_TAIL_BYTES).decode("utf-8", errors="replace")
    except OSError:
        return ""


def _refresh(sandbox: RepoSandbox, path: Path, record: dict[str, Any]) -> dict[str, Any]:
    process = _PROCESSES.get(record["job_id"])
    if process is not None:
        return_code = process.poll()
        if return_code is not None:
            record["status"] = "stopped" if record.get("status") == "stopping" else (
                "completed" if return_code == 0 else "failed"
            )
            record["exit_status"] = return_code
            record["finished_at"] = record.get("finished_at") or _now()
            _PROCESSES.pop(record["job_id"], None)
            _write_record(path, record)
    elif record.get("status") in {"running", "stopping"}:
        pid = record.get("pid")
        identity = record.get("process_identity")
        if not isinstance(pid, int) or not _pid_is_running(pid):
            record["status"] = "stopped" if record["status"] == "stopping" else "completed"
            record["finished_at"] = record.get("finished_at") or _now()
            _write_record(path, record)
        elif identity and process_identity(pid) != identity:
            record["status"] = "unknown"
            record["diagnostic"] = "PID identity changed; refusing to manage an unrelated process."
            _write_record(path, record)
        else:
            record["status"] = "unknown"
            record["diagnostic"] = "Process exists but cannot be safely matched to this job."
            _write_record(path, record)
    record["stdout_tail"] = _tail(record["stdout_log"])
    record["stderr_tail"] = _tail(record["stderr_log"])
    record["output_directory"] = str(sandbox.output)
    record["artifact_paths"] = sorted(
        str(sandbox.resolve_output_path(relative))
        for relative in sandbox._output_files()
        if not relative.startswith(".jobs" + os.sep) and not relative.startswith(".jobs/")
    )
    return record


def start_job(
    repo_name: str,
    *,
    project_root: str | Path,
    kind: str,
    entrypoint: str,
    args: list[str] | None = None,
    confirmed: bool = False,
    use_cdp: bool = False,
    grace_wait: float = 1.5,
) -> dict[str, Any]:
    """Start an indexed CLI entrypoint without waiting for it to finish."""
    if (
        not isinstance(grace_wait, (int, float))
        or isinstance(grace_wait, bool)
        or not 0 <= grace_wait <= 30
    ):
        raise ValueError("grace_wait must be a number from 0 to 30 seconds.")
    sandbox, command = build_cli_command(
        repo_name,
        project_root=project_root,
        kind=kind,
        entrypoint=entrypoint,
        args=args,
    )
    from repo_commander.context_store import load_context

    context_text = load_context(sandbox)
    context_path = sandbox.source / ".jarvis" / "REPO_CONTEXT.md"
    if confirmed is not True:
        return {
            "status": "awaiting_confirmation",
            "confirmation_required": True,
            "message": "Starting background execution of external repository code requires explicit confirmation.",
            "repo_name": sandbox.name,
            "output_directory": str(sandbox.output),
            "repo_context": context_text,
            "context_path": str(context_path),
        }

    cdp_endpoint = None
    if use_cdp:
        from repo_commander.cdp_bridge import get_cdp_endpoint

        cdp_endpoint = get_cdp_endpoint(project_root)
    jobs = _jobs_dir(sandbox)
    job_id = uuid4().hex
    stdout_path = jobs / f"{job_id}.stdout.log"
    stderr_path = jobs / f"{job_id}.stderr.log"
    record = {
        "job_id": job_id,
        "repo_name": sandbox.name,
        "status": "starting",
        "command_args": _redact_args(command),
        "created_at": _now(),
        "started_at": None,
        "updated_at": _now(),
        "finished_at": None,
        "pid": None,
        "process_identity": None,
        "exit_status": None,
        "stdout_log": str(stdout_path),
        "stderr_log": str(stderr_path),
        "output_directory": str(sandbox.output),
        "cdp_requested": use_cdp is True,
        "context_path": str(context_path),
    }
    metadata_path = _job_path(sandbox, job_id)
    _write_record(metadata_path, record)

    flags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0) if os.name == "nt" else 0
    try:
        with stdout_path.open("xb") as stdout_stream, stderr_path.open("xb") as stderr_stream:
            process = subprocess.Popen(
                command,
                cwd=str(sandbox.output),
                env=sandbox.isolated_environment(cdp_endpoint=cdp_endpoint),
                stdin=subprocess.DEVNULL,
                stdout=stdout_stream,
                stderr=stderr_stream,
                shell=False,
                close_fds=True,
                creationflags=flags,
            )
    except OSError as exc:
        record.update({
            "status": "spawn_failed",
            "diagnostic": f"{type(exc).__name__}: {exc}",
            "finished_at": _now(),
            "updated_at": _now(),
        })
        _write_record(metadata_path, record)
        return record

    record.update({
        "status": "running",
        "pid": process.pid,
        "process_identity": process_identity(process.pid),
        "started_at": _now(),
        "updated_at": _now(),
    })
    with _LOCK:
        _PROCESSES[job_id] = process
        _write_record(metadata_path, record)
    deadline = time.monotonic() + grace_wait
    while True:
        result = _refresh(sandbox, metadata_path, record)
        if result["status"] != "running" or time.monotonic() >= deadline:
            result["repo_context"] = context_text
            return result
        time.sleep(min(0.15, max(0.0, deadline - time.monotonic())))


def job_status(repo_name: str, job_id: str, *, project_root: str | Path) -> dict[str, Any]:
    sandbox = sandbox_for(project_root, repo_name)
    sandbox.ensure_layout()
    with _LOCK:
        path, record = _load_record(sandbox, job_id)
        result = _refresh(sandbox, path, record)
    return result


def stop_job(repo_name: str, job_id: str, *, project_root: str | Path) -> dict[str, Any]:
    sandbox = sandbox_for(project_root, repo_name)
    sandbox.ensure_layout()
    with _LOCK:
        path, record = _load_record(sandbox, job_id)
        process = _PROCESSES.get(job_id)
        if process is not None and process.poll() is None:
            process.terminate()
            record["status"] = "stopping"
            record["updated_at"] = _now()
            _write_record(path, record)
            time.sleep(0.05)
            return _refresh(sandbox, path, record)

        pid = record.get("pid")
        identity = record.get("process_identity")
        if record.get("status") not in {"running", "stopping"}:
            return _refresh(sandbox, path, record)
        if not isinstance(pid, int) or not terminate_verified_process(pid, identity):
            record["status"] = "unknown"
            record["diagnostic"] = "Could not safely verify the persisted process identity; no process was stopped."
            record["updated_at"] = _now()
            _write_record(path, record)
            return _refresh(sandbox, path, record)
        record["status"] = "stopping"
        record["updated_at"] = _now()
        _write_record(path, record)
    return job_status(repo_name, job_id, project_root=project_root)


def list_jobs(repo_name: str, *, project_root: str | Path) -> list[dict[str, Any]]:
    sandbox = sandbox_for(project_root, repo_name)
    sandbox.ensure_layout()
    jobs = _jobs_dir(sandbox)
    results = []
    with _LOCK:
        for path in sorted(jobs.glob("*.json")):
            if path.is_symlink() or path.suffix.casefold() != ".json":
                raise PermissionError("Job metadata cannot be a symbolic link.")
            try:
                record = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, UnicodeError, json.JSONDecodeError):
                continue
            if not isinstance(record, dict):
                continue
            job_id = record.get("job_id")
            if not isinstance(job_id, str) or not _JOB_ID_RE.fullmatch(job_id):
                continue
            if record.get("repo_name") == sandbox.name:
                results.append(_refresh(sandbox, path, record))
    return results

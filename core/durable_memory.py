"""Bounded, JSON-only durable task memory.

Durable memory is deliberately separate from :mod:`working_memory`: loading it
never constructs runtime objects and never causes an action to be replayed.
Only compact, verified execution metadata is eligible for resume.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum
import json
import os
from pathlib import Path
import re
import tempfile
from typing import Any, Mapping

from core.security_guard import validate_not_private


SCHEMA_VERSION = 1
DEFAULT_MAX_TASKS = 20
DEFAULT_MAX_EVENTS = 80
DEFAULT_MAX_CHECKPOINTS = 8
DEFAULT_MAX_STRING = 500
DEFAULT_MAX_BYTES = 256 * 1024
_SECRET_KEY = re.compile(r"(?i)(api[_-]?key|access[_-]?token|password|secret|private[_-]?key|credential|authorization|cookie|session[_-]?token)")
_SECRET_VALUE = re.compile(r"(?i)(api[_-]?key|access[_-]?token|password|secret|private[_-]?key|authorization|cookie)\s*[:=]\s*[^\s,;]+")
_PATH = re.compile(r"(?i)(?:[a-z]:\\|/Users/|/home/|\\\\)[^\s\"']+")


class ResumeDecision(str, Enum):
    RESUME_SAFE = "RESUME_SAFE"
    REPLAN_REQUIRED = "REPLAN_REQUIRED"
    REJECTED = "REJECTED"
    NO_TASK = "NO_TASK"


@dataclass(frozen=True)
class DurableMemoryConfig:
    state_dir: Path
    max_tasks: int = DEFAULT_MAX_TASKS
    max_events: int = DEFAULT_MAX_EVENTS
    max_checkpoints: int = DEFAULT_MAX_CHECKPOINTS
    max_string: int = DEFAULT_MAX_STRING
    max_bytes: int = DEFAULT_MAX_BYTES

    def __post_init__(self) -> None:
        if not isinstance(self.state_dir, Path):
            object.__setattr__(self, "state_dir", Path(self.state_dir))
        object.__setattr__(
            self, "state_dir", validate_not_private(self.state_dir)
        )
        for name in ("max_tasks", "max_events", "max_checkpoints", "max_string", "max_bytes"):
            if not isinstance(getattr(self, name), int) or getattr(self, name) < 1:
                raise ValueError(f"{name} must be positive")


def default_state_dir() -> Path:
    override = os.environ.get("JARVIS_STATE_DIR")
    if override:
        candidate = Path(override).expanduser()
        if not candidate.is_absolute():
            candidate = (Path.cwd() / candidate).resolve(strict=False)
        return validate_not_private(candidate)
    if os.name == "nt":
        candidate = Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / "JARVIS"
    else:
        candidate = Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local" / "state")) / "jarvis"
    return validate_not_private(candidate)


def _text(value: Any, limit: int) -> str:
    if not isinstance(value, str):
        raise ValueError("durable memory accepts strings only")
    value = _SECRET_VALUE.sub("[REDACTED]", value)
    value = _PATH.sub("[PRIVATE_PATH_REDACTED]", value)
    return value[:limit]


def _sanitize(value: Any, *, max_string: int, depth: int = 0) -> Any:
    if depth > 8:
        raise ValueError("durable memory nesting limit exceeded")
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        return _text(value, max_string)
    if isinstance(value, Mapping):
        if len(value) > 64:
            raise ValueError("durable memory object is too large")
        result: dict[str, Any] = {}
        for key, item in value.items():
            if not isinstance(key, str):
                raise ValueError("durable memory keys must be strings")
            if _SECRET_KEY.search(key):
                continue
            result[_text(key, 100)] = _sanitize(item, max_string=max_string, depth=depth + 1)
        return result
    if isinstance(value, (list, tuple)):
        if len(value) > 100:
            raise ValueError("durable memory collection is too large")
        return [_sanitize(item, max_string=max_string, depth=depth + 1) for item in value]
    raise TypeError(f"unsafe durable memory value: {type(value).__name__}")


class DurableMemory:
    """A small append/replace JSON store with strict resume semantics."""

    filename = "memory-v1.json"

    def __init__(self, state_dir: str | os.PathLike[str] | None = None, *,
                 config: DurableMemoryConfig | None = None,
                 path: str | os.PathLike[str] | None = None) -> None:
        if config is not None and state_dir is not None:
            raise ValueError("provide config or state_dir, not both")
        state_dir_path = Path(state_dir) if state_dir is not None else default_state_dir()
        normalized_dir = self._normalize_state_dir(state_dir_path)
        self.config = config or DurableMemoryConfig(normalized_dir)
        self.path = Path(path) if path is not None else self.config.state_dir / self.filename
        self.path = self._normalize_state_path(self.path)
        self.path = validate_not_private(self.path)
        if "\x00" in str(self.config.state_dir) or "\x00" in str(self.path):
            raise ValueError("state path contains NUL")
        # Never silently place the default store in the source checkout.
        source = Path(__file__).resolve().parent
        try:
            self.config.state_dir.resolve().relative_to(source)
        except ValueError:
            pass
        except OSError:
            pass
        else:
            raise ValueError("state directory must not be the source tree")
        self.last_load_error: str | None = None

    @staticmethod
    def _normalize_state_dir(path: str | os.PathLike[str]) -> Path:
        candidate = Path(path).expanduser()
        if not candidate.is_absolute():
            candidate = (Path.cwd() / candidate).resolve(strict=False)
        candidate = validate_not_private(candidate)
        if any(part == ".." for part in candidate.parts):
            candidate = candidate.absolute()
        return candidate

    @staticmethod
    def _normalize_state_path(path: str | os.PathLike[str]) -> Path:
        candidate = Path(path).expanduser()
        if not candidate.is_absolute():
            candidate = (Path.cwd() / candidate).resolve(strict=False)
        return validate_not_private(candidate)

    def empty_state(self) -> dict[str, Any]:
        return {"schema_version": SCHEMA_VERSION, "updated_at": self._now(), "tasks": []}

    def load(self) -> dict[str, Any]:
        """Read and validate state without creating files, directories or objects."""
        self.last_load_error = None
        try:
            raw = self.path.read_bytes()
            if len(raw) > self.config.max_bytes:
                raise ValueError("state exceeds configured size")
            state = json.loads(raw.decode("utf-8"))
            if not isinstance(state, dict) or state.get("schema_version") != SCHEMA_VERSION:
                raise ValueError("unsupported schema version")
            safe = _sanitize(state, max_string=self.config.max_string)
            if not isinstance(safe.get("tasks"), list):
                raise ValueError("tasks must be a list")
            safe["tasks"] = [self._bound_task(item) for item in safe["tasks"][-self.config.max_tasks:]]
            return safe
        except FileNotFoundError:
            return self.empty_state()
        except (OSError, ValueError, TypeError, json.JSONDecodeError) as exc:
            self.last_load_error = str(exc)[:200]
            return self.empty_state()

    def save(self, state: Mapping[str, Any]) -> dict[str, Any]:
        if not isinstance(state, Mapping):
            raise TypeError("state must be a JSON mapping")
        raw = dict(state)
        if isinstance(raw.get("tasks"), list):
            raw["tasks"] = [self._bound_task(item) if isinstance(item, Mapping) else item
                            for item in raw["tasks"][-self.config.max_tasks:]]
        safe = _sanitize(raw, max_string=self.config.max_string)
        if safe.get("schema_version") != SCHEMA_VERSION:
            raise ValueError("unsupported schema version")
        tasks = safe.get("tasks", [])
        if not isinstance(tasks, list):
            raise ValueError("tasks must be a list")
        safe["tasks"] = [self._bound_task(item) for item in tasks[-self.config.max_tasks:]]
        safe["updated_at"] = self._now()
        encoded = json.dumps(safe, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode()
        if len(encoded) > self.config.max_bytes:
            raise ValueError("durable memory exceeds configured size")
        self.config.state_dir.mkdir(parents=True, exist_ok=True)
        fd, temp_name = tempfile.mkstemp(prefix=".memory-", suffix=".tmp", dir=str(self.config.state_dir))
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(encoded)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temp_name, self.path)
        finally:
            if os.path.exists(temp_name):
                os.unlink(temp_name)
        return safe

    def record_task(self, task: Mapping[str, Any], *, task_id: str | None = None) -> dict[str, Any]:
        if not isinstance(task, Mapping):
            raise TypeError("task must be a mapping")
        item = dict(task)
        if task_id is not None:
            item["task_id"] = task_id
        if not item.get("task_id"):
            raise ValueError("task_id is required")
        item.setdefault("updated_at", self._now())
        item.setdefault("schema_version", SCHEMA_VERSION)
        state = self.load()
        tasks = [old for old in state["tasks"] if old.get("task_id") != item["task_id"]]
        tasks.append(item)
        state["tasks"] = tasks[-self.config.max_tasks:]
        self.save(state)
        return self._bound_task(item)

    def save_task(self, task: Mapping[str, Any], *, task_id: str | None = None) -> dict[str, Any]:
        """Persist or replace a single task record."""
        return self.record_task(task, task_id=task_id)

    def load_task(self, task_id: str) -> dict[str, Any] | None:
        if not isinstance(task_id, str) or not task_id.strip():
            raise ValueError("task_id must be a non-empty string")
        for task in reversed(self.load().get("tasks", [])):
            if task.get("task_id") == task_id:
                return self._bound_task(task)
        return None

    def load_last_resumable_task(self) -> dict[str, Any] | None:
        for task in reversed(self.load().get("tasks", [])):
            if not task.get("task_id"):
                continue
            decision = self.resume_decision(task_id=str(task["task_id"]))
            if decision in {ResumeDecision.RESUME_SAFE, ResumeDecision.REPLAN_REQUIRED}:
                return self._bound_task(task)
        return None

    def recent_tasks(self, limit: int = 5) -> list[dict[str, Any]]:
        if not isinstance(limit, int) or limit < 1:
            raise ValueError("limit must be positive")
        return list(reversed(self.load().get("tasks", [])[-min(limit, self.config.max_tasks):]))

    list_recent_tasks = recent_tasks

    def save_checkpoint(self, task_id: str, checkpoint: Mapping[str, Any]) -> dict[str, Any]:
        if not isinstance(task_id, str) or not task_id.strip():
            raise ValueError("task_id must be a non-empty string")
        if not isinstance(checkpoint, Mapping):
            raise TypeError("checkpoint must be a mapping")
        state = self.load()
        tasks = list(state.get("tasks", []))
        updated = False
        checkpoint_record = dict(checkpoint)
        checkpoint_record["task_id"] = task_id
        checkpoint_record.setdefault("updated_at", self._now())
        for index, task in enumerate(tasks):
            if str(task.get("task_id")) != task_id:
                continue
            existing = list(task.get("checkpoints", []))
            existing.append(checkpoint_record)
            task["checkpoints"] = existing[-self.config.max_checkpoints:]
            task["last_checkpoint"] = checkpoint_record
            task["updated_at"] = self._now()
            tasks[index] = task
            updated = True
            break
        if not updated:
            raise ValueError(f"task not found: {task_id}")
        state["tasks"] = tasks[-self.config.max_tasks:]
        self.save(state)
        return checkpoint_record

    def load_checkpoints(self, task_id: str) -> list[dict[str, Any]]:
        if not isinstance(task_id, str) or not task_id.strip():
            raise ValueError("task_id must be a non-empty string")
        task = self.load_task(task_id)
        if task is None:
            return []
        checkpoints = task.get("checkpoints", [])
        if not isinstance(checkpoints, list):
            return []
        return [dict(item) for item in checkpoints]

    def resume_decision(self, *, task_id: str | None = None,
                        workspace_id: str | None = None,
                        environment_fingerprint: str | None = None,
                        session_id: str | None = None,
                        context_id: str | None = None,
                        plan_id: str | None = None) -> ResumeDecision:
        tasks = self.load().get("tasks", [])
        if not tasks:
            return ResumeDecision.NO_TASK
        task = next((t for t in reversed(tasks) if task_id is None or t.get("task_id") == task_id), None)
        if task is None:
            return ResumeDecision.NO_TASK
        if task.get("status") in {"completed", "cancelled"}:
            return ResumeDecision.REJECTED
        for key, expected in (("workspace_id", workspace_id), ("environment_fingerprint", environment_fingerprint),
                              ("session_id", session_id), ("context_id", context_id), ("plan_id", plan_id)):
            if expected is not None and task.get(key) not in (None, expected):
                return ResumeDecision.REPLAN_REQUIRED if key in {"environment_fingerprint", "workspace_id"} else ResumeDecision.REJECTED
        executed = set(task.get("executed_step_ids", []))
        verified = set(task.get("verified_step_ids", []))
        if not verified and executed:
            return ResumeDecision.REPLAN_REQUIRED
        if not task.get("task_id") or task.get("schema_version", SCHEMA_VERSION) != SCHEMA_VERSION:
            return ResumeDecision.REJECTED
        return ResumeDecision.RESUME_SAFE

    decide_resume = resume_decision

    def _bound_task(self, item: Any) -> dict[str, Any]:
        if not isinstance(item, dict):
            raise ValueError("each durable task must be an object")
        bounded = dict(item)
        for key in ("events", "checkpoints", "failures"):
            if isinstance(bounded.get(key), list):
                limit = self.config.max_events if key == "events" else self.config.max_checkpoints if key == "checkpoints" else self.config.max_events
                bounded[key] = bounded[key][-limit:]
        return bounded

    @staticmethod
    def _now() -> str:
        return datetime.now(timezone.utc).isoformat()


__all__ = ["DurableMemory", "DurableMemoryConfig", "ResumeDecision", "SCHEMA_VERSION", "default_state_dir"]

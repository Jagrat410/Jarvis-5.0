"""Optional subprocess bridge to the copied Jarvis MVP reasoning runtime."""

from __future__ import annotations

import atexit
import json
import logging
import os
import queue
import re
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any, Callable


_LOG = logging.getLogger(__name__)
_SEQUENCE_CUE = re.compile(
    r"\b(?:then|after that|next|finally|subsequently|secondly)\b",
    re.IGNORECASE,
)
_NUMBERED_STEP = re.compile(r"(?m)^\s*(?:step\s+)?\d+[.)]\s+\S", re.IGNORECASE)
_RUNNING_STATUSES = {"queued", "running", "in_progress", "processing", "working"}
_REAL_SESSION_FLAGS = (
    "JARVIS_ENABLE_REAL_SESSION",
    "JARVIS_ENABLE_REAL_COMPUTER_E2E",
    "JARVIS_ENABLE_REAL_EXTERNAL_E2E",
    "JARVIS_REAL_CONTROLLED",
)


def is_multistep_goal(text: str) -> bool:
    """Require explicit sequencing so ordinary commands never enter the bridge."""
    return bool(_SEQUENCE_CUE.search(text) or len(_NUMBERED_STEP.findall(text)) >= 2)


class AutonomousBridge:
    """Run JarvisBrain away from Jarvis 5.0's GUI and live audio threads."""

    def __init__(
        self,
        *,
        on_update: Callable[[str], None],
        mvp_root: Path | None = None,
    ) -> None:
        self._on_update = on_update
        self._mvp_root = mvp_root or Path(__file__).resolve().parents[1] / "jarvis-mvp"
        self._worker_path = Path(__file__).with_name("mvp_bridge_worker.py")
        self._lock = threading.Lock()
        self._write_lock = threading.Lock()
        self._active = False
        self._awaiting_response = False
        self._process: subprocess.Popen[str] | None = None
        self._messages: queue.Queue[dict[str, Any]] = queue.Queue()
        atexit.register(self.close)

    @property
    def awaiting_response(self) -> bool:
        with self._lock:
            return self._awaiting_response

    def submit(self, goal: str) -> bool:
        """Queue one explicitly multi-step goal; return immediately to the caller."""
        goal = goal.strip()
        if not self._mvp_root.is_dir() or not (self._mvp_root / "core" / "jarvis_brain.py").is_file():
            self._notify("SYS: Autonomous reasoning is unavailable: jarvis-mvp/core/jarvis_brain.py was not found.")
            return False

        with self._lock:
            if self._active:
                self._notify("SYS: An autonomous goal is already running; wait for its update before starting another.")
                return False
            was_awaiting_response = self._awaiting_response
            if not was_awaiting_response and not is_multistep_goal(goal):
                return False
            self._active = True
            self._awaiting_response = False

        threading.Thread(
            target=self._run_goal,
            args=(goal, was_awaiting_response),
            name="JarvisAutonomousGoal",
            daemon=True,
        ).start()
        return True

    def close(self) -> None:
        """Stop the isolated worker when Jarvis exits."""
        process = self._process
        if process is None or process.poll() is not None:
            return
        try:
            self._send({"command": "close"})
        except (BrokenPipeError, OSError, RuntimeError):
            _LOG.info("MVP reasoning worker was already unavailable during shutdown")
        try:
            process.wait(timeout=3)
        except subprocess.TimeoutExpired:
            _LOG.warning("MVP reasoning worker did not stop in time; terminating it")
            process.terminate()
            try:
                process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                _LOG.error("MVP reasoning worker did not exit after termination; killing it")
                process.kill()

    def _run_goal(self, goal: str, was_awaiting_response: bool) -> None:
        awaiting_response = was_awaiting_response
        try:
            self._ensure_worker()
            self._send({"command": "submit", "text": goal})
            update = self._receive_update()
            awaiting_response = bool(update.get("requires_user_response"))
            last_reported = self._report(update)

            while self._is_running(update):
                task_id = update.get("task_id")
                if not task_id:
                    break
                threading.Event().wait(1.0)
                self._send({"command": "poll", "task_id": task_id})
                update = self._receive_update()
                awaiting_response = bool(update.get("requires_user_response"))
                last_reported = self._report(update, last_reported)
        except Exception as exc:
            _LOG.exception("Autonomous goal failed")
            self._notify(f"SYS: Autonomous goal failed ({type(exc).__name__}): {exc}")
        finally:
            with self._lock:
                self._active = False
                self._awaiting_response = awaiting_response

    def _ensure_worker(self) -> None:
        if self._process is not None and self._process.poll() is None:
            return
        if not self._worker_path.is_file():
            raise FileNotFoundError(f"Reasoning worker not found: {self._worker_path}")

        self._messages = queue.Queue()
        process = subprocess.Popen(
            [sys.executable, "-u", str(self._worker_path), str(self._mvp_root)],
            cwd=self._mvp_root,
            env=self._worker_environment(),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
        )
        self._process = process
        threading.Thread(
            target=self._read_messages,
            args=(process,),
            name="JarvisAutonomousProtocol",
            daemon=True,
        ).start()
        threading.Thread(
            target=self._read_worker_log,
            args=(process,),
            name="JarvisAutonomousLog",
            daemon=True,
        ).start()

        message = self._messages.get(timeout=90)
        if message.get("type") == "error":
            raise RuntimeError(message.get("message", "MVP runtime initialization failed"))
        if message.get("type") != "ready":
            raise RuntimeError("MVP reasoning worker returned an unexpected startup message")

    @staticmethod
    def _worker_environment() -> dict[str, str]:
        environment = os.environ.copy()
        environment["JARVIS_MODE"] = "text"
        for flag in _REAL_SESSION_FLAGS:
            environment[flag] = "0"
        return environment

    def _send(self, message: dict[str, Any]) -> None:
        process = self._process
        if process is None or process.poll() is not None or process.stdin is None:
            raise RuntimeError("MVP reasoning worker is not running")
        payload = json.dumps(message, ensure_ascii=True)
        with self._write_lock:
            process.stdin.write(payload + "\n")
            process.stdin.flush()

    def _receive_update(self) -> dict[str, Any]:
        message = self._messages.get()
        if message.get("type") == "error":
            raise RuntimeError(message.get("message", "MVP runtime request failed"))
        if message.get("type") != "update" or not isinstance(message.get("update"), dict):
            raise RuntimeError("MVP reasoning worker returned an invalid task update")
        return message["update"]

    @staticmethod
    def _is_running(update: dict[str, Any]) -> bool:
        return (
            update.get("status") in _RUNNING_STATUSES
            and not update.get("requires_user_response", False)
        )

    def _report(
        self,
        update: dict[str, Any],
        previous: tuple[Any, ...] | None = None,
    ) -> tuple[Any, ...]:
        status = str(update.get("status") or "unknown")
        message = str(update.get("message") or "").strip()
        task_id = update.get("task_id")
        signature = (
            task_id,
            status,
            message,
            update.get("success"),
            update.get("requires_user_response"),
        )
        if signature == previous:
            return signature
        task_label = f" [{task_id}]" if task_id else ""
        detail = f": {message}" if message else ""
        self._notify(f"SYS: Autonomous goal{task_label} — {status}{detail}")
        return signature

    def _read_messages(self, process: subprocess.Popen[str]) -> None:
        assert process.stdout is not None
        for line in process.stdout:
            try:
                message = json.loads(line)
                if isinstance(message, dict):
                    self._messages.put(message)
                else:
                    _LOG.warning("Ignoring non-object response from MVP reasoning worker")
            except json.JSONDecodeError:
                _LOG.warning("Ignoring malformed response from MVP reasoning worker")
        self._messages.put({
            "type": "error",
            "message": f"MVP reasoning worker exited with code {process.wait()}",
        })

    @staticmethod
    def _read_worker_log(process: subprocess.Popen[str]) -> None:
        assert process.stderr is not None
        for line in process.stderr:
            _LOG.info("MVP runtime: %s", line.rstrip())

    def _notify(self, message: str) -> None:
        try:
            self._on_update(message)
        except Exception:
            _LOG.exception("Could not report autonomous goal status to the UI")

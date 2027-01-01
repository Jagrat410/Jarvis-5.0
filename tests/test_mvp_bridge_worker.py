import json
import subprocess
import sys
from pathlib import Path


WORKER = Path(__file__).resolve().parents[1] / "engines" / "mvp_bridge_worker.py"


def _write_stub_brain(mvp_root: Path, *, fail_submit: bool = False) -> Path:
    core = mvp_root / "core"
    core.mkdir(parents=True)
    (core / "__init__.py").write_text("", encoding="utf-8")
    (core / "jarvis_brain.py").write_text(
        """
from dataclasses import dataclass
from pathlib import Path

@dataclass
class Update:
    task_id: str | None
    status: str
    success: bool | None
    message: str
    requires_user_response: bool
    evidence_metadata: dict

class JarvisBrain:
    @classmethod
    def create(cls):
        return cls()

    def submit(self, text):
        if %r:
            raise RuntimeError("stub submit failure")
        return Update("task-1", "queued", None, text, False, {})

    def poll(self, task_id):
        return Update(task_id, "completed", True, "done", False, {})

    def close(self):
        Path(__file__).with_name("closed").write_text("yes", encoding="utf-8")
""" % fail_submit,
        encoding="utf-8",
    )
    return core / "closed"


def _run_worker(mvp_root: Path, requests: list[dict]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-u", str(WORKER), str(mvp_root)],
        input="".join(json.dumps(item) + "\n" for item in requests),
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=10,
        check=False,
    )


def test_worker_imports_brain_and_forwards_submit_poll_and_close(tmp_path):
    closed_marker = _write_stub_brain(tmp_path)
    result = _run_worker(tmp_path, [
        {"command": "submit", "text": "compare options"},
        {"command": "poll", "task_id": "task-1"},
        {"command": "close"},
    ])

    messages = [json.loads(line) for line in result.stdout.splitlines()]
    assert result.returncode == 0
    assert [message["type"] for message in messages] == ["ready", "update", "update"]
    assert messages[1]["update"]["message"] == "compare options"
    assert messages[2]["update"]["status"] == "completed"
    assert closed_marker.read_text(encoding="utf-8") == "yes"


def test_worker_serializes_tool_exceptions_without_crashing_protocol(tmp_path):
    _write_stub_brain(tmp_path, fail_submit=True)
    result = _run_worker(tmp_path, [
        {"command": "submit", "text": "trigger error"},
        {"command": "close"},
    ])

    messages = [json.loads(line) for line in result.stdout.splitlines()]
    assert result.returncode == 0
    assert messages[0]["type"] == "ready"
    assert messages[1]["type"] == "error"
    assert "stub submit failure" in messages[1]["message"]

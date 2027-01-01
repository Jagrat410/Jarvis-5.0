"""JSON-lines worker that keeps Jarvis MVP imports isolated from Jarvis 5.0."""

from __future__ import annotations

from contextlib import redirect_stdout
from dataclasses import asdict
import json
import logging
import sys
from pathlib import Path
from typing import Any


def _write(message: dict[str, Any]) -> None:
    sys.__stdout__.write(json.dumps(message, ensure_ascii=True) + "\n")
    sys.__stdout__.flush()


def main() -> int:
    logging.basicConfig(stream=sys.stderr, level=logging.INFO)
    if len(sys.argv) != 2:
        _write({"type": "error", "message": "MVP project path was not provided"})
        return 2

    mvp_root = Path(sys.argv[1]).resolve()
    sys.path.insert(0, str(mvp_root))
    brain = None
    try:
        with redirect_stdout(sys.stderr):
            from core.jarvis_brain import JarvisBrain

            brain = JarvisBrain.create()
        _write({"type": "ready"})

        for line in sys.stdin:
            try:
                request = json.loads(line)
                command = request.get("command") if isinstance(request, dict) else None
                if command == "submit":
                    with redirect_stdout(sys.stderr):
                        update = brain.submit(str(request.get("text", "")))
                    _write({"type": "update", "update": asdict(update)})
                elif command == "poll":
                    with redirect_stdout(sys.stderr):
                        update = brain.poll(str(request.get("task_id", "")))
                    _write({"type": "update", "update": asdict(update)})
                elif command == "close":
                    break
                else:
                    raise ValueError(f"Unknown worker command: {command!r}")
            except Exception as exc:
                logging.exception("MVP reasoning request failed")
                _write({
                    "type": "error",
                    "message": f"{type(exc).__name__}: {exc}",
                })
    except Exception as exc:
        logging.exception("MVP reasoning runtime failed")
        _write({"type": "error", "message": f"{type(exc).__name__}: {exc}"})
        return 1
    finally:
        if brain is not None:
            try:
                with redirect_stdout(sys.stderr):
                    brain.close()
            except Exception:
                logging.exception("MVP reasoning runtime cleanup failed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

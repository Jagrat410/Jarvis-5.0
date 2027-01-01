import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest

from actions import browser_agent


def _install_browser_use(monkeypatch, *, results):
    calls = {"browsers": [], "models": [], "tasks": []}

    class Browser:
        def __init__(self, *args, **kwargs):
            calls["browsers"].append((args, kwargs))

    class ChatGoogle:
        def __init__(self, model, *, api_key):
            calls["models"].append((model, api_key))

    class Agent:
        def __init__(self, *, task, llm, browser, use_vision, judge):
            calls["tasks"].append(task)

        def run_sync(self, *, max_steps, timeout):
            calls.setdefault("run_options", []).append((max_steps, timeout))
            return results.pop(0)

    module = ModuleType("browser_use")
    module.Agent = Agent
    module.Browser = Browser
    module.ChatGoogle = ChatGoogle
    monkeypatch.setitem(sys.modules, "browser_use", module)
    return calls


def _result(*, status="completed", text="Finished", success=True, steps=1, error=None):
    return SimpleNamespace(
        status=status,
        steps=steps,
        error=error,
        judgement=SimpleNamespace(success=success),
        final_result=lambda: text,
    )


def _configure_gemini(monkeypatch, *, cooling=(), cool_calls=None):
    from core import gemini

    monkeypatch.setattr(gemini, "api_key", lambda: "test-key")
    monkeypatch.setattr(
        gemini,
        "_LADDERS",
        {
            gemini.FAST: (
                "gemini-3.5-flash-lite",
                "gemini-2.5-flash-lite",
                "gemini-3.1-flash-lite",
            ),
            gemini.SEARCH: ("gemini-3.5-flash-lite", "gemini-2.5-flash"),
        },
    )
    monkeypatch.setattr(gemini, "_cooling", lambda model: model in cooling)
    if cool_calls is not None:
        monkeypatch.setattr(
            gemini,
            "_cool",
            lambda model, seconds=300: cool_calls.append((model, seconds)),
        )
    return gemini


def _force_in_process(monkeypatch, tmp_path):
    monkeypatch.setattr(
        browser_agent,
        "_sidecar_executable",
        lambda: tmp_path / "missing-sidecar-python.exe",
    )


def _force_sidecar(monkeypatch, tmp_path):
    executable = tmp_path / "sidecar-python.exe"
    executable.write_text("", encoding="utf-8")
    monkeypatch.setattr(browser_agent, "_sidecar_executable", lambda: executable)
    return executable


def _use_active_cdp(monkeypatch, endpoint="http://127.0.0.1:9222"):
    monkeypatch.setattr(
        browser_agent, "_browser_endpoint", lambda _params: endpoint
    )
    monkeypatch.setattr(browser_agent, "_active_cdp_endpoint", lambda _url: True)


def test_browser_agent_import_does_not_require_browser_use():
    assert isinstance(browser_agent.TOOL, dict)
    assert browser_agent.TOOL["name"] == "browser_agent"
    assert callable(browser_agent.TOOL["handler"])
    description = browser_agent.TOOL["description"]
    assert "MULTI-STEP REASONING ONLY" in description
    assert "NEVER use browser_agent" in description
    assert "fallback after browser_control" not in description


def test_browser_control_description_is_zero_llm_fast_default():
    from actions import browser_control

    description = browser_control.TOOL["description"]
    assert "FAST DEFAULT (zero extra LLM cost)" in description
    assert "DO NOT use this tool for multi-step workflows" in description
    assert "route those directly to browser_agent" in description


def test_missing_browser_use_returns_failed(monkeypatch, tmp_path):
    _force_in_process(monkeypatch, tmp_path)
    _use_active_cdp(monkeypatch)
    monkeypatch.setitem(sys.modules, "browser_use", None)

    result = browser_agent.TOOL["handler"]({"task": "Find the page title"})

    assert result.startswith("status=failed action=browser_agent")
    assert "browser-use is not installed in this runtime" in result


def test_agent_uses_preferred_gemini_and_persistent_cdp_profile(monkeypatch, tmp_path):
    _force_in_process(monkeypatch, tmp_path)
    _configure_gemini(monkeypatch)
    calls = _install_browser_use(monkeypatch, results=[_result()])
    _use_active_cdp(monkeypatch)

    result = browser_agent.TOOL["handler"]({
        "task": "Find the page title",
        "cdp_url": "http://127.0.0.1:9222",
        "max_steps": 25,
        "timeout_s": 500,
    })

    assert result.startswith("status=done action=browser_agent")
    assert "model=gemini-3.5-flash-lite" in result
    assert calls["models"] == [("gemini-3.5-flash-lite", "test-key")]
    assert calls["browsers"] == [
        ((), {"cdp_url": "http://127.0.0.1:9222", "keep_alive": True})
    ]
    assert calls["run_options"] == [(20, 300.0)]


def test_agent_uses_active_cdp_endpoint_without_kind_argument(monkeypatch, tmp_path):
    _force_in_process(monkeypatch, tmp_path)
    _configure_gemini(monkeypatch)
    calls = _install_browser_use(monkeypatch, results=[_result()])
    _use_active_cdp(monkeypatch)

    result = browser_agent.TOOL["handler"]({
        "task": "Read the current page",
        "cdp_url": "http://127.0.0.1:9222",
    })

    assert result.startswith("status=done action=browser_agent")
    assert calls["browsers"] == [
        ((), {"cdp_url": "http://127.0.0.1:9222", "keep_alive": True})
    ]


def test_inactive_cdp_launches_profile_and_hands_off_only_after_ready(
    monkeypatch, tmp_path
):
    _force_sidecar(monkeypatch, tmp_path)
    _configure_gemini(monkeypatch)
    endpoint = "http://127.0.0.1:9222"
    events = []

    class Process:
        def poll(self):
            return None

    browser_control = SimpleNamespace(
        _find_chrome_executable=lambda: events.append("find") or "chrome.exe",
        _launch_detached_chrome=lambda executable, cdp: (
            events.append(("launch", executable, cdp)) or Process()
        ),
        _CDP_STARTUP_TIMEOUT_SECONDS=1,
        _CDP_POLL_INTERVAL_SECONDS=0.25,
    )
    monkeypatch.setattr(
        browser_agent.importlib,
        "import_module",
        lambda _name: browser_control,
    )
    probes = iter((False, False, True))
    monkeypatch.setattr(
        browser_agent,
        "_active_cdp_endpoint",
        lambda _url: next(probes),
    )
    handed_off = []
    monkeypatch.setattr(
        browser_agent,
        "_run_worker",
        lambda _params, **kwargs: (
            handed_off.append(kwargs["endpoint"])
            or "status=done action=browser_agent verified=true"
        ),
    )

    result = browser_agent.TOOL["handler"]({
        "task": "Read the current page",
        "cdp_url": endpoint,
    })

    assert result.startswith("status=done action=browser_agent")
    assert events == [
        "find",
        ("launch", "chrome.exe", endpoint),
    ]
    assert handed_off == [endpoint]


def test_missing_chrome_executable_fails_instead_of_launching_chromium(
    monkeypatch, tmp_path
):
    _force_sidecar(monkeypatch, tmp_path)
    _configure_gemini(monkeypatch)
    endpoint = "http://127.0.0.1:9222"
    launched = []
    browser_control = SimpleNamespace(
        _find_chrome_executable=lambda: None,
        _launch_detached_chrome=lambda *_args: launched.append(True),
    )
    monkeypatch.setattr(
        browser_agent.importlib,
        "import_module",
        lambda _name: browser_control,
    )
    monkeypatch.setattr(browser_agent, "_active_cdp_endpoint", lambda _url: False)
    monkeypatch.setattr(
        browser_agent,
        "_run_worker",
        lambda *_args, **_kwargs: pytest.fail("worker must not run"),
    )

    result = browser_agent.TOOL["handler"]({
        "task": "Read the current page",
        "cdp_url": endpoint,
    })

    assert result.startswith("status=failed action=browser_agent")
    assert "Chrome executable was not found" in result
    assert "verified=false" in result
    assert not launched


def test_cdp_startup_timeout_fails_without_fresh_chromium(
    monkeypatch, tmp_path
):
    _force_sidecar(monkeypatch, tmp_path)
    _configure_gemini(monkeypatch)
    endpoint = "http://127.0.0.1:9222"
    browser_control = SimpleNamespace(
        _find_chrome_executable=lambda: "chrome.exe",
        _launch_detached_chrome=lambda *_args: SimpleNamespace(
            poll=lambda: None
        ),
        _CDP_STARTUP_TIMEOUT_SECONDS=0.5,
        _CDP_POLL_INTERVAL_SECONDS=0.25,
    )
    monkeypatch.setattr(
        browser_agent.importlib,
        "import_module",
        lambda _name: browser_control,
    )
    monkeypatch.setattr(browser_agent, "_active_cdp_endpoint", lambda _url: False)
    clock = {"now": 0.0}
    monkeypatch.setattr(browser_agent.time, "monotonic", lambda: clock["now"])
    monkeypatch.setattr(
        browser_agent.time,
        "sleep",
        lambda interval: clock.__setitem__("now", clock["now"] + interval),
    )
    monkeypatch.setattr(
        browser_agent,
        "_run_worker",
        lambda *_args, **_kwargs: pytest.fail("worker must not run"),
    )

    result = browser_agent.TOOL["handler"]({
        "task": "Read the current page",
        "cdp_url": endpoint,
    })

    assert result.startswith("status=failed action=browser_agent")
    assert "did not become reachable" in result
    assert "verified=false" in result


def test_quota_error_before_steps_cools_model_and_falls_back(monkeypatch, tmp_path):
    _force_in_process(monkeypatch, tmp_path)
    from core import gemini

    cool_calls = []
    _configure_gemini(monkeypatch, cool_calls=cool_calls)
    _use_active_cdp(monkeypatch)
    calls = _install_browser_use(
        monkeypatch,
        results=[
            _result(
                status="error",
                text="",
                success=None,
                steps=0,
                error="429 RESOURCE_EXHAUSTED",
            ),
            _result(),
        ],
    )
    result = browser_agent.TOOL["handler"]({"task": "Read the current page"})

    assert result.startswith("status=done action=browser_agent")
    assert calls["models"] == [
        ("gemini-3.5-flash-lite", "test-key"),
        ("gemini-3.1-flash-lite", "test-key"),
    ]
    assert cool_calls == [
        ("gemini-3.5-flash-lite", gemini._COOLDOWN_SECONDS)
    ]


def test_timeout_and_unjudged_result_are_unverified(monkeypatch, tmp_path):
    _force_in_process(monkeypatch, tmp_path)
    _configure_gemini(monkeypatch)
    _use_active_cdp(monkeypatch)
    _install_browser_use(
        monkeypatch, results=[_result(status="timeout", text="partial", steps=3)]
    )

    timed_out = browser_agent.TOOL["handler"]({"task": "Read the current page"})
    assert timed_out.startswith("status=unverified action=browser_agent")
    assert "workflow ended with timeout" in timed_out

    _configure_gemini(monkeypatch)
    _use_active_cdp(monkeypatch)
    _install_browser_use(
        monkeypatch, results=[_result(success=None)]
    )
    unjudged = browser_agent.TOOL["handler"]({"task": "Read the current page"})
    assert unjudged.startswith("status=unverified action=browser_agent")
    assert "not independently verified" in unjudged


def test_sensitive_task_routes_through_confirmation_gate(monkeypatch, tmp_path):
    _force_sidecar(monkeypatch, tmp_path)
    _configure_gemini(monkeypatch)
    calls = []

    def confirmation_request(*, key, title, detail, run):
        calls.append((key, title, detail, run))
        return "[CONFIRMATION_PENDING]"

    monkeypatch.setattr(browser_agent.confirm, "request", confirmation_request)
    monkeypatch.setattr(
        browser_agent, "_execute_request",
        lambda request_params, **_kwargs: (
            calls.append(request_params) or "status=done action=browser_agent"
        ),
    )

    result = browser_agent.TOOL["handler"]({
        "task": "Submit the completed form",
        "allow_submit": False,
    })

    assert result.startswith("status=unverified action=browser_agent")
    assert (
        "stopped before final submission; user confirmation required" in result
    )
    assert len(calls) == 1
    assert calls[0][0] == "browser-agent-final-submit"
    assert not any(isinstance(call, dict) for call in calls)
    confirmed = calls[0][3]()
    assert confirmed.startswith("status=done action=browser_agent")
    assert calls[-1]["allow_submit"] is True


def test_sidecar_success_passes_json_handoff(monkeypatch, tmp_path):
    sidecar = _force_sidecar(monkeypatch, tmp_path)
    _configure_gemini(monkeypatch)
    captured = {}

    def fake_request(executable, worker, payload, timeout):
        captured.update(
            executable=executable, worker=worker, payload=payload, timeout=timeout
        )
        return {
            "status": "done",
            "reason": "verified",
            "result": "Done",
            "verified": True,
            "steps": 2,
            "model": "gemini-3.5-flash-lite",
            "browser": "cdp",
            "cooled_models": [],
        }

    _use_active_cdp(monkeypatch, "http://localhost:9222")
    monkeypatch.setattr(
        browser_agent._PERSISTENT_WORKER, "request", fake_request
    )

    result = browser_agent.TOOL["handler"]({
        "task": "Read the dashboard",
        "start_url": "https://example.test",
        "use_vision": True,
    })

    payload = captured["payload"]
    assert result.startswith("status=done action=browser_agent")
    assert captured["executable"] == sidecar
    assert captured["worker"].name == "browser_agent_worker.py"
    assert payload["task"] == "Read the dashboard"
    assert payload["start_url"] == "https://example.test"
    assert payload["cdp_url"] == "http://localhost:9222"
    assert payload["api_key"] == "test-key"
    assert payload["models"][0] == "gemini-3.5-flash-lite"
    assert payload["keep_alive"] is True
    assert captured["timeout"] == 110.0


def test_sidecar_cooled_models_are_cooled_in_main_gemini(monkeypatch, tmp_path):
    _force_sidecar(monkeypatch, tmp_path)
    cooled = []
    gemini = _configure_gemini(monkeypatch, cool_calls=cooled)
    _use_active_cdp(monkeypatch)
    monkeypatch.setattr(
        browser_agent._PERSISTENT_WORKER,
        "request",
        lambda *_args, **_kwargs: {
            "status": "unverified",
            "reason": "model error",
            "result": "",
            "verified": False,
            "steps": 0,
            "model": "gemini-3.5-flash-lite",
            "browser": "cdp",
            "cooled_models": ["gemini-3.5-flash-lite"],
        },
    )

    result = browser_agent.TOOL["handler"]({"task": "Read the dashboard"})

    assert result.startswith("status=unverified action=browser_agent")
    assert cooled == [("gemini-3.5-flash-lite", gemini._COOLDOWN_SECONDS)]


def test_sidecar_timeout_nonzero_and_invalid_json(monkeypatch, tmp_path):
    _force_sidecar(monkeypatch, tmp_path)
    _configure_gemini(monkeypatch)
    _use_active_cdp(monkeypatch)
    monkeypatch.setattr(
        browser_agent._PERSISTENT_WORKER,
        "request",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(TimeoutError()),
    )
    timed_out = browser_agent.TOOL["handler"]({"task": "Read the dashboard"})
    assert timed_out.startswith("status=unverified action=browser_agent")
    assert "exceeded its timeout" in timed_out

    monkeypatch.setattr(
        browser_agent._PERSISTENT_WORKER,
        "request",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            RuntimeError("browser-agent daemon exited with code 2")
        ),
    )
    failed = browser_agent.TOOL["handler"]({"task": "Read the dashboard"})
    assert failed.startswith("status=failed action=browser_agent")
    assert "exited with code 2" in failed

    monkeypatch.setattr(
        browser_agent._PERSISTENT_WORKER,
        "request",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            RuntimeError("browser-agent daemon returned invalid JSON")
        ),
    )
    invalid = browser_agent.TOOL["handler"]({"task": "Read the dashboard"})
    assert invalid.startswith("status=failed action=browser_agent")
    assert "invalid JSON" in invalid


def _install_fake_daemon(monkeypatch, response_for_request):
    import json
    import queue

    processes = []

    class Stdout:
        def __init__(self, lines):
            self.lines = lines

        def __iter__(self):
            return self

        def __next__(self):
            line = self.lines.get()
            if line is None:
                raise StopIteration
            return line

    class Stdin:
        def __init__(self, process):
            self.process = process

        def write(self, text):
            request = json.loads(text)
            self.process.requests.append(request)
            response = response_for_request(self.process, request)
            if response is False:
                self.process.stdout_lines.put(None)
            elif response is not None:
                self.process.stdout_lines.put(
                    json.dumps(response, separators=(",", ":")) + "\n"
                )
            return len(text)

        def flush(self):
            return None

    class Process:
        def __init__(self, args, kwargs):
            self.args = args
            self.kwargs = kwargs
            self.stdout_lines = queue.Queue()
            self.stdout = Stdout(self.stdout_lines)
            self.stderr = iter(())
            self.alive = True
            self.stdin = Stdin(self)
            self.terminated = False
            self.requests = []

        def poll(self):
            return None if self.alive else 0

        def terminate(self):
            self.terminated = True
            self.alive = False
            self.stdout_lines.put(None)

        def wait(self, timeout=None):
            self.alive = False
            return 0

        def kill(self):
            self.terminate()

    def fake_popen(args, **kwargs):
        process = Process(args, kwargs)
        processes.append(process)
        return process

    monkeypatch.setattr(browser_agent.subprocess, "Popen", fake_popen)
    manager = browser_agent._PersistentWorkerManager()
    monkeypatch.setattr(browser_agent, "_PERSISTENT_WORKER", manager)
    return processes, manager


def _done_daemon_response(_process, request):
    if request.get("cmd") == "shutdown":
        return {"status": "shutdown", "verified": True, "id": request.get("id")}
    return {
        "status": "done",
        "reason": "verified",
        "result": "Done",
        "verified": True,
        "steps": 2,
        "model": "gemini-3.5-flash-lite",
        "browser": "cdp",
        "cooled_models": [],
        "id": request.get("id"),
    }


def test_run_worker_reuses_warm_daemon(monkeypatch, tmp_path):
    sidecar = _force_sidecar(monkeypatch, tmp_path)
    _configure_gemini(monkeypatch)
    _use_active_cdp(monkeypatch)
    processes, _manager = _install_fake_daemon(monkeypatch, _done_daemon_response)

    first = browser_agent.TOOL["handler"]({"task": "Read the dashboard"})
    second = browser_agent.TOOL["handler"]({"task": "Read another page"})

    assert first.startswith("status=done action=browser_agent")
    assert second.startswith("status=done action=browser_agent")
    assert len(processes) == 1
    assert processes[0].args == [
        str(sidecar),
        str(Path(browser_agent.__file__).with_name("browser_agent_worker.py")),
        "--daemon",
    ]
    assert processes[0].kwargs["text"] is True
    assert processes[0].kwargs["bufsize"] == 1


def test_run_worker_restarts_once_after_daemon_eof(monkeypatch, tmp_path):
    _force_sidecar(monkeypatch, tmp_path)
    _configure_gemini(monkeypatch)
    _use_active_cdp(monkeypatch)
    first_process = []

    def eof_once(process, request):
        if not first_process:
            first_process.append(process)
            return False
        return _done_daemon_response(process, request)

    processes, _manager = _install_fake_daemon(monkeypatch, eof_once)
    result = browser_agent.TOOL["handler"]({"task": "Read the dashboard"})

    assert result.startswith("status=done action=browser_agent")
    assert len(processes) == 2
    assert processes[0].terminated is True


def test_run_worker_terminates_daemon_on_timeout(monkeypatch, tmp_path):
    sidecar = _force_sidecar(monkeypatch, tmp_path)
    gemini = _configure_gemini(monkeypatch)
    _use_active_cdp(monkeypatch)
    processes, _manager = _install_fake_daemon(
        monkeypatch, lambda _process, _request: None
    )
    monkeypatch.setattr(browser_agent, "_WORKER_TIMEOUT_PADDING_SECONDS", 0)

    result = browser_agent._run_worker(
        {"task": "Read the dashboard"},
        sidecar=sidecar,
        key="test-key",
        models=["gemini-3.5-flash-lite"],
        endpoint="http://127.0.0.1:9222",
        max_steps=10,
        timeout_s=0.01,
        gemini=gemini,
    )

    assert result.startswith("status=unverified action=browser_agent")
    assert len(processes) == 1
    assert processes[0].terminated is True


def test_persistent_worker_cleanup_sends_shutdown(monkeypatch, tmp_path):
    sidecar = _force_sidecar(monkeypatch, tmp_path)
    worker = Path(browser_agent.__file__).with_name("browser_agent_worker.py")
    processes, manager = _install_fake_daemon(monkeypatch, _done_daemon_response)

    assert manager.request(sidecar, worker, {"task": "Read"}, 1)["status"] == "done"
    manager.cleanup()

    assert processes[0].requests[-1]["cmd"] == "shutdown"
    assert processes[0].alive is False
    assert processes[0].terminated is False


def test_worker_daemon_handles_multiple_requests_and_shutdown(monkeypatch, capsys):
    import asyncio
    import json
    from io import StringIO

    from actions import browser_agent_worker as worker

    monkeypatch.setattr(
        worker.sys,
        "stdin",
        StringIO(
            '{"id":"first","task":"one"}\n'
            '{"id":"second","task":"two"}\n'
            'not-json\n'
            '{"id":"last","cmd":"shutdown"}\n'
        ),
    )
    calls = []

    async def fake_run(request):
        calls.append(request["task"])
        print("browser-use chatter")
        return {"status": "done", "verified": True, "result": "ok"}

    monkeypatch.setattr(worker, "_run", fake_run)
    assert asyncio.run(worker.daemon_loop()) == 0

    captured = capsys.readouterr()
    responses = [json.loads(line) for line in captured.out.splitlines()]
    assert calls == ["one", "two"]
    assert responses[0]["id"] == "first"
    assert responses[0]["status"] == "done"
    assert responses[1]["id"] == "second"
    assert responses[1]["status"] == "done"
    assert responses[2]["status"] == "failed"
    assert responses[3] == {
        "status": "shutdown",
        "verified": True,
        "id": "last",
    }
    assert "browser-use chatter" not in captured.out
    assert "browser-use chatter" in captured.err


def test_worker_daemon_reuses_browser_for_same_cdp_endpoint(monkeypatch):
    import asyncio

    from actions import browser_agent_worker as worker

    monkeypatch.setattr(worker, "_DAEMON_BROWSER", None)
    monkeypatch.setattr(worker, "_DAEMON_CDP_URL", None)
    calls = {"browsers": 0, "closes": 0}

    class Browser:
        def __init__(self, **_kwargs):
            calls["browsers"] += 1

    class ChatGoogle:
        def __init__(self, *_args, **_kwargs):
            pass

    class Agent:
        def __init__(self, **_kwargs):
            pass

        async def run(self, **_kwargs):
            return SimpleNamespace(
                status="completed",
                steps=1,
                judgement=SimpleNamespace(success=True),
                final_result=lambda: "done",
            )

        async def close(self):
            calls["closes"] += 1

    module = ModuleType("browser_use")
    module.Agent = Agent
    module.Browser = Browser
    module.ChatGoogle = ChatGoogle
    monkeypatch.setitem(sys.modules, "browser_use", module)
    request = {
        "task": "Read the page",
        "api_key": "test-key",
        "models": ["gemini-3.5-flash-lite"],
        "cdp_url": "http://127.0.0.1:9222",
        "_persistent_worker": True,
    }

    first = asyncio.run(worker._run(request))
    second = asyncio.run(worker._run(request))

    assert first["status"] == second["status"] == "done"
    assert calls == {"browsers": 1, "closes": 2}


def test_missing_sidecar_falls_back_to_in_process(monkeypatch, tmp_path):
    _force_in_process(monkeypatch, tmp_path)
    _configure_gemini(monkeypatch)
    _use_active_cdp(monkeypatch)
    called = []
    monkeypatch.setattr(
        browser_agent, "_run_in_process",
        lambda params, **kwargs: called.append((params, kwargs)) or
        "status=done action=browser_agent verified=true",
    )

    result = browser_agent.TOOL["handler"]({"task": "Read the dashboard"})

    assert result.startswith("status=done action=browser_agent")
    assert len(called) == 1


def test_sidecar_worker_falls_back_and_closes_local_browser(monkeypatch):
    from actions import browser_agent_worker as worker

    calls = {"models": [], "tasks": [], "stops": 0}

    class Browser:
        def __init__(self, *args, **kwargs):
            assert args == ("chromium",)
            assert kwargs == {"keep_alive": True}

        async def stop(self):
            calls["stops"] += 1

    class ChatGoogle:
        def __init__(self, model, *, api_key):
            self.model = model
            calls["models"].append(model)

    class Agent:
        def __init__(self, *, task, llm, **_kwargs):
            calls["tasks"].append(task)
            self.model = llm.model

        async def run(self, *, max_steps, timeout):
            assert max_steps == 10
            assert timeout == 30
            if self.model in ("gemini-3.5-flash-lite", "gemini-3.1-flash-lite"):
                return SimpleNamespace(
                    status="error",
                    error="429 RESOURCE_EXHAUSTED",
                    steps=0,
                )
            return SimpleNamespace(
                status="completed",
                steps=2,
                judgement=SimpleNamespace(success=True),
                final_result=lambda: "Page details",
            )

        async def close(self):
            return None

    module = ModuleType("browser_use")
    module.Agent = Agent
    module.Browser = Browser
    module.ChatGoogle = ChatGoogle
    monkeypatch.setitem(sys.modules, "browser_use", module)

    import asyncio

    response = asyncio.run(worker._run({
        "task": "Read the dashboard",
        "api_key": "test-key",
        "models": [
            "gemini-3.5-flash-lite",
            "gemini-3.1-flash-lite",
            "gemini-2.5-flash-lite",
        ],
        "max_steps": 10,
        "timeout_s": 30,
        "allow_submit": False,
    }))

    assert response["status"] == "done"
    assert response["cooled_models"] == [
        "gemini-3.5-flash-lite",
        "gemini-3.1-flash-lite",
    ]
    assert calls["models"] == [
        "gemini-3.5-flash-lite",
        "gemini-3.1-flash-lite",
        "gemini-2.5-flash-lite",
    ]
    assert "Do NOT click final submit" in calls["tasks"][0]
    assert "Continue from the browser's current state" in calls["tasks"][2]
    assert calls["stops"] == 1


def test_action_loader_discovers_tool():
    from core.action_loader import discover_actions

    registry = discover_actions(
        Path(browser_agent.__file__).resolve().parent,
        logger=lambda _message: None,
    )
    assert registry.has("browser_agent")

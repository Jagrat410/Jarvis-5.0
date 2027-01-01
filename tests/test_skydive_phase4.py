from __future__ import annotations

import asyncio
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

import actions.computer_control as computer_control
import core.gemini as gemini
import main


@pytest.fixture
def clean_speculative_cache():
    gemini.invalidate_speculative(0)
    gemini._SPECULATIVE_CACHE.clear()
    gemini._SPECULATIVE_INFLIGHT.clear()
    yield
    gemini.invalidate_speculative(0)


def test_speculative_cache_reuses_normalized_read_only_prompt(
    monkeypatch, clean_speculative_cache
):
    generate = Mock(return_value=SimpleNamespace(text="answer"))
    monkeypatch.setattr(gemini, "_call_uncached", generate)

    first = gemini.call("  Is  this safe? ", speculative=True, generation=0)
    second = gemini.call("is this safe?", speculative=True, generation=0)

    assert first.text == second.text == "answer"
    generate.assert_called_once()


def test_speculative_cache_expires(monkeypatch, clean_speculative_cache):
    generate = Mock(return_value=SimpleNamespace(text="answer"))
    monkeypatch.setattr(gemini, "_call_uncached", generate)
    monkeypatch.setattr(gemini, "_SPECULATIVE_CACHE_TTL", 0.01)

    gemini.call("freshness check", speculative=True, generation=0)
    time.sleep(0.02)
    gemini.call("freshness check", speculative=True, generation=0)

    assert generate.call_count == 2


def test_speculative_inflight_calls_are_deduplicated(
    monkeypatch, clean_speculative_cache
):
    started = threading.Event()
    release = threading.Event()
    calls = []

    def generate(*args, **kwargs):
        calls.append((args, kwargs))
        started.set()
        assert release.wait(2)
        return SimpleNamespace(text="shared")

    monkeypatch.setattr(gemini, "_call_uncached", generate)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(
            gemini.call, "same prompt", speculative=True, generation=0
        )
        assert started.wait(1)
        second = pool.submit(
            gemini.call, "same prompt", speculative=True, generation=0
        )
        time.sleep(0.02)
        release.set()
        assert first.result(timeout=2).text == "shared"
        assert second.result(timeout=2).text == "shared"
    assert len(calls) == 1


def test_speculative_result_is_discarded_after_generation_invalidation(
    monkeypatch, clean_speculative_cache
):
    started = threading.Event()
    release = threading.Event()

    def generate(*args, **kwargs):
        started.set()
        assert release.wait(2)
        return SimpleNamespace(text="stale")

    monkeypatch.setattr(gemini, "_call_uncached", generate)
    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(
            gemini.call, "old turn", speculative=True, generation=0
        )
        assert started.wait(1)
        gemini.invalidate_speculative(1)
        release.set()
        assert pending.result(timeout=2) is None
    assert not gemini._SPECULATIVE_CACHE


class _QueuedLoop:
    def __init__(self):
        self.callbacks = []

    def call_soon_threadsafe(self, callback):
        self.callbacks.append(callback)


def _barge_in_jarvis(results, *, ptt_enabled=False, ptt_held=False):
    jarvis = main.JarvisLive.__new__(main.JarvisLive)
    jarvis._is_speaking = True
    jarvis._speaking_lock = threading.Lock()
    jarvis._barge_in_lock = threading.Lock()
    jarvis._barge_in_blocks = 0
    jarvis._barge_in_scheduled = False
    jarvis._ptt_enabled = ptt_enabled
    jarvis._ptt_held = ptt_held
    jarvis._echo = SimpleNamespace(
        required_blocks=3,
        is_user_speech=Mock(side_effect=results),
    )
    jarvis.interrupt = Mock()
    return jarvis


def test_barge_in_requires_sustained_non_echo_speech(monkeypatch):
    monkeypatch.setattr(main, "_pcm_level", lambda _data: 0.5)
    loop = _QueuedLoop()
    jarvis = _barge_in_jarvis([False, True, True, True])

    for _ in range(4):
        jarvis._handle_barge_in_block(b"frame", loop)

    assert len(loop.callbacks) == 1
    loop.callbacks[0]()
    jarvis.interrupt.assert_called_once()


def test_barge_in_ignores_isolated_echo_and_ptt_gated_frames(monkeypatch):
    monkeypatch.setattr(main, "_pcm_level", lambda _data: 0.5)
    loop = _QueuedLoop()
    jarvis = _barge_in_jarvis([True, False, True])
    for _ in range(3):
        jarvis._handle_barge_in_block(b"frame", loop)
    assert not loop.callbacks
    jarvis._echo.is_user_speech.assert_called()

    gated = _barge_in_jarvis([], ptt_enabled=True, ptt_held=False)
    gated._handle_barge_in_block(b"frame", loop)
    gated._echo.is_user_speech.assert_not_called()
    assert not loop.callbacks


def test_interrupt_invalidates_turn_and_drains_playback_state(monkeypatch):
    async def exercise():
        jarvis = main.JarvisLive.__new__(main.JarvisLive)
        jarvis._loop = asyncio.get_running_loop()
        jarvis._generation_lock = threading.Lock()
        jarvis._turn_generation = 4
        jarvis._speculative_tasks = set()
        jarvis._speaking_lock = threading.Lock()
        jarvis._is_speaking = True
        jarvis._out_latency = 0.2
        jarvis._tail_until = 0.0
        jarvis._out_level = 1.0
        jarvis._turn_done_event = asyncio.Event()
        jarvis._turn_done_event.set()
        jarvis.audio_in_queue = asyncio.Queue()
        jarvis.audio_in_queue.put_nowait(b"stale")
        jarvis._visemes = SimpleNamespace(reset=Mock())
        jarvis._play_cursor = 123.0
        jarvis._engine = None
        jarvis.ui = SimpleNamespace(
            muted=False, set_state=Mock(), set_skydive_state=Mock(),
            write_log=Mock()
        )
        stale_task = asyncio.create_task(asyncio.sleep(10))
        jarvis._speculative_tasks.add(stale_task)
        monkeypatch.setattr(
            "core.visual_loop.request_abort", lambda: False
        )

        jarvis.interrupt()
        await asyncio.sleep(0)

        assert jarvis._turn_generation == 5
        assert jarvis.audio_in_queue.empty()
        assert jarvis._play_cursor == 0.0
        jarvis._visemes.reset.assert_called_once()
        assert stale_task.cancelled()
        assert not jarvis._turn_done_event.is_set()

    asyncio.run(exercise())


def test_text_turn_bumps_generation_and_invalidates_speculation(monkeypatch):
    jarvis = main.JarvisLive.__new__(main.JarvisLive)
    jarvis._loop = object()
    jarvis.session = SimpleNamespace(send_client_content=Mock(return_value=None))
    jarvis._wake_enabled = False
    jarvis._awake = True
    jarvis._is_speaking = False
    jarvis._generation_lock = threading.Lock()
    jarvis._turn_generation = 7
    jarvis._speculative_tasks = set()
    jarvis.ui = SimpleNamespace(write_log=Mock())
    jarvis._autonomous_bridge = SimpleNamespace(
        submit=Mock(return_value=True), awaiting_response=False
    )
    scheduled = Mock(side_effect=lambda coroutine, _loop: asyncio.run(coroutine))
    invalidated = Mock()
    monkeypatch.setattr(main, "save_session_checkpoint", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(main.asyncio, "run_coroutine_threadsafe", scheduled)
    monkeypatch.setattr(gemini, "invalidate_speculative", invalidated)

    jarvis._on_text_command("hello")

    assert jarvis._turn_generation == 8
    invalidated.assert_called_once_with(8)
    jarvis.session.send_client_content.assert_called_once()
    scheduled.assert_called_once()


def test_speculative_computer_control_rejects_all_mutating_dispatch(
    monkeypatch,
):
    with computer_control.speculative_context():
        with pytest.raises(RuntimeError, match="cannot dispatch click"):
            computer_control.computer_control({"action": "click", "x": 1, "y": 2})
        with pytest.raises(RuntimeError, match="cannot perform hotkey"):
            computer_control._hotkey("ctrl", "c")
        with pytest.raises(RuntimeError, match="cannot perform click"):
            computer_control._click(1, 2)
        with pytest.raises(RuntimeError, match="cannot perform press"):
            computer_control._press("enter")
        with pytest.raises(RuntimeError, match="cannot perform"):
            computer_control._run_visual_action("press", lambda: None)
        with pytest.raises(RuntimeError, match="cannot close"):
            computer_control._close_app("browser")

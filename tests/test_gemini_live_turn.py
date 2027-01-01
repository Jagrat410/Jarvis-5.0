import asyncio
import sys
import types

from core import gemini


def test_live_turn_stops_drain_at_turn_complete(monkeypatch):
    class Session:
        receive_calls = 0

        async def send_client_content(self, **_kwargs):
            return None

        def receive(self):
            self.receive_calls += 1

            async def responses():
                yield types.SimpleNamespace(
                    server_content=types.SimpleNamespace(
                        output_transcription=types.SimpleNamespace(text="done"),
                        turn_complete=True,
                    )
                )

            return responses()

    session = Session()

    class Connection:
        async def __aenter__(self):
            return session

        async def __aexit__(self, *_args):
            return None

    fake_genai = types.ModuleType("google.genai")
    fake_genai.Client = lambda **_kwargs: types.SimpleNamespace(
        aio=types.SimpleNamespace(
            live=types.SimpleNamespace(connect=lambda **_kwargs: Connection())
        )
    )
    fake_types = types.ModuleType("google.genai.types")
    fake_types.LiveConnectConfig = lambda **kwargs: kwargs
    fake_genai.types = fake_types
    fake_google = types.ModuleType("google")
    fake_google.genai = fake_genai

    monkeypatch.setitem(sys.modules, "google", fake_google)
    monkeypatch.setitem(sys.modules, "google.genai", fake_genai)
    monkeypatch.setitem(sys.modules, "google.genai.types", fake_types)
    monkeypatch.setattr(gemini, "_live_model", lambda: "test-model")

    result = asyncio.run(gemini._live_turn([], "", "test-key", 1.0))

    assert result == "done"
    assert session.receive_calls == 1

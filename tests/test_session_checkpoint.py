import json

import pytest

from core.session_checkpoint import (
    MAX_MESSAGES,
    MAX_TOTAL_CHARS,
    clear_session_checkpoint,
    load_session_checkpoint,
    save_session_checkpoint,
)


def test_checkpoint_round_trips_utf8_messages_and_summary_digest(tmp_path):
    path = tmp_path / ".jarvis_session.json"
    messages = ["User: discussing café plans", "JARVIS: sounds good"]
    digest = "a" * 64

    save_session_checkpoint(messages, digest, path)
    restored, restored_digest = load_session_checkpoint(path)

    assert restored == messages
    assert restored_digest == digest
    assert json.loads(path.read_text(encoding="utf-8"))["schema_version"] == 1


def test_checkpoint_is_bounded_by_message_count_and_total_size(tmp_path):
    path = tmp_path / ".jarvis_session.json"
    messages = [f"turn-{index}:" + "x" * 3000 for index in range(MAX_MESSAGES + 10)]

    save_session_checkpoint(messages, path=path)
    restored, _ = load_session_checkpoint(path)

    assert len(restored) <= MAX_MESSAGES
    assert sum(map(len, restored)) <= MAX_TOTAL_CHARS
    assert restored[-1].startswith(f"turn-{MAX_MESSAGES + 9}:")


def test_missing_checkpoint_is_an_empty_session(tmp_path):
    assert load_session_checkpoint(tmp_path / "missing.json") == ([], None)


@pytest.mark.parametrize(
    "payload",
    ["[]", '{"schema_version":99,"messages":[]}', '{"schema_version":1,"messages":"bad"}'],
)
def test_invalid_checkpoint_fails_explicitly(tmp_path, payload):
    path = tmp_path / ".jarvis_session.json"
    path.write_text(payload, encoding="utf-8")

    with pytest.raises(ValueError):
        load_session_checkpoint(path)


def test_clear_removes_only_the_named_checkpoint(tmp_path):
    path = tmp_path / ".jarvis_session.json"
    other = tmp_path / "other.json"
    save_session_checkpoint(["User: keep"], path=path)
    other.write_text("untouched", encoding="utf-8")

    clear_session_checkpoint(path)

    assert not path.exists()
    assert other.read_text(encoding="utf-8") == "untouched"

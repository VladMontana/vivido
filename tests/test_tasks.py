import json
from unittest.mock import MagicMock

from pydantic import SecretStr

from vivido.celery_worker import tasks
from vivido.celery_worker.tasks import process_media_url
from vivido.schemas import MediaResult


def test_process_media_url_audio_cache_hit(monkeypatch):
    monkeypatch.setattr(tasks.settings, "bot_token", SecretStr("test-token"))

    cached_payload = {
        "media_type": "audio",
        "file_id": "cached_audio_id",
        "title": "Sweden",
        "performer": "C418",
        "duration": 216,
    }
    mock_redis = MagicMock()
    mock_redis.get.return_value = json.dumps(cached_payload)
    monkeypatch.setattr(tasks, "get_sync_redis", lambda: mock_redis)

    mock_resp = MagicMock()
    mock_resp.ok = True
    mock_resp.json.return_value = {"ok": True}
    mock_post = MagicMock(return_value=mock_resp)
    monkeypatch.setattr(tasks.requests, "post", mock_post)

    result = process_media_url(
        chat_id=100,
        reply_to_message_id=200,
        url="https://music.youtube.com/watch?v=abc",
        quality=1080,
    )

    assert result is True
    mock_post.assert_called_once()
    call_args = mock_post.call_args
    assert call_args.args[0] == "https://api.telegram.org/bottest-token/sendAudio"
    sent_data = call_args.kwargs["data"]
    assert sent_data["chat_id"] == 100
    assert sent_data["reply_to_message_id"] == 200
    assert sent_data["audio"] == "cached_audio_id"
    assert sent_data["title"] == "Sweden"
    assert sent_data["performer"] == "C418"
    assert sent_data["duration"] == 216


def test_process_media_url_audio_cache_miss(monkeypatch, tmp_path):
    monkeypatch.setattr(tasks.settings, "bot_token", SecretStr("test-token"))

    audio_file = tmp_path / "track.m4a"
    audio_file.write_bytes(b"fake-audio-content")

    mock_redis = MagicMock()
    mock_redis.get.return_value = None
    monkeypatch.setattr(tasks, "get_sync_redis", lambda: mock_redis)

    media_result = MediaResult(
        media_type="audio",
        file_path=str(audio_file),
        title="Sweden",
        performer="C418",
        duration=216,
    )
    monkeypatch.setattr(
        tasks, "extract_media_info", lambda url, max_height, temp_dir=None: media_result
    )

    mock_resp = MagicMock()
    mock_resp.ok = True
    mock_resp.json.return_value = {"ok": True, "result": {"audio": {"file_id": "file123"}}}
    mock_post = MagicMock(return_value=mock_resp)
    monkeypatch.setattr(tasks.requests, "post", mock_post)

    result = process_media_url(
        chat_id=100,
        reply_to_message_id=200,
        url="https://music.youtube.com/watch?v=abc",
        quality=1080,
    )

    assert result is True

    send_audio_calls = [
        c for c in mock_post.call_args_list if c.args[0].endswith("/sendAudio")
    ]
    assert len(send_audio_calls) == 1
    send_audio_call = send_audio_calls[0]
    assert send_audio_call.kwargs["data"]["title"] == "Sweden"
    assert send_audio_call.kwargs["data"]["performer"] == "C418"
    assert send_audio_call.kwargs["data"]["duration"] == 216
    assert "audio" in send_audio_call.kwargs["files"]

    cache_set_calls = [
        c
        for c in mock_redis.set.call_args_list
        if c.kwargs.get("ex") == 604800 and not c.kwargs.get("nx")
    ]
    assert len(cache_set_calls) == 1
    set_args, set_kwargs = cache_set_calls[0]
    assert set_kwargs["ex"] == 604800
    saved_cache = json.loads(set_args[1])
    assert saved_cache["media_type"] == "audio"
    assert saved_cache["file_id"] == "file123"
    assert saved_cache["title"] == "Sweden"
    assert saved_cache["performer"] == "C418"
    assert saved_cache["duration"] == 216

    assert not audio_file.exists()

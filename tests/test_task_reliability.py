import json
import os
from unittest.mock import MagicMock

import pytest
import requests
from celery.exceptions import SoftTimeLimitExceeded
from pydantic import SecretStr

from vivido.celery_worker import tasks
from vivido.core.constants import VIDEO_QUALITY_VERSION
from vivido.extractor.exceptions import MediaLimitError
from vivido.schemas import MediaResult

BOT_TOKEN_VALUE = "1234567890:SECRET_TOKEN_XYZ"


def _make_response(ok=True, status_code=200, payload=None):
    resp = MagicMock()
    resp.ok = ok
    resp.status_code = status_code
    if payload is None:
        payload = {"ok": True, "result": {}} if ok else {"ok": False}
    resp.json.return_value = payload
    return resp


def _make_redis_mock(lock_acquired=True, cache_values=None):
    mock_redis = MagicMock()
    if cache_values is not None:
        mock_redis.get.side_effect = list(cache_values)
    else:
        mock_redis.get.return_value = None

    def fake_set(key, value, **kwargs):
        if kwargs.get("nx"):
            return lock_acquired
        return True

    mock_redis.set.side_effect = fake_set
    mock_redis.eval.return_value = 1
    mock_redis.delete.return_value = 1
    return mock_redis


@pytest.fixture
def base_setup(monkeypatch):
    monkeypatch.setattr(tasks.settings, "bot_token", SecretStr(BOT_TOKEN_VALUE))

    mock_redis = _make_redis_mock()
    monkeypatch.setattr(tasks, "get_sync_redis", lambda: mock_redis)

    sleeps = []
    monkeypatch.setattr("time.sleep", lambda seconds: sleeps.append(seconds))

    retry_mock = MagicMock()
    monkeypatch.setattr(tasks.process_media_url, "retry", retry_mock)

    return {"redis": mock_redis, "sleeps": sleeps, "retry": retry_mock}


def _calls_to(mock_post, endpoint):
    return [c for c in mock_post.call_args_list if c.args[0].endswith(f"/{endpoint}")]


def test_token_not_leaked_to_logs_on_network_error(monkeypatch, tmp_path, base_setup):
    video_file = tmp_path / "video.mp4"
    video_file.write_bytes(b"video-bytes")

    media_result = MediaResult(media_type="video", file_path=str(video_file))
    extract_calls = []

    def fake_extract(url, max_height=1080, temp_dir=None):
        extract_calls.append((url, max_height, temp_dir))
        return media_result

    monkeypatch.setattr(tasks, "extract_media_info", fake_extract)

    def fake_post(url, **kwargs):
        if url.endswith("/sendVideo"):
            raise requests.ConnectionError(
                f"Max retries exceeded with url: /bot{BOT_TOKEN_VALUE}/sendVideo "
                f"(Caused by NewConnectionError('https://api.telegram.org/bot{BOT_TOKEN_VALUE}/...'))"
            )
        return _make_response(ok=True, status_code=200, payload={"ok": True})

    mock_post = MagicMock(side_effect=fake_post)
    monkeypatch.setattr(tasks.requests, "post", mock_post)

    captured_logs = []
    logged_args = []

    sink_id = tasks.logger.add(lambda msg: captured_logs.append(str(msg)), level="DEBUG")

    orig_warning = tasks.logger.warning
    orig_error = tasks.logger.error

    def spy_warning(*args, **kwargs):
        logged_args.extend(str(a) for a in args)
        logged_args.append(repr(kwargs))
        return orig_warning(*args, **kwargs)

    def spy_error(*args, **kwargs):
        logged_args.extend(str(a) for a in args)
        logged_args.append(repr(kwargs))
        return orig_error(*args, **kwargs)

    monkeypatch.setattr(tasks.logger, "warning", spy_warning)
    monkeypatch.setattr(tasks.logger, "error", spy_error)

    try:
        result = tasks.process_media_url(
            chat_id=100,
            reply_to_message_id=200,
            url="https://youtube.com/shorts/abc",
            quality=1080,
        )
    finally:
        tasks.logger.remove(sink_id)

    assert result is False
    # Файл скачан один раз, self.retry не вызывается
    assert len(extract_calls) == 1
    base_setup["retry"].assert_not_called()

    # sendVideo ретраится (3 попытки), затем пользователю уходит уведомление через sendMessage
    assert len(_calls_to(mock_post, "sendVideo")) == 3
    send_messages = _calls_to(mock_post, "sendMessage")
    assert len(send_messages) == 1
    assert len(base_setup["sleeps"]) == 2

    # Ни в одном логе нет токена (ни целиком, ни внутри bot<token>)
    all_log_text = "\n".join(captured_logs + logged_args)
    assert BOT_TOKEN_VALUE not in all_log_text
    assert "SECRET_TOKEN_XYZ" not in all_log_text
    assert "1234567890" not in all_log_text

    # В чат тоже не утекает токен
    for call in send_messages:
        assert BOT_TOKEN_VALUE not in str(call.kwargs)
        assert "SECRET_TOKEN_XYZ" not in str(call.kwargs)

    # Утилита маскирует и свой, и чужой токен в URL
    assert (
        tasks._redact_sensitive(f"https://api.telegram.org/bot{BOT_TOKEN_VALUE}/sendVideo")
        == "https://api.telegram.org/bot***/sendVideo"
    )
    assert tasks._redact_sensitive("failed url /bot998877:Other_Secret-Key/sendPhoto") == (
        "failed url /bot***/sendPhoto"
    )
    assert not video_file.exists()


def test_retry_on_429_does_not_redownload_and_cleans_temp(
    monkeypatch, tmp_path, base_setup
):
    video_file = tmp_path / "clip.mp4"
    video_file.write_bytes(b"fake-video")

    captured_dirs = []
    extract_calls = []

    def fake_extract(url, max_height=1080, temp_dir=None):
        extract_calls.append(temp_dir)
        captured_dirs.append(temp_dir)
        os.makedirs(temp_dir, exist_ok=True)
        with open(os.path.join(temp_dir, "clip.mp4.part"), "wb") as f:
            f.write(b"partial-download")
        return MediaResult(media_type="video", file_path=str(video_file))

    monkeypatch.setattr(tasks, "extract_media_info", fake_extract)

    send_video_attempts = []

    def fake_post(url, **kwargs):
        if url.endswith("/sendVideo"):
            send_video_attempts.append(kwargs)
            if len(send_video_attempts) == 1:
                return _make_response(
                    ok=False,
                    status_code=429,
                    payload={
                        "ok": False,
                        "description": "Too Many Requests: retry later",
                        "parameters": {"retry_after": 1},
                    },
                )
            return _make_response(
                ok=True,
                status_code=200,
                payload={"ok": True, "result": {"video": {"file_id": "video_file_id_123"}}},
            )
        return _make_response(ok=True, status_code=200, payload={"ok": True})

    mock_post = MagicMock(side_effect=fake_post)
    monkeypatch.setattr(tasks.requests, "post", mock_post)

    result = tasks.process_media_url(
        chat_id=100,
        reply_to_message_id=200,
        url="https://youtube.com/shorts/abc",
        quality=720,
    )

    assert result is True
    assert len(extract_calls) == 1
    assert len(send_video_attempts) == 2
    assert len(base_setup["sleeps"]) == 1
    assert base_setup["sleeps"][0] >= 1

    # payload содержит allow_sending_without_reply
    assert send_video_attempts[1]["data"]["allow_sending_without_reply"] == "true"

    # Файл, частичные файлы и временная папка удалены
    assert not video_file.exists()
    assert captured_dirs[0] is not None
    assert not os.path.exists(captured_dirs[0])

    # Кэш сохранён с ex=604800
    cache_sets = [
        c
        for c in base_setup["redis"].set.call_args_list
        if c.kwargs.get("ex") == 604800 and not c.kwargs.get("nx")
    ]
    assert len(cache_sets) == 1
    saved = json.loads(cache_sets[0].args[1])
    assert saved["file_id"] == "video_file_id_123"
    base_setup["retry"].assert_not_called()


def test_network_request_exception_retries_then_notifies(monkeypatch, tmp_path, base_setup):
    audio_file = tmp_path / "track.m4a"
    audio_file.write_bytes(b"audio")

    extract_calls = []

    def fake_extract(url, max_height=1080, temp_dir=None):
        extract_calls.append(1)
        return MediaResult(media_type="audio", file_path=str(audio_file))

    monkeypatch.setattr(tasks, "extract_media_info", fake_extract)

    def fake_post(url, **kwargs):
        if url.endswith("/sendAudio"):
            raise requests.Timeout(f"Read timed out for bot{BOT_TOKEN_VALUE}")
        return _make_response(ok=True, status_code=200, payload={"ok": True})

    mock_post = MagicMock(side_effect=fake_post)
    monkeypatch.setattr(tasks.requests, "post", mock_post)

    result = tasks.process_media_url(
        chat_id=1, reply_to_message_id=2, url="https://music.youtube.com/watch?v=1"
    )

    assert result is False
    assert len(extract_calls) == 1
    assert len(_calls_to(mock_post, "sendAudio")) == 3
    assert len(base_setup["sleeps"]) == 2
    send_messages = _calls_to(mock_post, "sendMessage")
    assert len(send_messages) == 1
    assert "сетевой ошибки" in send_messages[0].kwargs["data"]["text"]
    for call in mock_post.call_args_list:
        assert BOT_TOKEN_VALUE not in str(call.kwargs.get("data", {}))
    assert not audio_file.exists()


def test_permanent_telegram_400_is_not_retried(monkeypatch, tmp_path, base_setup):
    video_file = tmp_path / "bad.mp4"
    video_file.write_bytes(b"fake-video")

    captured_dirs = []
    extract_calls = []

    def fake_extract(url, max_height=1080, temp_dir=None):
        extract_calls.append(1)
        captured_dirs.append(temp_dir)
        return MediaResult(
            media_type="video", file_path=str(video_file), caption="<b>bad</b>"
        )

    monkeypatch.setattr(tasks, "extract_media_info", fake_extract)

    def fake_post(url, **kwargs):
        if url.endswith("/sendVideo"):
            return _make_response(
                ok=False,
                status_code=400,
                payload={"ok": False, "description": "Bad Request: can't parse entities"},
            )
        return _make_response(ok=True, status_code=200, payload={"ok": True})

    mock_post = MagicMock(side_effect=fake_post)
    monkeypatch.setattr(tasks.requests, "post", mock_post)

    result = tasks.process_media_url(
        chat_id=100, reply_to_message_id=200, url="https://tiktok.com/v/123"
    )

    assert result is False
    assert len(extract_calls) == 1
    assert len(_calls_to(mock_post, "sendVideo")) == 1
    assert len(base_setup["sleeps"]) == 0

    send_messages = _calls_to(mock_post, "sendMessage")
    assert len(send_messages) == 1
    msg_data = send_messages[0].kwargs["data"]
    assert "Telegram не смог принять медиа" in msg_data["text"]
    assert "can't parse entities" in msg_data["text"]
    assert "parse_mode" not in msg_data
    assert msg_data["allow_sending_without_reply"] == "true"

    assert not video_file.exists()
    assert not os.path.exists(captured_dirs[0])
    base_setup["retry"].assert_not_called()


def test_extract_returns_none_notifies_user(monkeypatch, base_setup):
    extract_calls = []
    captured_dirs = []

    def fake_extract(url, max_height=1080, temp_dir=None):
        extract_calls.append(1)
        captured_dirs.append(temp_dir)
        return None

    monkeypatch.setattr(tasks, "extract_media_info", fake_extract)
    mock_post = MagicMock(
        return_value=_make_response(ok=True, status_code=200, payload={"ok": True})
    )
    monkeypatch.setattr(tasks.requests, "post", mock_post)

    result = tasks.process_media_url(
        chat_id=42, reply_to_message_id=24, url="https://youtube.com/watch?v=missing"
    )

    assert result is False
    assert len(extract_calls) == 1
    assert len(base_setup["sleeps"]) == 0
    assert _calls_to(mock_post, "sendVideo") == []
    assert _calls_to(mock_post, "sendAudio") == []

    send_messages = _calls_to(mock_post, "sendMessage")
    assert len(send_messages) == 1
    assert "Не удалось скачать медиа" in send_messages[0].kwargs["data"]["text"]
    assert not os.path.exists(captured_dirs[0])


def test_media_limit_error_sends_user_message_and_cleans_temp(monkeypatch, base_setup):
    captured_dirs = []
    user_msg = "⏳ Длительность видео превышает лимит (максимум 20 минут)."

    def fake_extract(url, max_height=1080, temp_dir=None):
        captured_dirs.append(temp_dir)
        os.makedirs(temp_dir, exist_ok=True)
        with open(os.path.join(temp_dir, "partial.part"), "wb") as f:
            f.write(b"partial")
        raise MediaLimitError("duration limit exceeded", user_message=user_msg)

    monkeypatch.setattr(tasks, "extract_media_info", fake_extract)
    mock_post = MagicMock(
        return_value=_make_response(ok=True, status_code=200, payload={"ok": True})
    )
    monkeypatch.setattr(tasks.requests, "post", mock_post)

    result = tasks.process_media_url(
        chat_id=55, reply_to_message_id=66, url="https://youtube.com/watch?v=long"
    )

    assert result is False
    assert len(base_setup["sleeps"]) == 0
    send_messages = _calls_to(mock_post, "sendMessage")
    assert len(send_messages) == 1
    assert send_messages[0].kwargs["data"]["text"] == user_msg
    assert len(captured_dirs) == 1
    assert not os.path.exists(captured_dirs[0])
    base_setup["retry"].assert_not_called()


def test_redis_lock_skips_duplicate_without_downloading_or_releasing(monkeypatch, base_setup):
    busy_redis = _make_redis_mock(lock_acquired=False)
    monkeypatch.setattr(tasks, "get_sync_redis", lambda: busy_redis)

    extract_calls = []
    monkeypatch.setattr(
        tasks,
        "extract_media_info",
        lambda *args, **kwargs: extract_calls.append(1),
    )
    mock_post = MagicMock(
        return_value=_make_response(ok=True, status_code=200, payload={"ok": True})
    )
    monkeypatch.setattr(tasks.requests, "post", mock_post)

    result = tasks.process_media_url(
        chat_id=77, reply_to_message_id=88, url="https://youtube.com/shorts/dup"
    )

    assert result is False
    assert extract_calls == []
    assert mock_post.call_args_list == []
    busy_redis.eval.assert_not_called()
    busy_redis.delete.assert_not_called()


def test_double_check_cache_after_lock_sends_cached_without_extract(monkeypatch, base_setup):
    cached_payload = {
        "media_type": "video",
        "file_id": "cached_vid_file_id",
        "caption": "cached caption",
        "video_quality_version": VIDEO_QUALITY_VERSION,
    }
    redis_mock = _make_redis_mock(
        lock_acquired=True,
        cache_values=[None, json.dumps(cached_payload)],
    )
    monkeypatch.setattr(tasks, "get_sync_redis", lambda: redis_mock)

    extract_calls = []
    monkeypatch.setattr(
        tasks,
        "extract_media_info",
        lambda *args, **kwargs: extract_calls.append(1),
    )
    mock_post = MagicMock(
        return_value=_make_response(ok=True, status_code=200, payload={"ok": True})
    )
    monkeypatch.setattr(tasks.requests, "post", mock_post)

    result = tasks.process_media_url(
        chat_id=77,
        reply_to_message_id=88,
        url="https://youtube.com/shorts/already_done",
        quality=1080,
    )

    assert result is True
    assert extract_calls == []
    assert len(_calls_to(mock_post, "sendVideo")) == 1
    assert _calls_to(mock_post, "sendMessage") == []
    sent_data = _calls_to(mock_post, "sendVideo")[0].kwargs["data"]
    assert sent_data["video"] == "cached_vid_file_id"
    assert sent_data["allow_sending_without_reply"] == "true"

    # Свой лок снят через Lua compare-and-delete
    assert redis_mock.eval.called
    eval_call = redis_mock.eval.call_args
    assert eval_call.args[1] == 1
    assert eval_call.args[2].endswith(":lock")


def test_cache_does_not_send_video_from_previous_quality_policy(monkeypatch):
    mock_post = MagicMock()
    monkeypatch.setattr(tasks.requests, "post", mock_post)
    cached = json.dumps({"media_type": "video", "file_id": "old_video"})

    assert not tasks._send_cached_media(cached, 77, 88, "token", "{}")
    mock_post.assert_not_called()


def test_file_larger_than_50mb_not_sent(monkeypatch, tmp_path, base_setup):
    video_file = tmp_path / "huge.mp4"
    video_file.write_bytes(b"tiny-content-on-disk")

    real_getsize = os.path.getsize

    def fake_getsize(path):
        if os.fspath(path) == str(video_file):
            return 50 * 1024 * 1024 + 1
        return real_getsize(path)

    monkeypatch.setattr(tasks.os.path, "getsize", fake_getsize)

    captured_dirs = []

    def fake_extract(url, max_height=1080, temp_dir=None):
        captured_dirs.append(temp_dir)
        return MediaResult(media_type="video", file_path=str(video_file))

    monkeypatch.setattr(tasks, "extract_media_info", fake_extract)

    mock_post = MagicMock(
        return_value=_make_response(ok=True, status_code=200, payload={"ok": True})
    )
    monkeypatch.setattr(tasks.requests, "post", mock_post)

    result = tasks.process_media_url(
        chat_id=90, reply_to_message_id=91, url="https://youtube.com/watch?v=huge"
    )

    assert result is False
    assert _calls_to(mock_post, "sendVideo") == []
    assert len(base_setup["sleeps"]) == 0

    send_messages = _calls_to(mock_post, "sendMessage")
    assert len(send_messages) == 1
    assert "50 МБ" in send_messages[0].kwargs["data"]["text"]

    assert not video_file.exists()
    assert not os.path.exists(captured_dirs[0])


def test_soft_time_limit_exceeded_notifies_and_cleans_temp(monkeypatch, base_setup):
    captured_dirs = []

    def fake_extract(url, max_height=1080, temp_dir=None):
        captured_dirs.append(temp_dir)
        os.makedirs(temp_dir, exist_ok=True)
        with open(os.path.join(temp_dir, "download.part"), "wb") as f:
            f.write(b"unfinished")
        raise SoftTimeLimitExceeded()

    monkeypatch.setattr(tasks, "extract_media_info", fake_extract)

    mock_post = MagicMock(
        return_value=_make_response(ok=True, status_code=200, payload={"ok": True})
    )
    monkeypatch.setattr(tasks.requests, "post", mock_post)

    result = tasks.process_media_url(
        chat_id=101, reply_to_message_id=102, url="https://youtube.com/watch?v=slow"
    )

    assert result is False
    assert len(base_setup["sleeps"]) == 0
    assert _calls_to(mock_post, "sendVideo") == []

    send_messages = _calls_to(mock_post, "sendMessage")
    assert len(send_messages) == 1
    assert "слишком много времени" in send_messages[0].kwargs["data"]["text"]
    assert len(captured_dirs) == 1
    assert not os.path.exists(captured_dirs[0])
    base_setup["retry"].assert_not_called()


def test_celery_task_time_limits_and_ignore_result_configured():
    assert tasks.process_media_url.soft_time_limit == 240
    assert tasks.process_media_url.time_limit == 300
    assert tasks.process_media_url.ignore_result is True
    assert tasks.celery_app.conf.task_time_limit == 300
    assert tasks.celery_app.conf.task_soft_time_limit == 240
    assert tasks.celery_app.conf.task_ignore_result is True

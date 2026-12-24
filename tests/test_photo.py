import json
import re
from unittest.mock import MagicMock

import pytest
import requests

from vivido.extractor.exceptions import MediaLimitError
from vivido.extractor.media import extract_media_info
from vivido.extractor.photo import (
    extract_photo_info,
    extract_twitter_photos,
    extract_youtube_post,
)
from vivido.schemas import MediaResult

BROKEN_ENTITY_RE = re.compile(r"&(?!(amp|lt|gt|quot|#x27);)")


def _resp(ok=True, payload=None, content=b"", text="", status_code=200):
    m = MagicMock()
    m.ok = ok
    m.status_code = status_code
    m.content = content
    m.text = text
    m.json.return_value = payload if payload is not None else {}
    return m


def _tweet_payload(photo_count: int, name="Author", text="Tweet text") -> dict:
    return {
        "tweet": {
            "author": {"name": name, "screen_name": "author"},
            "text": text,
            "media": {
                "photos": [
                    {"url": f"https://pbs.twimg.com/media/img_{i}.jpg"}
                    for i in range(photo_count)
                ]
            },
        }
    }


def test_twitter_photos_cleans_already_downloaded_files_on_error(monkeypatch, tmp_path):
    url = "https://x.com/someuser/status/1234567890123456789"
    payload = _tweet_payload(4)
    download_calls: list[str] = []

    def fake_get(target_url, **_kwargs):
        if "api.fxtwitter.com" in target_url:
            return _resp(ok=True, payload=payload)

        download_calls.append(target_url)
        if target_url.endswith("img_0.jpg"):
            # Убедимся после записи, что файл действительно лежал на диске
            return _resp(ok=True, content=b"first-photo-bytes")
        if target_url.endswith("img_1.jpg"):
            # К моменту падения второго фото первое уже сохранено на диск
            assert len(list(tmp_path.iterdir())) == 1
            raise requests.ConnectionError("connection reset while downloading photo 2")
        return _resp(ok=True, content=b"other")

    monkeypatch.setattr("vivido.extractor.photo.requests.get", fake_get)

    result = extract_twitter_photos(url, temp_dir=str(tmp_path))

    assert result is None
    assert len(download_calls) == 2
    assert list(tmp_path.iterdir()) == []


def test_twitter_photos_limits_album_to_10(monkeypatch, tmp_path):
    url = "https://twitter.com/someuser/status/1234567890123456789"
    payload = _tweet_payload(15)
    downloaded_urls: list[str] = []

    def fake_get(target_url, **_kwargs):
        if "api.fxtwitter.com" in target_url:
            return _resp(ok=True, payload=payload)
        downloaded_urls.append(target_url)
        return _resp(ok=True, content=b"img")

    monkeypatch.setattr("vivido.extractor.photo.requests.get", fake_get)

    result = extract_twitter_photos(url, temp_dir=str(tmp_path))

    assert result is not None
    assert result.media_type == "photos"
    assert len(result.file_paths) <= 10
    assert len(result.file_paths) == 10
    assert len(downloaded_urls) == 10
    assert result.file_path == result.file_paths[0]
    for p in result.file_paths:
        with open(p, "rb") as f:
            assert f.read() == b"img"


def test_twitter_photos_cleans_up_on_non_200(monkeypatch, tmp_path):
    url = "https://x.com/user/status/999"

    def fake_get(target_url, **_kwargs):
        if "api.fxtwitter.com" in target_url:
            return _resp(ok=True, payload=_tweet_payload(3))
        return _resp(ok=False, status_code=404)

    monkeypatch.setattr("vivido.extractor.photo.requests.get", fake_get)

    assert extract_twitter_photos(url, temp_dir=str(tmp_path)) is None
    assert list(tmp_path.iterdir()) == []


def test_twitter_photos_caption_safe_truncation(monkeypatch, tmp_path):
    url = "https://x.com/user/status/555"
    payload = _tweet_payload(
        1,
        name="<b>Name & Co</b>" * 200,
        text="Текст с & амперсандами и <тегами> \"кавычками\" " * 300,
    )

    def fake_get(target_url, **_kwargs):
        if "api.fxtwitter.com" in target_url:
            return _resp(ok=True, payload=payload)
        return _resp(ok=True, content=b"img")

    monkeypatch.setattr("vivido.extractor.photo.requests.get", fake_get)

    result = extract_twitter_photos(url, temp_dir=str(tmp_path))

    assert result is not None
    assert len(result.caption) <= 1024
    assert result.caption.endswith("</blockquote>")
    assert result.caption.count("<blockquote>") == result.caption.count("</blockquote>") == 1
    assert BROKEN_ENTITY_RE.search(result.caption) is None


def _youtube_post_html(photo_count: int) -> str:
    images = [
        {
            "backstageImageRenderer": {
                "image": {
                    "thumbnails": [
                        {"url": f"https://yt3.ggpht.com/img{i}=s72-c-k"},
                        {"url": f"https://yt3.ggpht.com/img{i}=s288-c-k"},
                    ]
                }
            }
        }
        for i in range(photo_count)
    ]
    initial_data = {
        "contents": {
            "twoColumnBrowseResultsRenderer": {
                "tabs": [
                    {
                        "tabRenderer": {
                            "content": {
                                "sectionListRenderer": {
                                    "contents": [
                                        {
                                            "itemSectionRenderer": {
                                                "contents": [
                                                    {
                                                        "backstagePostThreadRenderer": {
                                                            "post": {
                                                                "backstagePostRenderer": {
                                                                    "authorText": {
                                                                        "runs": [{"text": "Channel & Name"}]
                                                                    },
                                                                    "contentText": {
                                                                        "runs": [
                                                                            {"text": "Пост & описание " * 200}
                                                                        ]
                                                                    },
                                                                    "backstageAttachment": {
                                                                        "postMultiImageRenderer": {
                                                                            "images": images
                                                                        }
                                                                    },
                                                                }
                                                            }
                                                        }
                                                    }
                                                ]
                                            }
                                        }
                                    ]
                                }
                            }
                        }
                    }
                ]
            }
        }
    }
    return f"<script>var ytInitialData = {json.dumps(initial_data)};</script>"


def test_youtube_post_limits_to_10_photos_and_safe_caption(monkeypatch, tmp_path):
    url = "https://www.youtube.com/post/Ugkxy123"
    html_text = _youtube_post_html(14)
    image_urls: list[str] = []

    def fake_get(target_url, **_kwargs):
        if "youtube.com/post/" in target_url:
            return _resp(ok=True, text=html_text)
        image_urls.append(target_url)
        return _resp(ok=True, content=b"yt-img")

    monkeypatch.setattr("vivido.extractor.photo.requests.get", fake_get)

    result = extract_youtube_post(url, temp_dir=str(tmp_path))

    assert result is not None
    assert result.media_type == "photos"
    assert len(result.file_paths) == 10
    assert len(image_urls) == 10
    assert all(u.endswith("=s0") for u in image_urls)
    assert len(result.caption) <= 1024
    assert result.caption.endswith("</blockquote>")
    assert BROKEN_ENTITY_RE.search(result.caption) is None

    # extract_photo_info делегирует в extract_youtube_post с пробросом temp_dir
    captured: dict = {}

    def fake_yt_post(u, temp_dir=None):
        captured["url"] = u
        captured["temp_dir"] = temp_dir
        return result

    monkeypatch.setattr("vivido.extractor.photo.extract_youtube_post", fake_yt_post)
    assert extract_photo_info(url, temp_dir=str(tmp_path)) is result
    assert captured == {"url": url, "temp_dir": str(tmp_path)}


def test_media_info_youtube_post_goes_directly_to_photo(monkeypatch, tmp_path):
    expected = MediaResult(media_type="photo", file_path=str(tmp_path / "p.jpg"))
    mock_photo = MagicMock(return_value=expected)
    mock_video = MagicMock()
    mock_audio = MagicMock()

    monkeypatch.setattr("vivido.extractor.media.extract_photo_info", mock_photo)
    monkeypatch.setattr("vivido.extractor.media.extract_video_info", mock_video)
    monkeypatch.setattr("vivido.extractor.media.extract_audio_info", mock_audio)

    for url in (
        "https://www.youtube.com/post/Ugkxy123",
        "https://youtube.com/post/Ugkxy456",
        "https://m.youtube.com/channel/UC1234567890/community",
    ):
        mock_photo.reset_mock()
        result = extract_media_info(url, max_height=720, temp_dir=str(tmp_path))
        assert result is expected
        mock_photo.assert_called_once_with(url=url, temp_dir=str(tmp_path))
        mock_video.assert_not_called()
        mock_audio.assert_not_called()

    # Если фото в посте не нашлись — возвращаем None без запуска видео
    mock_photo.return_value = None
    assert extract_media_info("https://www.youtube.com/post/Ugkxy789") is None
    mock_video.assert_not_called()


def test_media_info_propagates_media_limit_error_without_photo_fallback(monkeypatch):
    err = MediaLimitError("video duration limit exceeded", user_message="⏳ Лимит")
    mock_video = MagicMock(side_effect=err)
    mock_photo = MagicMock()
    mock_audio = MagicMock()

    monkeypatch.setattr("vivido.extractor.media.extract_video_info", mock_video)
    monkeypatch.setattr("vivido.extractor.media.extract_photo_info", mock_photo)
    monkeypatch.setattr("vivido.extractor.media.extract_audio_info", mock_audio)

    with pytest.raises(MediaLimitError) as exc_info:
        extract_media_info("https://www.youtube.com/shorts/abcdefghijk", temp_dir="/tmp/job")

    assert exc_info.value is err
    mock_photo.assert_not_called()
    mock_audio.assert_not_called()


def test_media_info_tiktok_username_music_youtube_not_treated_as_audio(monkeypatch):
    url = "https://www.tiktok.com/@music.youtube.com/video/7123456789012345678"
    video_res = MediaResult(media_type="video", file_path="/tmp/v.mp4")
    mock_audio = MagicMock()
    mock_video = MagicMock(return_value=video_res)
    mock_photo = MagicMock()

    monkeypatch.setattr("vivido.extractor.media.extract_audio_info", mock_audio)
    monkeypatch.setattr("vivido.extractor.media.extract_video_info", mock_video)
    monkeypatch.setattr("vivido.extractor.media.extract_photo_info", mock_photo)

    result = extract_media_info(url, max_height=1080, temp_dir="/tmp/job")

    assert result is video_res
    mock_audio.assert_not_called()
    mock_video.assert_called_once_with(url=url, max_height=1080, temp_dir="/tmp/job")
    mock_photo.assert_not_called()


def test_media_info_audio_routing_by_hostname_and_video_to_photo_fallback(monkeypatch):
    audio_res = MediaResult(media_type="audio", file_path="/tmp/a.m4a")
    mock_audio = MagicMock(return_value=audio_res)
    mock_video = MagicMock(return_value=None)
    photo_res = MediaResult(media_type="photo", file_path="/tmp/p.jpg")
    mock_photo = MagicMock(return_value=photo_res)

    monkeypatch.setattr("vivido.extractor.media.extract_audio_info", mock_audio)
    monkeypatch.setattr("vivido.extractor.media.extract_video_info", mock_video)
    monkeypatch.setattr("vivido.extractor.media.extract_photo_info", mock_photo)

    for url in (
        "https://music.youtube.com/watch?v=abc",
        "https://soundcloud.com/artist/track",
        "https://on.soundcloud.com/abcdef",
    ):
        mock_audio.reset_mock()
        assert extract_media_info(url, temp_dir="/tmp/job") is audio_res
        mock_audio.assert_called_once_with(url, temp_dir="/tmp/job")
        mock_video.assert_not_called()

    # TikTok с username @soundcloud.com тоже не должен уходить в аудио
    mock_audio.reset_mock()
    tiktok_url = "https://www.tiktok.com/@soundcloud.com/video/1234567890"
    assert extract_media_info(tiktok_url, temp_dir="/tmp/job") is photo_res
    mock_audio.assert_not_called()
    mock_video.assert_called_once_with(url=tiktok_url, max_height=1080, temp_dir="/tmp/job")
    mock_photo.assert_called_once_with(url=tiktok_url, temp_dir="/tmp/job")

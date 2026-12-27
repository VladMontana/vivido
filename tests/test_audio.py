from pathlib import Path
from unittest.mock import MagicMock

from vivido.extractor.audio import extract_audio_info


def test_extract_audio_info_splits_artist_title_and_strips_official_video(monkeypatch, tmp_path):
    monkeypatch.setattr("tempfile.gettempdir", lambda: str(tmp_path))

    captured_opts: dict = {}
    mock_ydl = MagicMock()
    mock_ydl.extract_info.return_value = {
        "title": "C418 - Sweden [Official Video]",
        "duration": 215,
        "thumbnail": "https://example.com/cover.jpg",
    }

    def fake_download(_urls: list[str]) -> None:
        outtmpl = captured_opts["outtmpl"]
        audio_path = Path(outtmpl.replace("%(ext)s", "m4a"))
        audio_path.write_bytes(b"fake-m4a-data")

    mock_ydl.download.side_effect = fake_download

    mock_cm = MagicMock()
    mock_cm.__enter__.return_value = mock_ydl
    mock_cm.__exit__.return_value = False

    def fake_youtube_dl(opts: dict):
        captured_opts.update(opts)
        return mock_cm

    mock_resp = MagicMock()
    mock_resp.ok = True
    mock_resp.content = b"fake-jpg-data"
    mock_requests_get = MagicMock(return_value=mock_resp)

    monkeypatch.setattr("vivido.extractor.audio.yt_dlp.YoutubeDL", fake_youtube_dl)
    monkeypatch.setattr("vivido.extractor.audio.requests.get", mock_requests_get)

    result = extract_audio_info("https://music.youtube.com/watch?v=aBkTkxKDduc")

    assert result is not None
    assert result.media_type == "audio"
    assert result.performer == "C418"
    assert result.uploader == "C418"
    assert result.title == "Sweden"
    assert result.duration == 215
    assert result.file_path is not None
    assert result.file_path.endswith(".m4a")
    assert result.thumbnail_path is not None
    assert Path(result.thumbnail_path).exists()
    mock_ydl.extract_info.assert_called_once_with(
        "https://music.youtube.com/watch?v=aBkTkxKDduc", download=False
    )
    mock_ydl.download.assert_called_once_with(["https://music.youtube.com/watch?v=aBkTkxKDduc"])
    assert captured_opts["postprocessors"] == [
        {"key": "FFmpegExtractAudio", "preferredcodec": "m4a"}
    ]


def test_extract_audio_info_exceeding_max_duration_returns_none_without_download(
    monkeypatch, tmp_path
):
    monkeypatch.setattr("tempfile.gettempdir", lambda: str(tmp_path))

    mock_ydl = MagicMock()
    mock_ydl.extract_info.return_value = {
        "title": "Long Mix",
        "duration": 1500,
    }

    mock_cm = MagicMock()
    mock_cm.__enter__.return_value = mock_ydl
    mock_cm.__exit__.return_value = False

    monkeypatch.setattr("vivido.extractor.audio.yt_dlp.YoutubeDL", lambda _opts: mock_cm)

    result = extract_audio_info("https://music.youtube.com/watch?v=long", max_duration_sec=1200)

    assert result is None
    mock_ydl.extract_info.assert_called_once_with(
        "https://music.youtube.com/watch?v=long", download=False
    )
    mock_ydl.download.assert_not_called()
    assert list(tmp_path.iterdir()) == []

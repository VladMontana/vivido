import html
import json
import os
import re
import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
import yt_dlp
from yt_dlp.utils import DownloadError

from vivido.extractor.exceptions import MediaLimitError
from vivido.extractor.video import _build_video_caption, extract_video_info

SHORTS_URL = "https://www.youtube.com/shorts/abcdefghijk?si=test"
VIDEO_URL = "https://www.tiktok.com/@user/video/7123456789012345678"
BROKEN_ENTITY_RE = re.compile(r"&(?!(amp|lt|gt|quot|#x27);)")


def _patch_ydl(monkeypatch, info, download_side_effect=None, captured_opts=None):
    if captured_opts is None:
        captured_opts = {}
    mock_ydl = MagicMock()
    mock_ydl.extract_info.return_value = info
    if download_side_effect is not None:
        mock_ydl.download.side_effect = download_side_effect

    mock_cm = MagicMock()
    mock_cm.__enter__.return_value = mock_ydl
    mock_cm.__exit__.return_value = False

    def fake_youtube_dl(opts: dict):
        captured_opts.update(opts)
        return mock_cm

    monkeypatch.setattr("vivido.extractor.video.yt_dlp.YoutubeDL", fake_youtube_dl)
    monkeypatch.setattr("vivido.extractor.video.find_cookie_file", lambda: None)
    return mock_ydl, captured_opts


def _write_source_mp4(captured_opts: dict, data: bytes = b"source-video") -> str:
    src = Path(captured_opts["outtmpl"].replace("%(ext)s", "mp4"))
    src.write_bytes(data)
    return str(src)


def _mock_ffprobe_ffmpeg(monkeypatch, streams: list[dict], ffmpeg_returncode: int = 0):
    commands: list[list[str]] = []
    run_kwargs: list[dict] = []

    def fake_run(cmd, **kwargs):
        commands.append(list(cmd))
        run_kwargs.append(kwargs)
        if cmd[0] == "ffprobe":
            return SimpleNamespace(
                returncode=0,
                stdout=json.dumps({"streams": streams}),
                stderr="",
            )
        if cmd[0] == "ffmpeg":
            if ffmpeg_returncode == 0:
                Path(cmd[-1]).write_bytes(b"normalized-mp4-bytes")
            return SimpleNamespace(
                returncode=ffmpeg_returncode,
                stdout="",
                stderr="error output " * 100 if ffmpeg_returncode != 0 else "",
            )
        raise AssertionError(f"Unexpected subprocess command: {cmd}")

    monkeypatch.setattr("vivido.extractor.video.subprocess.run", fake_run)
    return commands, run_kwargs


def test_duration_limit_raises_media_limit_error_without_download(monkeypatch, tmp_path):
    mock_ydl, captured_opts = _patch_ydl(
        monkeypatch, {"title": "Very long video", "duration": 1200}
    )

    with pytest.raises(MediaLimitError) as exc_info:
        extract_video_info(VIDEO_URL, max_duration_sec=600, temp_dir=str(tmp_path))

    assert "10" in exc_info.value.user_message
    assert exc_info.value.user_message.startswith("⏳")
    mock_ydl.extract_info.assert_called_once_with(VIDEO_URL, download=False)
    mock_ydl.download.assert_not_called()
    assert "max_filesize" not in captured_opts
    assert list(tmp_path.iterdir()) == []


def test_none_info_returns_none_without_download(monkeypatch, tmp_path):
    mock_ydl, _ = _patch_ydl(monkeypatch, None)

    result = extract_video_info(VIDEO_URL, temp_dir=str(tmp_path))

    assert result is None
    mock_ydl.download.assert_not_called()
    assert list(tmp_path.iterdir()) == []


def test_lux_recovers_download_failure_and_normalizes_vertical_video(monkeypatch, tmp_path):
    monkeypatch.setenv("LUX_FALLBACK_ENABLED", "true")
    captured_opts = {}

    def failing_download(_urls):
        Path(captured_opts["outtmpl"].replace("%(ext)s", "mp4.part")).write_bytes(b"partial")
        raise DownloadError("unable to download video data: HTTP Error 503: Service Unavailable")

    _patch_ydl(
        monkeypatch,
        {"duration": 12},
        download_side_effect=failing_download,
        captured_opts=captured_opts,
    )
    commands = []

    def fake_run(cmd, **_kwargs):
        commands.append(cmd)
        if cmd[0] == "ffprobe":
            return subprocess.CompletedProcess(cmd, 0, json.dumps({
                "format": {"duration": "12.5"},
                "streams": [
                    {
                        "codec_type": "video", "codec_name": "h264",
                        "width": 1080, "height": 1920, "pix_fmt": "yuv420p",
                    },
                    {"codec_type": "audio", "codec_name": "aac"},
                ],
            }), "")
        Path(cmd[-1]).write_bytes(b"normalized")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    def fake_lux(url, directory, max_height, max_bytes):
        assert url == "https://www.youtube.com/watch?v=abcdefghijk"
        assert max_height == 720 and max_bytes == 50 * 1024 * 1024
        assert list(tmp_path.iterdir()) == [directory]
        raw_video = directory / "video.mp4"
        raw_video.write_bytes(b"lux-source")
        return raw_video, "Lux <video>", True

    monkeypatch.setattr("vivido.extractor.video.download_lux_video", fake_lux)
    monkeypatch.setattr("vivido.extractor.video.shutil.which", lambda name: name)
    monkeypatch.setattr("vivido.extractor.video.subprocess.run", fake_run)

    result = extract_video_info(SHORTS_URL, max_height=720, temp_dir=str(tmp_path))

    assert result is not None
    assert result.duration == 12
    assert "Lux &lt;video&gt;" in result.caption
    assert (
        "scale=720:720:force_original_aspect_ratio=increase:force_divisible_by=2"
        in commands[1]
    )
    assert list(tmp_path.iterdir()) == [Path(result.file_path)]
    assert Path(result.file_path).read_bytes() == b"normalized"


@pytest.mark.parametrize(
    ("enabled", "url", "error"),
    [
        ("false", SHORTS_URL, "unable to extract initial data"),
        ("true", VIDEO_URL, "unable to extract initial data"),
        ("true", SHORTS_URL, "Unable to extract video: Private video"),
        ("true", SHORTS_URL, "HTTP Error 403: Forbidden"),
    ],
)
def test_lux_skips_ineligible_failures(monkeypatch, tmp_path, enabled, url, error):
    monkeypatch.setenv("LUX_FALLBACK_ENABLED", enabled)
    ydl, _ = _patch_ydl(monkeypatch, info={})
    ydl.extract_info.side_effect = DownloadError(error)
    lux_download = MagicMock()
    monkeypatch.setattr("vivido.extractor.video.download_lux_video", lux_download)

    assert extract_video_info(url, temp_dir=str(tmp_path)) is None
    lux_download.assert_not_called()


def test_lux_is_not_called_after_success_or_duration_limit(monkeypatch, tmp_path):
    monkeypatch.setenv("LUX_FALLBACK_ENABLED", "true")
    lux_download = MagicMock()
    monkeypatch.setattr("vivido.extractor.video.download_lux_video", lux_download)
    captured_opts = {}
    ydl, _ = _patch_ydl(
        monkeypatch,
        {"title": "Short", "duration": 10},
        download_side_effect=lambda _urls: _write_source_mp4(captured_opts),
        captured_opts=captured_opts,
    )
    _mock_ffprobe_ffmpeg(monkeypatch, [{"codec_type": "video", "codec_name": "h264"}])

    assert extract_video_info(SHORTS_URL, temp_dir=str(tmp_path)) is not None
    ydl.extract_info.return_value = {"duration": 601}
    with pytest.raises(MediaLimitError):
        extract_video_info(SHORTS_URL, temp_dir=str(tmp_path))
    lux_download.assert_not_called()


@pytest.mark.parametrize(
    ("quality", "portrait", "expected_format"),
    [(720, True, "hd"), (1080, True, "full"), (1080, False, "full")],
)
def test_yt_dlp_sorts_by_short_side(monkeypatch, tmp_path, quality, portrait, expected_format):
    real_youtube_dl = yt_dlp.YoutubeDL
    _, options = _patch_ydl(monkeypatch, info=None)
    extract_video_info(VIDEO_URL, max_height=quality, temp_dir=str(tmp_path))

    formats = []
    for format_id, short, long, codec in (
        ("sd", 480, 854, "avc1.4d401f"),
        ("hd", 720, 1280, "avc1.4d401f"),
        ("full", 1080, 1920, "vp9"),
        ("full-higher", 1440, 2560, "avc1.4d401f"),
    ):
        width, height = (short, long) if portrait else (long, short)
        formats.append({
            "format_id": format_id,
            "url": f"https://example.invalid/{format_id}.mp4",
            "ext": "mp4",
            "width": width,
            "height": height,
            "vcodec": codec,
            "acodec": "mp4a.40.2",
        })

    with real_youtube_dl(options) as ydl:
        info = ydl.process_video_result(
            {"id": "test", "title": "test", "formats": formats}, download=False
        )
    assert info["format_id"] == expected_format


def test_vp9_opus_is_transcoded_to_h264_aac_faststart(monkeypatch, tmp_path):
    src_holder: dict = {}
    captured_opts: dict = {}

    def fake_download(_urls: list[str]) -> None:
        src_holder["path"] = _write_source_mp4(captured_opts)

    mock_ydl, _ = _patch_ydl(
        monkeypatch,
        {
            "title": "VP9 clip",
            "uploader": "Creator",
            "description": "Description",
            "duration": 42.7,
            "vcodec": "vp9",
            "acodec": "opus",
        },
        download_side_effect=fake_download,
        captured_opts=captured_opts,
    )
    commands, run_kwargs = _mock_ffprobe_ffmpeg(
        monkeypatch,
        [
            {"codec_type": "video", "codec_name": "vp9"},
            {"codec_type": "audio", "codec_name": "opus"},
        ],
    )

    result = extract_video_info(VIDEO_URL, temp_dir=str(tmp_path))

    assert result is not None
    assert result.media_type == "video"
    assert result.file_path is not None and result.file_path.endswith(".mp4")
    assert result.file_paths == [result.file_path]
    assert Path(result.file_path).exists()
    assert result.duration == 42
    assert result.caption.endswith("</blockquote>")

    ffmpeg_calls = [c for c in commands if c[0] == "ffmpeg"]
    assert len(ffmpeg_calls) == 1
    cmd = ffmpeg_calls[0]
    assert "-nostdin" in cmd
    assert cmd[cmd.index("-c:v") + 1] == "libx264"
    assert cmd[cmd.index("-c:a") + 1] == "aac"
    assert cmd[cmd.index("-pix_fmt") + 1] == "yuv420p"
    assert cmd[cmd.index("-movflags") + 1] == "+faststart"
    assert "0:v:0" in cmd and "0:a?" in cmd
    assert "copy" not in cmd
    assert cmd[-1] == result.file_path

    # stdin защищён от чтения воркером
    ffmpeg_kwargs = [
        kw for c, kw in zip(commands, run_kwargs, strict=True) if c[0] == "ffmpeg"
    ][0]
    assert ffmpeg_kwargs.get("stdin") == subprocess.DEVNULL

    # исходник удалён, остался только финальный файл
    assert not Path(src_holder["path"]).exists()
    assert list(tmp_path.iterdir()) == [Path(result.file_path)]
    mock_ydl.download.assert_called_once_with([VIDEO_URL])


def test_h264_aac_remuxed_with_copy_without_reencode(monkeypatch, tmp_path):
    src_holder: dict = {}
    captured_opts: dict = {}

    def fake_download(_urls: list[str]) -> None:
        src_holder["path"] = _write_source_mp4(captured_opts)

    _patch_ydl(
        monkeypatch,
        {
            "title": "Already compatible",
            "uploader": "Author",
            "duration": 10,
            "vcodec": "h264",
            "acodec": "aac",
            "url": "https://cdn.example.com/video.mp4",
        },
        download_side_effect=fake_download,
        captured_opts=captured_opts,
    )
    commands, _ = _mock_ffprobe_ffmpeg(
        monkeypatch,
        [
            {"codec_type": "video", "codec_name": "h264"},
            {"codec_type": "audio", "codec_name": "aac"},
        ],
    )

    result = extract_video_info(VIDEO_URL, temp_dir=str(tmp_path))

    assert result is not None
    assert result.media_type == "video"
    assert result.file_path is not None and result.file_path.endswith(".mp4")
    assert Path(result.file_path).exists()
    assert result.caption == (
        "<b>Author</b> — Already compatible\n\n<blockquote>Already compatible</blockquote>"
    )

    cmd = next(c for c in commands if c[0] == "ffmpeg")
    assert cmd[cmd.index("-c") + 1] == "copy"
    assert "libx264" not in cmd
    assert cmd[cmd.index("-movflags") + 1] == "+faststart"
    assert "-nostdin" in cmd

    assert not Path(src_holder["path"]).exists()
    assert list(tmp_path.iterdir()) == [Path(result.file_path)]


def test_hevc_10bit_video_with_missing_audio_is_transcoded(monkeypatch, tmp_path):
    captured_opts: dict = {}

    def fake_download(_urls: list[str]) -> None:
        _write_source_mp4(captured_opts)

    _patch_ydl(
        monkeypatch,
        {"title": "HEVC", "duration": 20},
        download_side_effect=fake_download,
        captured_opts=captured_opts,
    )
    commands, _ = _mock_ffprobe_ffmpeg(
        monkeypatch, [{"codec_type": "video", "codec_name": "hevc"}]
    )

    result = extract_video_info(VIDEO_URL, temp_dir=str(tmp_path))

    assert result is not None
    cmd = next(c for c in commands if c[0] == "ffmpeg")
    assert cmd[cmd.index("-c:v") + 1] == "libx264"
    assert cmd[cmd.index("-pix_fmt") + 1] == "yuv420p"


def test_metadata_fallback_when_ffprobe_unavailable(monkeypatch, tmp_path):
    captured_opts: dict = {}

    def fake_download(_urls: list[str]) -> None:
        _write_source_mp4(captured_opts, b"av1-opus")

    _patch_ydl(
        monkeypatch,
        {
            "title": "AV1 fallback",
            "duration": 25,
            "vcodec": None,
            "acodec": None,
            "requested_formats": [
                {"vcodec": "av01.0.08M.10", "acodec": "none"},
                {"vcodec": "none", "acodec": "opus"},
            ],
        },
        download_side_effect=fake_download,
        captured_opts=captured_opts,
    )
    monkeypatch.setattr("vivido.extractor.video.shutil.which", lambda _name: None)

    commands: list[list[str]] = []

    def fake_ffmpeg_only(cmd, **_kwargs):
        commands.append(list(cmd))
        assert cmd[0] == "ffmpeg"
        Path(cmd[-1]).write_bytes(b"ok")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr("vivido.extractor.video.subprocess.run", fake_ffmpeg_only)

    result = extract_video_info(VIDEO_URL, temp_dir=str(tmp_path))

    assert result is not None
    assert len(commands) == 1  # ffprobe не вызывался, т.к. shutil.which вернул None
    cmd = commands[0]
    assert cmd[cmd.index("-c:v") + 1] == "libx264"
    assert cmd[cmd.index("-c:a") + 1] == "aac"


def test_probe_codecs_uses_requested_formats_fallback(monkeypatch):
    monkeypatch.setattr("vivido.extractor.video.shutil.which", lambda _name: None)
    from vivido.extractor.video import _probe_codecs

    vcodec, acodec = _probe_codecs(
        "missing.mp4",
        {
            "requested_formats": [
                {"vcodec": "av01.0.08M.10", "acodec": "none"},
                {"vcodec": "none", "acodec": "opus"},
            ]
        },
    )
    assert vcodec == "av01.0.08M.10"
    assert acodec == "opus"


def test_download_exception_cleans_part_files_and_returns_none(monkeypatch, tmp_path):
    captured_opts: dict = {}
    part_paths: list[Path] = []

    def failing_download(_urls: list[str]) -> None:
        part = Path(captured_opts["outtmpl"].replace("%(ext)s", "mp4.part"))
        part.write_bytes(b"partial-bytes")
        assert part.exists()
        part_paths.append(part)
        ytdl = Path(captured_opts["outtmpl"] + ".ytdl")
        ytdl.write_bytes(b"state")
        raise RuntimeError("network connection lost")

    _patch_ydl(
        monkeypatch,
        {"title": "Fails to download", "duration": 30},
        download_side_effect=failing_download,
        captured_opts=captured_opts,
    )

    result = extract_video_info(VIDEO_URL, temp_dir=str(tmp_path))

    assert result is None
    assert len(part_paths) == 1  # убеждаемся, что ошибка возникла после записи .part
    assert list(tmp_path.iterdir()) == []


def test_default_temp_dir_cleaned_on_failure(monkeypatch, tmp_path):
    monkeypatch.setattr("tempfile.gettempdir", lambda: str(tmp_path))
    captured_opts: dict = {}

    def failing_download(_urls: list[str]) -> None:
        p = Path(captured_opts["outtmpl"].replace("%(ext)s", "part"))
        p.write_bytes(b"junk")
        assert p.exists()
        raise RuntimeError("download failed")

    _patch_ydl(
        monkeypatch,
        {"title": "Fail", "duration": 10},
        download_side_effect=failing_download,
        captured_opts=captured_opts,
    )

    assert extract_video_info(VIDEO_URL) is None
    assert list(tmp_path.iterdir()) == []


def test_oversized_normalized_video_raises_media_limit_error_and_cleans_up(
    monkeypatch, tmp_path
):
    captured_opts: dict = {}

    def fake_download(_urls: list[str]) -> None:
        _write_source_mp4(captured_opts)

    _patch_ydl(
        monkeypatch,
        {"title": "Big video", "duration": 60},
        download_side_effect=fake_download,
        captured_opts=captured_opts,
    )
    _mock_ffprobe_ffmpeg(
        monkeypatch,
        [
            {"codec_type": "video", "codec_name": "h264"},
            {"codec_type": "audio", "codec_name": "aac"},
        ],
    )

    real_getsize = os.path.getsize

    def fake_getsize(path):
        if str(path).endswith("_ios.mp4"):
            return 51 * 1024 * 1024
        return real_getsize(path)

    monkeypatch.setattr(os.path, "getsize", fake_getsize)

    with pytest.raises(MediaLimitError) as exc_info:
        extract_video_info(VIDEO_URL, temp_dir=str(tmp_path))

    assert "50 МБ" in exc_info.value.user_message
    assert list(tmp_path.iterdir()) == []


def test_ffmpeg_failure_returns_none_and_cleans_up(monkeypatch, tmp_path):
    captured_opts: dict = {}

    def fake_download(_urls: list[str]) -> None:
        _write_source_mp4(captured_opts)

    _patch_ydl(
        monkeypatch,
        {"title": "Broken encode", "duration": 30},
        download_side_effect=fake_download,
        captured_opts=captured_opts,
    )
    _mock_ffprobe_ffmpeg(
        monkeypatch,
        [{"codec_type": "video", "codec_name": "vp9"}],
        ffmpeg_returncode=1,
    )

    result = extract_video_info(VIDEO_URL, temp_dir=str(tmp_path))

    assert result is None
    assert list(tmp_path.iterdir()) == []


def test_caption_truncation_preserves_html_and_entities(monkeypatch, tmp_path):
    captured_opts: dict = {}

    def fake_download(_urls: list[str]) -> None:
        _write_source_mp4(captured_opts)

    uploader = "&<>\"'Автор" * 250  # ~1500 символов с HTML-спецсимволами
    title = "<script>alert('x')</script>&" * 30  # ~800 символов
    description = "Описание & <b>тег</b> \"цитата\" 'апостроф' " * 150  # > 5000 символов

    _patch_ydl(
        monkeypatch,
        {
            "title": title,
            "uploader": uploader,
            "description": description,
            "duration": 15,
            "vcodec": "h264",
            "acodec": "aac",
        },
        download_side_effect=fake_download,
        captured_opts=captured_opts,
    )
    _mock_ffprobe_ffmpeg(
        monkeypatch,
        [
            {"codec_type": "video", "codec_name": "h264"},
            {"codec_type": "audio", "codec_name": "aac"},
        ],
    )

    result = extract_video_info(VIDEO_URL, temp_dir=str(tmp_path))

    assert result is not None
    caption = result.caption
    assert len(caption) <= 1024
    assert caption.endswith("</blockquote>")
    assert caption.count("<blockquote>") == 1
    assert caption.count("</blockquote>") == 1
    assert BROKEN_ENTITY_RE.search(caption) is None
    assert "..." in caption

    # Дополнительно проверяем экстремальные комбинации только из '&' и "'"
    for u_raw, t_raw, d_raw in [
        ("&" * 5000, "'" * 5000, "&" * 50000),
        ("", "", "&amp;" * 10000),
        ("Автор", "", "<" * 10000),
    ]:
        c = _build_video_caption(u_raw, t_raw, d_raw)
        assert len(c) <= 1024
        if "<blockquote>" in c:
            assert c.endswith("</blockquote>")
        assert BROKEN_ENTITY_RE.search(c) is None
        # html.unescape корректно обрабатывает все сущности (не остаётся '&#x' обрезков)
        unescaped = html.unescape(c)
        assert "&#x" not in unescaped.replace("&#x27;", "")

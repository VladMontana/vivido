import html
import json
import math
import os
import re
import shutil
import subprocess
import tempfile
import uuid
from pathlib import Path

import yt_dlp
from yt_dlp.utils import DownloadError

from vivido.core.config import get_settings
from vivido.core.constants import youtube_video_id
from vivido.extractor.cookies import find_cookie_file
from vivido.extractor.exceptions import MediaLimitError
from vivido.extractor.lux import download_lux_video
from vivido.logger import logger
from vivido.schemas import MediaResult

MAX_VIDEO_SIZE_BYTES = 50 * 1024 * 1024


class _RetryableVideoError(Exception):
    """Сбой извлечения или загрузки, при котором можно попробовать Lux."""


def _truncate_raw(text: str, max_len: int) -> str:
    """Обрезает СЫРОЙ текст до HTML-экранирования, добавляя '...' при обрезке."""
    text = (text or "").strip()
    if max_len <= 0:
        return ""
    if len(text) <= max_len:
        return text
    if max_len <= 3:
        return text[:max_len]
    return text[: max_len - 3].rstrip() + "..."


def _fit_body_to_budget(body_raw: str, available: int) -> str:
    """Подбирает длину сырого текста так, чтобы html.escape уложился в бюджет символов."""
    if available <= 0:
        return ""
    body_raw = (body_raw or "").strip()
    if not body_raw:
        return ""

    raw_budget = min(len(body_raw), available)
    while raw_budget > 0:
        candidate = html.escape(_truncate_raw(body_raw, raw_budget))
        if len(candidate) <= available:
            return candidate
        raw_budget = min(raw_budget - 1, int(raw_budget * available / len(candidate)))
    return ""


def _build_video_caption(uploader_raw: str, title_raw: str, description_raw: str) -> str:
    uploader = _truncate_raw(uploader_raw, 80) or "Автор"
    title = _truncate_raw(title_raw, 60)

    header = f"<b>{html.escape(uploader)}</b>"
    if title and title != uploader:
        header += f" — {html.escape(title)}"

    body_raw = (description_raw or title_raw or "").strip()
    suffix = "\n\n<blockquote></blockquote>"
    available = 1024 - len(header) - len(suffix)
    body_esc = _fit_body_to_budget(body_raw, available)

    if body_esc:
        caption = f"{header}\n\n<blockquote>{body_esc}</blockquote>"
    else:
        caption = header
    return caption


def _is_h264(vcodec: str | None) -> bool:
    if not vcodec:
        return False
    v = vcodec.lower()
    return v.startswith("avc1") or v.startswith("h264")


def _is_aac_or_absent(acodec: str | None) -> bool:
    if acodec is None or acodec == "none" or acodec == "":
        return True
    a = acodec.lower()
    return a.startswith("mp4a") or a == "aac"


def _probe_video(input_path: str) -> dict:
    if shutil.which("ffprobe"):
        try:
            proc = subprocess.run(
                [
                    "ffprobe",
                    "-v", "error",
                    "-show_entries",
                    "stream=codec_type,codec_name,width,height,pix_fmt:format=duration",
                    "-of", "json",
                    input_path,
                ],
                capture_output=True,
                encoding="utf-8",
                errors="replace",
                timeout=30,
                check=False,
            )
            if proc.returncode == 0:
                return json.loads(proc.stdout or "{}")
        except Exception as exc:
            logger.debug(f"ffprobe не смог проверить видео {input_path}: {exc}")
    return {}


def _probe_codecs(
    input_path: str, info: dict, probe: dict | None = None
) -> tuple[str | None, str | None]:
    """Определяет реальные кодеки файла через ffprobe с fallback на метаданные yt-dlp."""
    if probe is None:
        probe = _probe_video(input_path)
    streams = probe.get("streams") or []
    vcodec = next((s.get("codec_name") for s in streams if s.get("codec_type") == "video"), None)
    if vcodec is not None:
        acodec = next((s.get("codec_name") for s in streams if s.get("codec_type") == "audio"), None)
        return vcodec, acodec

    vcodec = info.get("vcodec")
    acodec = info.get("acodec")
    if vcodec is None or acodec is None:
        for fmt in info.get("requested_formats") or []:
            if vcodec is None and fmt.get("vcodec") not in (None, "none"):
                vcodec = fmt.get("vcodec")
            if acodec is None and fmt.get("acodec") not in (None, "none"):
                acodec = fmt.get("acodec")
    return vcodec, acodec


def _video_resize_limit(stream: dict, quality: int) -> int | None:
    width = stream.get("width")
    height = stream.get("height")
    if width and height and min(width, height) > quality >= 2:
        return quality // 2 * 2
    return None


def _normalize_for_ios(
    input_path: str,
    final_path: str,
    vcodec: str | None,
    acodec: str | None,
    *,
    resize_limit: int | None = None,
) -> bool:
    """Гарантирует H.264 (yuv420p) + AAC + faststart через явный вызов ffmpeg."""
    if resize_limit is None and _is_h264(vcodec) and _is_aac_or_absent(acodec):
        cmd = [
            "ffmpeg", "-nostdin", "-y",
            "-i", input_path,
            "-map", "0:v:0", "-map", "0:a?",
            "-c", "copy",
            "-movflags", "+faststart",
        ]
    else:
        cmd = [
            "ffmpeg", "-nostdin", "-y",
            "-i", input_path,
            "-map", "0:v:0", "-map", "0:a?",
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "23",
            "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-b:a", "128k",
            "-movflags", "+faststart",
        ]
        if resize_limit is not None:
            cmd.extend([
                "-vf",
                f"scale={resize_limit}:{resize_limit}:"
                "force_original_aspect_ratio=increase:force_divisible_by=2",
            ])
    cmd.append(final_path)

    try:
        proc = subprocess.run(
            cmd,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            timeout=180,
            check=False,
        )
    except Exception as exc:
        logger.warning(f"Не удалось запустить ffmpeg для {input_path}: {exc}")
        return False

    if (
        proc.returncode != 0
        or not os.path.exists(final_path)
        or os.path.getsize(final_path) <= 0
    ):
        stderr_tail = (proc.stderr or "")[-500:]
        logger.warning(f"ffmpeg завершился с ошибкой для {input_path}: {stderr_tail}")
        return False
    return True


def _find_downloaded_video(base_dir: str, temp_id: str) -> str | None:
    expected_mp4 = os.path.join(base_dir, f"{temp_id}.mp4")
    if os.path.isfile(expected_mp4):
        return expected_mp4

    ignored_exts = (".part", ".ytdl", ".jpg", ".png", ".webp")
    candidates: list[str] = []
    for fname in os.listdir(base_dir):
        if not fname.startswith(temp_id):
            continue
        if fname.endswith("_ios.mp4") or fname.endswith(ignored_exts):
            continue
        full_path = os.path.join(base_dir, fname)
        if os.path.isfile(full_path):
            candidates.append(full_path)

    if not candidates:
        return None

    def _priority(path: str) -> tuple[int, str]:
        name = os.path.basename(path)
        if name.endswith(".mp4") and not re.search(r"\.f\d+\.mp4$", name):
            return (0, name)
        if name.endswith(".mp4"):
            return (1, name)
        if re.search(r"\.f\d+\.", name):
            return (3, name)
        return (2, name)

    candidates.sort(key=_priority)
    return candidates[0]


def _check_video_duration(duration: float, limit_sec: int, url: str) -> None:
    if duration > limit_sec:
        limit_min = limit_sec // 60
        logger.warning(f"Длительность видео {duration}s превышает лимит {limit_sec}s для URL: {url}")
        raise MediaLimitError(
            "video duration limit exceeded",
            user_message=(
                f"⏳ Видео слишком длинное (длительность больше {limit_min} мин). "
                f"Лимит бота — до {limit_min} мин."
            ),
        )


def _check_video_size(path: str) -> None:
    if os.path.getsize(path) > MAX_VIDEO_SIZE_BYTES:
        raise MediaLimitError(
            "video size limit exceeded (50 MB)",
            user_message="📦 Видео получилось больше 50 МБ — лимит Telegram для прямой отправки файлов.",
        )


def _video_result(path: str, info: dict) -> MediaResult:
    uploader = info.get("uploader") or info.get("channel") or info.get("uploader_id") or "Автор"
    title = info.get("title") or ""
    duration = info.get("duration")
    return MediaResult(
        media_type="video",
        file_path=path,
        file_paths=[path],
        video_url=info.get("url"),
        caption=_build_video_caption(uploader, title, info.get("description") or ""),
        title=title,
        uploader=uploader,
        duration=int(duration) if duration else None,
    )


def _can_retry_download(exc: DownloadError) -> bool:
    message = str(exc).casefold()
    terminal_errors = (
        "private",
        "video unavailable",
        "video is unavailable",
        "this content isn't available",
        "not available in",
        "sign in",
        "log in",
        "login",
        "members-only",
        "age restricted",
        "age-restricted",
        "copyright",
        "removed",
        "drm",
    )
    if any(error in message for error in terminal_errors) or re.search(
        r"\bhttp error (401|403|404|410|429)\b", message
    ):
        return False
    return (
        any(
            error in message
            for error in (
                "unable to extract",
                "failed to extract",
                "requested format is not available",
                "no video formats found",
                "timed out",
                "connection reset",
                "incomplete read",
            )
        )
        or re.search(r"\bhttp error 5\d\d\b", message) is not None
    )


def _extract_video_with_ytdlp(
    url: str,
    max_height: int,
    max_duration_sec: int,
    base_dir: str,
) -> MediaResult | None:
    temp_id = f"tg_bot_vid_{uuid.uuid4().hex}"
    outtmpl = os.path.join(base_dir, f"{temp_id}.%(ext)s")

    cookiefile = find_cookie_file()

    ydl_opts = {
        "format": "bestvideo*+bestaudio[acodec^=mp4a]/bestvideo*+bestaudio/best",
        # yt-dlp сортирует res по короткой стороне кадра.
        "format_sort": [f"res:{max_height}", "vcodec:h264"],
        "format_sort_force": True,
        "merge_output_format": "mp4",
        "outtmpl": outtmpl,
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "concurrent_fragment_downloads": 4,
        "remote_components": ["ejs:github"],
    }

    if cookiefile:
        ydl_opts["cookiefile"] = cookiefile
        logger.info(f"Используем файл cookies: {cookiefile}")

    result: MediaResult | None = None
    try:
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(url, download=False)
            if not info:
                raise _RetryableVideoError("yt-dlp не вернул метаданные")

            duration = info.get("duration")
            if duration is not None:
                _check_video_duration(float(duration), max_duration_sec, url)

            ydl.download([url])

        input_path = _find_downloaded_video(base_dir, temp_id)
        if not input_path or not os.path.exists(input_path):
            raise _RetryableVideoError("yt-dlp не оставил файл видео")

        final_path = os.path.join(base_dir, f"{temp_id}_ios.mp4")
        if os.path.abspath(final_path) == os.path.abspath(input_path):
            final_path = os.path.join(base_dir, f"{temp_id}_ios_final.mp4")

        probe = _probe_video(input_path)
        video = next((s for s in probe.get("streams") or [] if s.get("codec_type") == "video"), info)
        resize_limit = _video_resize_limit(video, max_height)
        vcodec, acodec = _probe_codecs(input_path, info, probe)
        if not _normalize_for_ios(
            input_path, final_path, vcodec, acodec, resize_limit=resize_limit
        ):
            return None

        _check_video_size(final_path)

        if os.path.abspath(input_path) != os.path.abspath(final_path):
            try:
                os.remove(input_path)
            except OSError:
                pass

        result = _video_result(final_path, info)
        return result

    except (MediaLimitError, _RetryableVideoError):
        raise
    except DownloadError as exc:
        logger.warning(f"yt-dlp не смог скачать видео для {url}: {exc}")
        if _can_retry_download(exc):
            raise _RetryableVideoError("сбой извлечения или скачивания в yt-dlp") from exc
        return None
    except Exception as exc:
        logger.warning(f"Не удалось извлечь видео для {url}: {exc}")
        return None
    finally:
        if result is None:
            try:
                names = os.listdir(base_dir)
            except OSError:
                names = []
            for fname in names:
                if fname.startswith(temp_id):
                    try:
                        os.remove(os.path.join(base_dir, fname))
                    except OSError:
                        pass


def _extract_video_with_lux(
    url: str, max_height: int, max_duration_sec: int, base_dir: str
) -> MediaResult | None:
    if max_height < 2:
        return None

    with tempfile.TemporaryDirectory(prefix="lux_", dir=base_dir) as directory:
        downloaded = download_lux_video(url, Path(directory), max_height, MAX_VIDEO_SIZE_BYTES)
        if downloaded is None:
            return None
        path, title, expects_audio = downloaded
        probe = _probe_video(str(path))
        streams = probe.get("streams") or []
        video = next((s for s in streams if s.get("codec_type") == "video"), {})
        audio = next((s for s in streams if s.get("codec_type") == "audio"), {})
        try:
            duration = float(probe.get("format", {}).get("duration") or 0)
        except (ValueError, TypeError):
            return None
        if (
            not video.get("width")
            or not video.get("height")
            or not math.isfinite(duration)
            or duration <= 0
            or (expects_audio and not audio)
        ):
            return None
        _check_video_duration(duration, max_duration_sec, url)

        resize_limit = _video_resize_limit(video, max_height)
        vcodec = video.get("codec_name") if video.get("pix_fmt") == "yuv420p" else None
        normalized = str(Path(directory) / "normalized.mp4")
        if not _normalize_for_ios(
            str(path), normalized, vcodec, audio.get("codec_name"), resize_limit=resize_limit
        ):
            return None
        _check_video_size(normalized)
        final_path = os.path.join(base_dir, f"tg_bot_vid_{uuid.uuid4().hex}_ios.mp4")
        result = _video_result(final_path, {"title": title, "duration": duration})
        os.replace(normalized, final_path)
        return result


def extract_video_info(
    url: str,
    max_height: int = 1080,
    max_duration_sec: int = 600,
    temp_dir: str | None = None,
) -> MediaResult | None:
    """Скачивает видео через yt-dlp; при подходящем сбое пробует включённый резерв Lux."""
    base_dir = temp_dir if temp_dir is not None else tempfile.gettempdir()
    try:
        return _extract_video_with_ytdlp(url, max_height, max_duration_sec, base_dir)
    except _RetryableVideoError as exc:
        logger.warning(f"Не удалось извлечь видео для {url}: {exc}")

    video_id = youtube_video_id(url)
    if not video_id or not get_settings().lux_fallback_enabled:
        return None

    lux_url = f"https://www.youtube.com/watch?v={video_id}"
    logger.info(f"Пробуем резерв Lux для {lux_url}")
    try:
        result = _extract_video_with_lux(lux_url, max_height, max_duration_sec, base_dir)
    except OSError as exc:
        logger.warning(f"Ошибка временного файла Lux для {lux_url}: {type(exc).__name__}")
        return None

    if result:
        logger.info(f"Видео скачано через Lux: {lux_url}")
    else:
        logger.warning(f"Lux не вернул подходящее видео для {lux_url}")
    return result

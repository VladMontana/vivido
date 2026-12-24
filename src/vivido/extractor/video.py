import html
import json
import os
import re
import shutil
import subprocess
import tempfile
import uuid

import yt_dlp

from vivido.extractor.cookies import find_cookie_file
from vivido.extractor.exceptions import MediaLimitError
from vivido.logger import logger
from vivido.schemas import MediaResult

MAX_VIDEO_SIZE_BYTES = 50 * 1024 * 1024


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


def _probe_codecs(input_path: str, info: dict) -> tuple[str | None, str | None]:
    """Определяет реальные кодеки файла через ffprobe с fallback на метаданные yt-dlp."""
    if shutil.which("ffprobe"):
        try:
            proc = subprocess.run(
                [
                    "ffprobe",
                    "-v", "error",
                    "-show_entries", "stream=codec_type,codec_name",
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
                data = json.loads(proc.stdout or "{}")
                vcodec = None
                acodec = None
                for stream in data.get("streams", []) or []:
                    ctype = stream.get("codec_type")
                    cname = stream.get("codec_name")
                    if ctype == "video" and vcodec is None:
                        vcodec = cname
                    elif ctype == "audio" and acodec is None:
                        acodec = cname
                if vcodec is not None:
                    return vcodec, acodec
        except Exception as exc:
            logger.debug(f"ffprobe не смог определить кодеки {input_path}: {exc}")

    vcodec = info.get("vcodec")
    acodec = info.get("acodec")
    if vcodec is None or acodec is None:
        for fmt in info.get("requested_formats") or []:
            if vcodec is None and fmt.get("vcodec") not in (None, "none"):
                vcodec = fmt.get("vcodec")
            if acodec is None and fmt.get("acodec") not in (None, "none"):
                acodec = fmt.get("acodec")
    return vcodec, acodec


def _normalize_for_ios(
    input_path: str, final_path: str, vcodec: str | None, acodec: str | None
) -> bool:
    """Гарантирует H.264 (yuv420p) + AAC + faststart через явный вызов ffmpeg."""
    if _is_h264(vcodec) and _is_aac_or_absent(acodec):
        cmd = [
            "ffmpeg", "-nostdin", "-y",
            "-i", input_path,
            "-map", "0:v:0", "-map", "0:a?",
            "-c", "copy",
            "-movflags", "+faststart",
            final_path,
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
            final_path,
        ]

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


def extract_video_info(
    url: str,
    max_height: int = 1080,
    max_duration_sec: int = 600,
    temp_dir: str | None = None,
) -> MediaResult | None:
    """
    Скачивает видео через yt-dlp и нормализует его в MP4 (H.264 yuv420p + AAC + faststart) для iOS/Telegram.
    Превышение лимитов длительности или размера выбрасывает MediaLimitError.
    """
    base_dir = temp_dir if temp_dir is not None else tempfile.gettempdir()
    temp_id = f"tg_bot_vid_{uuid.uuid4().hex}"
    outtmpl = os.path.join(base_dir, f"{temp_id}.%(ext)s")

    cookiefile = find_cookie_file()

    ydl_opts = {
        "format": (
            f"bestvideo[vcodec^=avc1][height<={max_height}]+bestaudio[acodec^=mp4a]/"
            f"bestvideo[vcodec^=avc1][height<={max_height}]+bestaudio/"
            f"bestvideo[height<={max_height}][ext=mp4]+bestaudio[ext=m4a]/"
            f"bestvideo[height<={max_height}]+bestaudio/"
            f"best[height<={max_height}][ext=mp4]/"
            f"best[height<={max_height}]/best"
        ),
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
                logger.warning(f"Не удалось извлечь информацию для URL: {url}")
                return None

            duration = info.get("duration")
            if duration is not None and float(duration) > max_duration_sec:
                limit_min = max_duration_sec // 60
                logger.warning(
                    f"Длительность видео {duration}s превышает лимит {max_duration_sec}s для URL: {url}"
                )
                raise MediaLimitError(
                    "video duration limit exceeded",
                    user_message=(
                        f"⏳ Видео слишком длинное (длительность больше {limit_min} мин). "
                        f"Лимит бота — до {limit_min} мин."
                    ),
                )

            ydl.download([url])

        input_path = _find_downloaded_video(base_dir, temp_id)
        if not input_path or not os.path.exists(input_path):
            logger.warning(f"Файл видео не найден после скачивания: {url}")
            return None

        final_path = os.path.join(base_dir, f"{temp_id}_ios.mp4")
        if os.path.abspath(final_path) == os.path.abspath(input_path):
            final_path = os.path.join(base_dir, f"{temp_id}_ios_final.mp4")

        vcodec, acodec = _probe_codecs(input_path, info)
        if not _normalize_for_ios(input_path, final_path, vcodec, acodec):
            return None

        if os.path.getsize(final_path) > MAX_VIDEO_SIZE_BYTES:
            try:
                os.remove(final_path)
            except OSError:
                pass
            raise MediaLimitError(
                "video size limit exceeded (50 MB)",
                user_message="📦 Видео получилось больше 50 МБ — лимит Telegram для прямой отправки файлов.",
            )

        if os.path.abspath(input_path) != os.path.abspath(final_path):
            try:
                os.remove(input_path)
            except OSError:
                pass

        uploader_raw = (
            info.get("uploader")
            or info.get("channel")
            or info.get("uploader_id")
            or "Автор"
        )
        title_raw = info.get("title") or ""
        description_raw = info.get("description") or ""
        caption = _build_video_caption(uploader_raw, title_raw, description_raw)

        result = MediaResult(
            media_type="video",
            file_path=final_path,
            file_paths=[final_path],
            video_url=info.get("url"),
            caption=caption,
            title=title_raw,
            uploader=uploader_raw,
            duration=int(duration) if duration else None,
        )
        return result

    except MediaLimitError:
        raise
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

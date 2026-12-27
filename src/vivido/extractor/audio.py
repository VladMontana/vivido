import os
import re
import tempfile
import uuid

import requests
import yt_dlp

from vivido.extractor.cookies import find_cookie_file
from vivido.logger import logger
from vivido.schemas import MediaResult


def extract_audio_info(
    url: str, max_duration_sec: int = 1200, temp_dir: str | None = None
) -> MediaResult | None:
    """
    Скачивает аудиотрек (YouTube Music, SoundCloud) во временный файл
    с извлечением обложки, исполнителя, названия и длительности.
    """
    temp_dir = temp_dir if temp_dir is not None else tempfile.gettempdir()
    temp_id = f"tg_bot_aud_{uuid.uuid4().hex}"
    outtmpl = os.path.join(temp_dir, f"{temp_id}.%(ext)s")

    cookiefile = find_cookie_file()

    ydl_opts = {
        "format": "bestaudio[ext=m4a]/bestaudio/best",
        "outtmpl": outtmpl,
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "max_filesize": 50 * 1024 * 1024,
        "concurrent_fragment_downloads": 4,
        "remote_components": ["ejs:github"],
        "postprocessors": [{"key": "FFmpegExtractAudio", "preferredcodec": "m4a"}],
    }

    if cookiefile:
        ydl_opts["cookiefile"] = cookiefile
        logger.info(f"Используем файл cookies для аудио: {cookiefile}")

    result: MediaResult | None = None
    try:
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(url, download=False)
            if not info:
                logger.warning(f"Не удалось получить аудио-информацию для URL: {url}")
                return None

            duration = int(info.get("duration") or 0)
            if duration > max_duration_sec:
                logger.warning(
                    f"Длительность трека {duration}s превышает лимит {max_duration_sec}s для URL: {url}"
                )
                return None

            ydl.download([url])

            # Находим скачанный аудиофайл (предпочитая .m4a, игнорируя временные и обложки)
            ignored_exts = (".part", ".ytdl", ".jpg", ".png", ".webp")
            candidates = [
                fname
                for fname in os.listdir(temp_dir)
                if fname.startswith(temp_id) and not fname.endswith(ignored_exts)
            ]
            m4a_file = next((fname for fname in candidates if fname.endswith(".m4a")), None)
            chosen_file = m4a_file or (candidates[0] if candidates else None)
            downloaded_file = os.path.join(temp_dir, chosen_file) if chosen_file else None

            if not downloaded_file or not os.path.exists(downloaded_file):
                logger.warning(f"Аудиофайл не найден на диске после скачивания: {url}")
                return None

            # Извлечение метаданных
            title_raw = (
                info.get("track")
                or info.get("title")
                or "Audio"
            )
            artist_raw = (
                info.get("artist")
                or info.get("uploader")
                or info.get("channel")
                or ""
            )

            # Если в названии содержится разделитель "Artist - Title", а артист не определен
            if " - " in title_raw and not artist_raw:
                parts = title_raw.split(" - ", 1)
                artist_raw, title_raw = parts[0].strip(), parts[1].strip()

            # Очистка названия от лишнего мусора (Official Video, Lyrics и т.п.)
            clean_title = re.sub(
                r"(?i)\s*[\(\[]\s*(?:official\s*(?:video|audio|music\s*video|lyric\s*video)?|lyrics|audio|hq|hd|remastered)\s*[\)\]]",
                "",
                title_raw,
            ).strip()

            clean_artist = artist_raw.strip()

            # Скачивание обложки (thumbnail)
            thumb_url = info.get("thumbnail")
            thumb_file = None
            if thumb_url:
                try:
                    thumb_path = os.path.join(temp_dir, f"{temp_id}_thumb.jpg")
                    thumb_resp = requests.get(thumb_url, timeout=10)
                    if thumb_resp.ok:
                        with open(thumb_path, "wb") as tf:
                            tf.write(thumb_resp.content)
                        thumb_file = thumb_path
                except Exception as thumb_err:
                    logger.warning(f"Не удалось скачать обложку аудио ({thumb_err}): {thumb_url}")

            logger.info(
                f"Успешно извлечен трек '{clean_artist} - {clean_title}' ({duration}s) для URL: {url}"
            )

            result = MediaResult(
                media_type="audio",
                file_path=downloaded_file,
                file_paths=[downloaded_file],
                thumbnail_path=thumb_file,
                title=clean_title,
                performer=clean_artist,
                duration=duration,
                uploader=clean_artist,
            )
            return result

    except Exception as exc:
        logger.warning(f"Ошибка при скачивании аудио для {url}: {exc}")
        return None
    finally:
        if result is None:
            try:
                names = os.listdir(temp_dir)
            except OSError:
                names = []
            for fname in names:
                if fname.startswith(temp_id):
                    try:
                        os.remove(os.path.join(temp_dir, fname))
                    except OSError:
                        pass

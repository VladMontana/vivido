from urllib.parse import urlparse

from vivido.extractor.audio import extract_audio_info
from vivido.extractor.photo import extract_photo_info
from vivido.extractor.video import extract_video_info
from vivido.logger import logger
from vivido.schemas import MediaResult


def extract_media_info(
    url: str, max_height: int = 1080, temp_dir: str | None = None
) -> MediaResult | None:
    """
    Универсальная точка входа для извлечения медиаконтента:
    1. Музыкальные платформы (YouTube Music, SoundCloud) -> аудио
    2. Посты сообщества YouTube -> фото
    3. Видеоплатформы (YouTube Shorts, TikTok, X Video) -> видео (с пробросом MediaLimitError)
    4. Фотопосты (X Photos и др.) -> фото, если видео не найдено
    """
    parsed = urlparse(url if "://" in url else f"https://{url}")
    host = (parsed.hostname or "").lower()
    path = (parsed.path or "").lower()

    # 1. Если это аудио-сервис (YouTube Music, SoundCloud) — строго по hostname
    if host == "music.youtube.com" or host == "soundcloud.com" or host.endswith(".soundcloud.com"):
        logger.info(f"Обнаружена ссылка на аудио: {url}")
        audio_res = extract_audio_info(url, temp_dir=temp_dir)
        if audio_res:
            return audio_res
        logger.warning(f"Не удалось извлечь аудио для {url}")
        return None

    # 2. Посты сообщества YouTube — сразу фото, без холостого скачивания видео
    is_youtube_host = host in ("youtube.com", "www.youtube.com", "m.youtube.com")
    if is_youtube_host and ("/post/" in path or path.endswith("/community")):
        logger.info(f"Обнаружен пост сообщества YouTube: {url}")
        return extract_photo_info(url=url, temp_dir=temp_dir)

    # 3. Пробуем скачать как видео (MediaLimitError намеренно НЕ перехватываем)
    video_res = extract_video_info(url=url, max_height=max_height, temp_dir=temp_dir)
    if video_res:
        return video_res

    # 4. Если видео не найдено — проверяем наличие фотографий
    logger.info(f"Видео не найдено для {url}, проверяем наличие фотографий...")
    photo_res = extract_photo_info(url=url, temp_dir=temp_dir)
    if photo_res:
        return photo_res

    logger.warning(f"Не удалось извлечь ни видео, ни фото для URL: {url}")
    return None

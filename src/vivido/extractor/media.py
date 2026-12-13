from vivido.extractor.audio import extract_audio_info
from vivido.extractor.photo import extract_photo_info
from vivido.extractor.video import extract_video_info
from vivido.logger import logger
from vivido.schemas import MediaResult


def extract_media_info(url: str, max_height: int = 1080) -> MediaResult | None:
    """
    Универсальная точка входа для извлечения медиаконтента:
    1. Музыкальные платформы (YouTube Music, SoundCloud) -> аудио
    2. Видеоплатформы (YouTube Shorts, TikTok, X Video) -> видео
    3. Фотопосты и посты сообщества (X Photos, YouTube Community Posts) -> фото
    """
    url_lower = url.lower()

    # 1. Если это аудио-сервис (YouTube Music, SoundCloud)
    if "music.youtube.com" in url_lower or "soundcloud.com" in url_lower:
        logger.info(f"Обнаружена ссылка на аудио: {url}")
        audio_res = extract_audio_info(url)
        if audio_res:
            return audio_res
        logger.warning(f"Не удалось извлечь аудио для {url}")
        return None

    # 2. Пробуем скачать как видео
    video_res = extract_video_info(url=url, max_height=max_height)
    if video_res:
        return video_res

    # 3. Если видео не найдено и это ссылка на пост с фото — извлекаем фото
    logger.info(f"Видео не найдено для {url}, проверяем наличие фотографий...")
    photo_res = extract_photo_info(url=url)
    if photo_res:
        return photo_res

    logger.warning(f"Не удалось извлечь ни видео, ни фото для URL: {url}")
    return None

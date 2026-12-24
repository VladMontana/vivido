import re
import urllib.parse

VIDEO_QUALITY_VERSION = 2

URL_PATTERN: re.Pattern[str] = re.compile(
    r"https?://(?:www\.|m\.|vm\.|vt\.|on\.)?(?:music\.youtube\.com/watch\?v=[\w\-]+|youtube\.com/shorts/[\w\-]+|youtube\.com/post/[\w\-]+|youtube\.com/(?:channel|c|user)/[\w\.\-]+/community\?lb=[\w\-]+|youtu\.be/[\w\-]+|twitter\.com/\w+/status/\d+|x\.com/\w+/status/\d+|tiktok\.com/@[\w\.\-]+/video/\d+|tiktok\.com/t/[\w\-]+|tiktok\.com/[\w\-]+|(?:vm|vt)\.tiktok\.com/[\w\-]+|soundcloud\.com/[\w\.\-]+/[\w\.\-]+|on\.soundcloud\.com/[\w\-]+)\S*",
    re.IGNORECASE,
)


def clean_url(url: str) -> str:
    """Очищает URL от трекинг-параметров для стабильного кэширования."""
    parsed = urllib.parse.urlparse(url)
    netloc_lower = parsed.netloc.lower()
    # Для music.youtube.com оставляем параметр v (ID видео/трека)
    if "music.youtube.com" in netloc_lower:
        query_params = urllib.parse.parse_qs(parsed.query)
        v = query_params.get("v", [None])[0]
        if v:
            return f"https://music.youtube.com/watch?v={v}"
    # Для постов сообщества YouTube оставляем параметр lb (ID поста)
    if "youtube.com" in netloc_lower and parsed.path.endswith("/community"):
        query_params = urllib.parse.parse_qs(parsed.query)
        lb = query_params.get("lb", [None])[0]
        if lb:
            query = urllib.parse.urlencode({"lb": lb})
            return urllib.parse.urlunparse((parsed.scheme, netloc_lower, parsed.path, "", query, ""))
    return urllib.parse.urlunparse((parsed.scheme, netloc_lower, parsed.path, "", "", ""))


def is_current_cached_media(data: dict) -> bool:
    return (
        data.get("media_type", "video") != "video"
        or data.get("video_quality_version") == VIDEO_QUALITY_VERSION
    )


def get_source_button_text(url: str) -> str:
    """Возвращает читаемый текст для инлайн-кнопки источника."""
    url_lower = url.lower()
    if "music.youtube.com" in url_lower:
        return "🎵 Слушать в YouTube Music"
    if "soundcloud.com" in url_lower:
        return "☁️ Слушать в SoundCloud"
    if "youtube.com" in url_lower or "youtu.be" in url_lower:
        return "🎬 Смотреть на YouTube"
    if "x.com" in url_lower or "twitter.com" in url_lower:
        return "𝕏 Смотреть в X"
    if "tiktok.com" in url_lower:
        return "🎵 Смотреть в TikTok"
    return "🔗 Смотреть оригинал"

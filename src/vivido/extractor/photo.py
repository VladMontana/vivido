import html
import json
import os
import re
import tempfile
import uuid

import requests

from vivido.logger import logger
from vivido.schemas import MediaResult

TWITTER_STATUS_REGEX = re.compile(
    r"(?:twitter\.com|x\.com)/(\w+)/status/(\d+)", re.IGNORECASE
)

YOUTUBE_POST_REGEX = re.compile(
    r"youtube\.com/(?:post/|channel/[^/]+/community\?lb=|c/[^/]+/community\?lb=)([a-zA-Z0-9_-]+)",
    re.IGNORECASE,
)

MAX_ALBUM_ITEMS = 10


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


def _build_photo_caption(header: str, text_raw: str) -> str:
    body_raw = (text_raw or "").strip()
    suffix = "\n\n<blockquote></blockquote>"
    available = 1024 - len(header) - len(suffix)

    if body_raw and available > 0:
        raw_budget = min(len(body_raw), available)
        body_esc = ""
        while raw_budget > 0:
            body_esc = html.escape(_truncate_raw(body_raw, raw_budget))
            if len(body_esc) <= available:
                break
            raw_budget = min(raw_budget - 1, int(raw_budget * available / len(body_esc)))
        else:
            body_esc = ""

        if body_esc:
            return f"{header}\n\n<blockquote>{body_esc}</blockquote>"

    return header


def _cleanup_temp_files(base_dir: str, temp_id: str) -> None:
    try:
        names = os.listdir(base_dir)
    except OSError:
        return
    for fname in names:
        if fname.startswith(temp_id):
            try:
                os.remove(os.path.join(base_dir, fname))
            except OSError:
                pass


def extract_twitter_photos(url: str, temp_dir: str | None = None) -> MediaResult | None:
    """
    Извлекает фотографии из твитов X/Twitter в оригинальном качестве (до 10 штук).
    """
    match = TWITTER_STATUS_REGEX.search(url)
    if not match:
        return None

    base_dir = temp_dir if temp_dir is not None else tempfile.gettempdir()
    temp_id = f"tg_bot_img_{uuid.uuid4().hex}"

    username, status_id = match.group(1), match.group(2)
    api_url = f"https://api.fxtwitter.com/{username}/status/{status_id}"

    result: MediaResult | None = None
    try:
        resp = requests.get(
            api_url,
            timeout=10,
            headers={"User-Agent": "TelegramBot (like TwitterBot)"},
        )
        if not resp.ok:
            return None

        data = resp.json()
        tweet = data.get("tweet")
        if not tweet:
            return None

        photos = ((tweet.get("media") or {}).get("photos") or [])[:MAX_ALBUM_ITEMS]
        if not photos:
            return None

        author = tweet.get("author") or {}
        author_name = author.get("name") or username
        author_screen = author.get("screen_name") or username
        text_raw = tweet.get("text", "")

        photo_paths: list[str] = []
        for i, photo_item in enumerate(photos):
            photo_url = photo_item.get("url")
            if not photo_url:
                continue
            photo_file = os.path.join(base_dir, f"{temp_id}_p{i}.jpg")
            img_resp = requests.get(photo_url, timeout=15)
            if img_resp.ok:
                with open(photo_file, "wb") as f:
                    f.write(img_resp.content)
                photo_paths.append(photo_file)

        if not photo_paths:
            return None

        uploader_part = html.escape(_truncate_raw(author_name, 60))
        screen_part = html.escape(_truncate_raw(author_screen, 30))
        header = f"<b>{uploader_part}</b> (@{screen_part})"
        caption = _build_photo_caption(header, text_raw)

        media_type = "photos" if len(photo_paths) > 1 else "photo"
        logger.info(
            f"Успешно извлечено {len(photo_paths)} фото для твита: {url}"
        )
        result = MediaResult(
            media_type=media_type,
            file_path=photo_paths[0],
            file_paths=photo_paths,
            caption=caption,
            title="",
            uploader=author_name,
        )
        return result
    except Exception as exc:
        logger.warning(f"Ошибка при извлечении фото из твита {url}: {exc}")
        return None
    finally:
        if result is None:
            _cleanup_temp_files(base_dir, temp_id)


def extract_youtube_post(url: str, temp_dir: str | None = None) -> MediaResult | None:
    """
    Извлекает текст и фотографии из постов сообщества YouTube (Community Posts, до 10 фото).
    """
    match = YOUTUBE_POST_REGEX.search(url)
    if not match:
        return None

    post_id = match.group(1)
    clean_post_url = f"https://www.youtube.com/post/{post_id}"
    base_dir = temp_dir if temp_dir is not None else tempfile.gettempdir()
    temp_id = f"tg_bot_yt_post_{uuid.uuid4().hex}"

    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
        "Accept-Language": "ru-RU,ru;q=0.9,en-US;q=0.8,en;q=0.7",
    }

    result: MediaResult | None = None
    try:
        resp = requests.get(clean_post_url, headers=headers, timeout=15)
        if not resp.ok:
            logger.warning(f"Не удалось загрузить YouTube пост {clean_post_url}: HTTP {resp.status_code}")
            return None

        match_data = re.search(r"var ytInitialData = ({.*?});</script>", resp.text)
        if not match_data:
            match_data = re.search(r"ytInitialData\s*=\s*({.+?});", resp.text)

        if not match_data:
            logger.warning(f"ytInitialData не найден для YouTube поста: {url}")
            return None

        data = json.loads(match_data.group(1))
        post = None
        tabs = data.get("contents", {}).get("twoColumnBrowseResultsRenderer", {}).get("tabs", [])
        if tabs:
            contents = tabs[0].get("tabRenderer", {}).get("content", {}).get("sectionListRenderer", {}).get("contents", [])
            if contents:
                items = contents[0].get("itemSectionRenderer", {}).get("contents", [])
                if items:
                    post = items[0].get("backstagePostThreadRenderer", {}).get("post", {}).get("backstagePostRenderer")

        if not post:
            logger.warning(f"backstagePostRenderer не найден в ytInitialData для {url}")
            return None

        author_runs = post.get("authorText", {}).get("runs", [])
        author_name = author_runs[0].get("text", "YouTube") if author_runs else "YouTube"

        text_parts = [r.get("text", "") for r in post.get("contentText", {}).get("runs", [])]
        text_raw = "".join(text_parts).strip()

        img_urls = []
        attachment = post.get("backstageAttachment", {})
        if "postMultiImageRenderer" in attachment:
            for img in attachment["postMultiImageRenderer"].get("images", []):
                thumbs = img.get("backstageImageRenderer", {}).get("image", {}).get("thumbnails", [])
                if thumbs:
                    img_urls.append(thumbs[-1].get("url"))
        elif "backstageImageRenderer" in attachment:
            thumbs = attachment["backstageImageRenderer"].get("image", {}).get("thumbnails", [])
            if thumbs:
                img_urls.append(thumbs[-1].get("url"))

        photo_paths: list[str] = []
        for i, img_url in enumerate(img_urls[:MAX_ALBUM_ITEMS]):
            if not img_url:
                continue
            # Заменяем размер на оригинальное качество =s0 если возможно
            high_res_url = re.sub(r"=s\d+.*", "=s0", img_url) if "=s" in img_url else img_url
            photo_file = os.path.join(base_dir, f"{temp_id}_p{i}.jpg")
            img_resp = requests.get(high_res_url, timeout=15)
            if img_resp.ok:
                with open(photo_file, "wb") as f:
                    f.write(img_resp.content)
                photo_paths.append(photo_file)

        if not photo_paths:
            logger.warning(f"В YouTube посте {url} не найдено изображений для отправки")
            return None

        header = f"<b>{html.escape(_truncate_raw(author_name, 80))}</b>"
        caption = _build_photo_caption(header, text_raw)

        media_type = "photos" if len(photo_paths) > 1 else "photo"
        logger.info(
            f"Успешно извлечено {len(photo_paths)} фото для YouTube поста: {url}"
        )
        result = MediaResult(
            media_type=media_type,
            file_path=photo_paths[0],
            file_paths=photo_paths,
            caption=caption,
            title="",
            uploader=author_name,
        )
        return result

    except Exception as exc:
        logger.warning(f"Ошибка при извлечении YouTube поста {url}: {exc}")
        return None
    finally:
        if result is None:
            _cleanup_temp_files(base_dir, temp_id)


def extract_photo_info(url: str, temp_dir: str | None = None) -> MediaResult | None:
    """
    Универсальное извлечение фото-постов и галерей (X / Twitter, YouTube Community Posts).
    """
    if "youtube.com" in url.lower():
        return extract_youtube_post(url, temp_dir=temp_dir)
    return extract_twitter_photos(url, temp_dir=temp_dir)

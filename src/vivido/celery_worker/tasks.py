import json
import os
import random
import re
import shutil
import tempfile
import time
import traceback
import uuid

import redis
import requests
from celery.exceptions import Retry, SoftTimeLimitExceeded

from vivido.celery_worker.celery_app import celery_app
from vivido.core import get_settings, get_source_button_text
from vivido.core.constants import VIDEO_QUALITY_VERSION, is_current_cached_media, media_cache_keys
from vivido.extractor import extract_media_info
from vivido.extractor.exceptions import MediaExtractionError, MediaLimitError
from vivido.logger import logger

settings = get_settings()
_redis_client: redis.Redis | None = None

MAX_TELEGRAM_FILE_SIZE = 50 * 1024 * 1024
_MEDIA_LOCK_TTL_SECONDS = 360
_MEDIA_LOCK_WAIT_SECONDS = _MEDIA_LOCK_TTL_SECONDS + 15
_LOCK_RELEASE_SCRIPT = (
    "if redis.call('get', KEYS[1]) == ARGV[1] "
    "then return redis.call('del', KEYS[1]) else return 0 end"
)


def get_sync_redis() -> redis.Redis:
    global _redis_client
    if _redis_client is None:
        _redis_client = redis.Redis.from_url(settings.redis_url, decode_responses=True)
    return _redis_client


def _safe_bot_token() -> str:
    try:
        token_setting = settings.bot_token
        return token_setting.get_secret_value() if token_setting is not None else ""
    except Exception:
        return ""


def _redact_sensitive(text: str) -> str:
    """Маскирует токен бота в тексте логов и сообщений об ошибках."""
    if not text:
        return text
    text = str(text)
    token = _safe_bot_token()
    if token:
        text = text.replace(f"bot{token}", "bot***")
        text = text.replace(token, "bot***")
    return re.sub(r"bot\d+:[A-Za-z0-9_\-]+", "bot***", text)


def _notify_user(
    chat_id: int, reply_to_message_id: int | None, text: str, bot_token: str
) -> None:
    """Отправляет пользователю уведомление об ошибке/статусе (никогда не роняет задачу)."""
    try:
        requests.post(
            f"https://api.telegram.org/bot{bot_token}/sendMessage",
            data={
                "chat_id": chat_id,
                "text": text,
                "reply_to_message_id": reply_to_message_id,
                "allow_sending_without_reply": "true",
            },
            timeout=10,
        )
    except Exception as exc:
        logger.warning(
            f"Не удалось отправить уведомление пользователю: {_redact_sensitive(str(exc))}"
        )


def _send_cached_media(
    cached: str | bytes,
    chat_id: int,
    reply_to_message_id: int | None,
    bot_token: str,
    reply_markup_json: str,
) -> bool:
    """Отправляет ранее загруженное медиа по file_id из Redis-кэша."""
    cached_data = json.loads(cached)
    if not is_current_cached_media(cached_data):
        return False
    media_type = cached_data.get("media_type", "video")

    payload = {
        "chat_id": chat_id,
        "reply_to_message_id": reply_to_message_id,
        "allow_sending_without_reply": "true",
        "reply_markup": reply_markup_json,
    }

    if media_type == "audio":
        send_url = f"https://api.telegram.org/bot{bot_token}/sendAudio"
        payload.update(
            {
                "audio": cached_data["file_id"],
                "title": cached_data.get("title", ""),
                "performer": cached_data.get("performer", ""),
                "duration": cached_data.get("duration", 0),
            }
        )
    elif media_type == "photo":
        send_url = f"https://api.telegram.org/bot{bot_token}/sendPhoto"
        payload.update(
            {
                "photo": cached_data["file_id"],
                "caption": cached_data.get("caption", ""),
                "parse_mode": "HTML",
            }
        )
    else:
        send_url = f"https://api.telegram.org/bot{bot_token}/sendVideo"
        payload.update(
            {
                "video": cached_data["file_id"],
                "caption": cached_data.get("caption", ""),
                "parse_mode": "HTML",
            }
        )

    resp = requests.post(send_url, data=payload, timeout=20)
    try:
        resp_json = resp.json()
    except Exception:
        resp_json = {}
    return bool(resp.ok and isinstance(resp_json, dict) and resp_json.get("ok"))


def _send_media_to_telegram(
    media,
    chat_id: int,
    reply_to_message_id: int | None,
    bot_token: str,
    reply_markup_json: str,
) -> requests.Response:
    """Отправляет уже скачанный файл (без повторного скачивания при ретраях)."""
    if media.media_type == "audio":
        send_url = f"https://api.telegram.org/bot{bot_token}/sendAudio"
        payload = {
            "chat_id": chat_id,
            "reply_to_message_id": reply_to_message_id,
            "allow_sending_without_reply": "true",
            "title": media.title or "Audio",
            "performer": media.performer or "Artist",
            "duration": media.duration or 0,
            "reply_markup": reply_markup_json,
        }
        files = {}
        opened_files = []
        try:
            f_audio = open(media.file_path, "rb")
            opened_files.append(f_audio)
            ext = os.path.splitext(media.file_path)[1] or ".m4a"
            mime = "audio/mp4" if ext.lower() == ".m4a" else "audio/mpeg"
            files["audio"] = (f"audio{ext}", f_audio, mime)

            if media.thumbnail_path and os.path.exists(media.thumbnail_path):
                f_thumb = open(media.thumbnail_path, "rb")
                opened_files.append(f_thumb)
                files["thumbnail"] = ("thumb.jpg", f_thumb, "image/jpeg")

            return requests.post(send_url, data=payload, files=files, timeout=120)
        finally:
            for f_obj in opened_files:
                f_obj.close()

    if media.media_type == "photos" and len(media.file_paths) > 1:
        send_url = f"https://api.telegram.org/bot{bot_token}/sendMediaGroup"
        media_items = []
        files = {}
        opened_files = []
        try:
            for i, fpath in enumerate(media.file_paths):
                attach_name = f"photo_{i}"
                item = {
                    "type": "photo",
                    "media": f"attach://{attach_name}",
                    "parse_mode": "HTML",
                }
                if i == 0:
                    item["caption"] = media.caption
                media_items.append(item)
                f_obj = open(fpath, "rb")
                opened_files.append(f_obj)
                files[attach_name] = (f"photo_{i}.jpg", f_obj, "image/jpeg")

            payload = {
                "chat_id": chat_id,
                "reply_to_message_id": reply_to_message_id,
                "allow_sending_without_reply": "true",
                "media": json.dumps(media_items),
            }
            return requests.post(send_url, data=payload, files=files, timeout=120)
        finally:
            for f_obj in opened_files:
                f_obj.close()

    if media.media_type == "photo":
        send_url = f"https://api.telegram.org/bot{bot_token}/sendPhoto"
        payload = {
            "chat_id": chat_id,
            "reply_to_message_id": reply_to_message_id,
            "allow_sending_without_reply": "true",
            "caption": media.caption,
            "parse_mode": "HTML",
            "reply_markup": reply_markup_json,
        }
        with open(media.file_path, "rb") as photo_file:
            files = {"photo": ("photo.jpg", photo_file, "image/jpeg")}
            return requests.post(send_url, data=payload, files=files, timeout=120)

    send_url = f"https://api.telegram.org/bot{bot_token}/sendVideo"
    payload = {
        "chat_id": chat_id,
        "reply_to_message_id": reply_to_message_id,
        "allow_sending_without_reply": "true",
        "caption": media.caption,
        "parse_mode": "HTML",
        "supports_streaming": True,
        "reply_markup": reply_markup_json,
    }
    with open(media.file_path, "rb") as video_file:
        files = {"video": ("video.mp4", video_file, "video/mp4")}
        return requests.post(send_url, data=payload, files=files, timeout=120)


def _save_file_id_to_cache(
    cache_key: str, media, response_json: dict, task_id: str | None
) -> None:
    """Сохраняет file_id в Redis на 7 дней после успешной отправки."""
    try:
        res = response_json.get("result", {}) or {}
        file_id = None
        if media.media_type == "audio":
            file_id = (res.get("audio") or {}).get("file_id")
        elif media.media_type == "video":
            file_id = (res.get("video") or {}).get("file_id")
        elif media.media_type == "photo":
            photos = res.get("photo") or []
            if photos:
                file_id = photos[-1].get("file_id")

        if file_id:
            r = get_sync_redis()
            payload = {
                "media_type": media.media_type,
                "file_id": file_id,
                "caption": media.caption,
                "title": media.title,
                "performer": media.performer,
                "duration": media.duration,
            }
            if media.media_type == "video":
                payload["video_quality_version"] = VIDEO_QUALITY_VERSION
            r.set(
                cache_key,
                json.dumps(payload),
                ex=604800,
            )
            logger.info(
                f"[Task {task_id}] file_id ({media.media_type}) успешно сохранен в кэш Redis."
            )
    except Exception as save_cache_err:
        logger.warning(
            f"Не удалось сохранить в кэш: {_redact_sensitive(str(save_cache_err))}"
        )


def _get_retry_delay(attempt: int, status_code: int, response_json: dict) -> float:
    delay = min(30, (2 ** attempt) + random.uniform(0, 1))
    if status_code == 429:
        parameters = response_json.get("parameters") or {}
        if isinstance(parameters, dict) and parameters.get("retry_after") is not None:
            try:
                delay = min(60, max(delay, float(parameters["retry_after"])))
            except (TypeError, ValueError):
                pass
    return delay


@celery_app.task(
    bind=True,
    soft_time_limit=240,
    time_limit=300,
    ignore_result=True,
    max_retries=48,
)
def process_media_url(
    self,
    chat_id: int,
    reply_to_message_id: int,
    url: str,
    quality: int = 1080,
    *,
    lock_wait_deadline: float | None = None,
) -> bool:
    """
    Celery-задача для обработки ссылки на медиа (видео, фото, аудио) и отправки в Telegram.
    """
    task_id = self.request.id
    bot_token = _safe_bot_token()
    logger.info(
        f"[Task {task_id}] Начинаем обработку ссылки (качество {quality}p) для чата {chat_id}"
    )

    task_temp_dir: str | None = None
    cache_keys = tuple(f"app:{key}" for key in media_cache_keys(url, quality))
    cache_key = cache_keys[0]
    lock_key = f"{cache_key}:lock"
    lock_token = uuid.uuid4().hex

    r: redis.Redis | None = None
    lock_acquired = False
    media = None

    try:
        if not bot_token:
            logger.error(f"[Task {task_id}] BOT_TOKEN не настроен!")
            return False

        reply_markup_json = json.dumps(
            {
                "inline_keyboard": [
                    [{"text": get_source_button_text(url), "url": url}]
                ]
            }
        )

        try:
            r = get_sync_redis()
        except Exception as redis_init_err:
            logger.warning(
                f"[Task {task_id}] Redis недоступен: {_redact_sensitive(str(redis_init_err))}"
            )
            r = None

        # 1. Проверяем кэш Redis (быстрая отдача без лока)
        if r is not None:
            try:
                for key in cache_keys:
                    cached = r.get(key)
                    if cached and _send_cached_media(
                        cached, chat_id, reply_to_message_id, bot_token, reply_markup_json
                    ):
                        logger.info(
                            f"[Task {task_id}] Медиа отправлено мгновенно из кэша Redis!"
                        )
                        return True
            except Exception as cache_err:
                logger.warning(
                    f"[Task {task_id}] Ошибка чтения кэша Redis: {_redact_sensitive(str(cache_err))}"
                )

        if lock_wait_deadline is not None and (
            time.time() >= lock_wait_deadline or self.request.retries >= self.max_retries
        ):
            logger.warning(f"[Task {task_id}] Истекло время ожидания загрузки медиа")
            _notify_user(
                chat_id,
                reply_to_message_id,
                "⏱ Не удалось дождаться загрузки медиа. Попробуйте отправить ссылку ещё раз.",
                bot_token,
            )
            return False

        # При недоступном Redis новый запрос может продолжить работу, но ожидающий
        # не начинает параллельное скачивание, пока не проверит блокировку.
        acquired = lock_wait_deadline is None
        if r is not None:
            try:
                acquired = bool(r.set(lock_key, lock_token, nx=True, ex=_MEDIA_LOCK_TTL_SECONDS))
                lock_acquired = acquired
            except Exception as lock_err:
                logger.warning(
                    f"[Task {task_id}] Не удалось получить Redis-лок: {_redact_sensitive(str(lock_err))}"
                )

        if not acquired:
            now = time.time()
            deadline = (
                lock_wait_deadline
                if lock_wait_deadline is not None
                else now + _MEDIA_LOCK_WAIT_SECONDS
            )
            delay = min(10, 2 ** min(self.request.retries + 1, 4)) + random.uniform(0, 0.5)
            logger.info(f"[Task {task_id}] Ожидаем результат другой загрузки, задача отложена")
            raise self.retry(
                kwargs={**(self.request.kwargs or {}), "lock_wait_deadline": deadline},
                countdown=min(delay, max(0, deadline - now)),
            )

        if lock_acquired and r is not None:
            # 2b. Double-check кэша после захвата лока
            try:
                cached = r.get(cache_key)
                if cached and _send_cached_media(
                    cached, chat_id, reply_to_message_id, bot_token, reply_markup_json
                ):
                    logger.info(
                        f"[Task {task_id}] Медиа найдено в кэше после захвата лока, отправлено по file_id."
                    )
                    return True
            except Exception as cache_err:
                logger.warning(
                    f"[Task {task_id}] Ошибка повторной проверки кэша Redis: {_redact_sensitive(str(cache_err))}"
                )

        # 3. Скачиваем медиа во временную папку задачи
        task_temp_dir = tempfile.mkdtemp(prefix="vivido_task_")
        media = extract_media_info(url, max_height=quality, temp_dir=task_temp_dir)

        if media is None:
            logger.warning(
                f"[Task {task_id}] Не удалось получить медиа (extract_media_info вернула None)"
            )
            _notify_user(
                chat_id,
                reply_to_message_id,
                "⚠️ Не удалось скачать медиа по этой ссылке (возможно, контент недоступен, удалён или закрыт настройками приватности).",
                bot_token,
            )
            return False

        if not media.file_path or not os.path.exists(media.file_path):
            logger.warning(f"[Task {task_id}] Файл медиа не найден после скачивания")
            _notify_user(
                chat_id,
                reply_to_message_id,
                "⚠️ Не удалось скачать медиа по этой ссылке (возможно, контент недоступен, удалён или закрыт настройками приватности).",
                bot_token,
            )
            return False

        # Проверка размера видео/аудио перед отправкой (лимит Telegram Bot API — 50 МБ)
        if media.media_type in ("video", "audio"):
            file_size = os.path.getsize(media.file_path)
            if file_size > MAX_TELEGRAM_FILE_SIZE:
                logger.warning(
                    f"[Task {task_id}] Размер файла {file_size} байт превышает лимит 50 МБ"
                )
                _notify_user(
                    chat_id,
                    reply_to_message_id,
                    "📦 Файл больше 50 МБ — Telegram не позволяет ботам отправлять такие файлы напрямую.",
                    bot_token,
                )
                return False

        # Отправляем статус действия в чат (best effort)
        if media.media_type == "audio":
            action_name = "upload_document"
        elif media.media_type in ("photo", "photos"):
            action_name = "upload_photo"
        else:
            action_name = "upload_video"

        try:
            requests.post(
                f"https://api.telegram.org/bot{bot_token}/sendChatAction",
                data={"chat_id": chat_id, "action": action_name},
                timeout=5,
            )
        except Exception:
            pass

        # 4. Отправка с ретраями только временных ошибок (без повторного скачивания)
        max_attempts = 3
        for attempt in range(max_attempts):
            try:
                response = _send_media_to_telegram(
                    media,
                    chat_id,
                    reply_to_message_id,
                    bot_token,
                    reply_markup_json,
                )
            except requests.RequestException as req_err:
                safe_err = _redact_sensitive(str(req_err))
                if attempt < max_attempts - 1:
                    delay = min(30, (2 ** attempt) + random.uniform(0, 1))
                    logger.warning(
                        f"[Task {task_id}] Сетевая ошибка при отправке ({safe_err}), повтор {attempt + 2}/{max_attempts} через {delay:.1f} с..."
                    )
                    time.sleep(delay)
                    continue

                logger.error(
                    f"[Task {task_id}] Сетевая ошибка при отправке исчерпала попытки: {safe_err}"
                )
                _notify_user(
                    chat_id,
                    reply_to_message_id,
                    "⚠️ Не удалось отправить медиа в Telegram из-за сетевой ошибки. Попробуйте отправить ссылку позже.",
                    bot_token,
                )
                return False

            try:
                response_json = response.json()
                if not isinstance(response_json, dict):
                    response_json = {}
            except Exception:
                response_json = {}

            if response.ok and response_json.get("ok"):
                _save_file_id_to_cache(cache_key, media, response_json, task_id)
                logger.info(
                    f"[Task {task_id}] Медиа ({media.media_type}) успешно отправлено в чат {chat_id}!"
                )
                return True

            raw_status = getattr(response, "status_code", 0)
            status_code = raw_status if isinstance(raw_status, int) else 0
            raw_description = response_json.get("description") or f"HTTP {status_code}"
            description = _redact_sensitive(str(raw_description))[:200]

            if status_code == 429 or status_code >= 500:
                if attempt < max_attempts - 1:
                    delay = _get_retry_delay(attempt, status_code, response_json)
                    logger.warning(
                        f"[Task {task_id}] Временная ошибка Telegram API ({status_code}: {description}), повтор {attempt + 2}/{max_attempts} через {delay:.1f} с..."
                    )
                    time.sleep(delay)
                    continue

                logger.error(
                    f"[Task {task_id}] Telegram API недоступен после {max_attempts} попыток ({status_code}: {description})"
                )
                _notify_user(
                    chat_id,
                    reply_to_message_id,
                    "⚠️ Не удалось отправить медиа в Telegram из-за сетевой ошибки. Попробуйте отправить ссылку позже.",
                    bot_token,
                )
                return False

            logger.error(
                f"[Task {task_id}] Постоянная ошибка от Telegram API ({status_code}): {description}"
            )
            _notify_user(
                chat_id,
                reply_to_message_id,
                f"⚠️ Telegram не смог принять медиа: {description}",
                bot_token,
            )
            return False

        return False

    except Retry:
        raise

    except SoftTimeLimitExceeded as exc:
        logger.warning(
            f"[Task {task_id}] Задача остановлена по soft time limit: {_redact_sensitive(str(exc))}"
        )
        _notify_user(
            chat_id,
            reply_to_message_id,
            "⏱ Обработка заняла слишком много времени и была остановлена. Попробуйте качество 720p (/quality) или другую ссылку.",
            bot_token,
        )
        return False

    except MediaLimitError as exc:
        logger.warning(
            f"[Task {task_id}] Превышен лимит медиа: {_redact_sensitive(str(exc))}"
        )
        user_message = getattr(exc, "user_message", None) or str(exc)
        _notify_user(
            chat_id,
            reply_to_message_id,
            _redact_sensitive(str(user_message)),
            bot_token,
        )
        return False

    except MediaExtractionError as exc:
        logger.warning(
            f"[Task {task_id}] Ошибка извлечения медиа: {_redact_sensitive(str(exc))}"
        )
        user_message = getattr(exc, "user_message", None) or (
            "⚠️ Не удалось скачать медиа по этой ссылке (возможно, контент недоступен, удалён или закрыт настройками приватности)."
        )
        _notify_user(
            chat_id,
            reply_to_message_id,
            _redact_sensitive(str(user_message)),
            bot_token,
        )
        return False

    except Exception as exc:
        safe_exc = _redact_sensitive(str(exc))
        safe_tb = _redact_sensitive(traceback.format_exc())
        logger.error(
            f"[Task {task_id}] Непредвиденная ошибка при обработке ссылки: {safe_exc}\n{safe_tb}"
        )
        _notify_user(
            chat_id,
            reply_to_message_id,
            "⚠️ Произошла ошибка при обработке ссылки. Попробуйте отправить её позже.",
            bot_token,
        )
        return False

    finally:
        paths_to_clean = []
        if media is not None:
            try:
                if media.file_paths:
                    paths_to_clean.extend(media.file_paths)
                if media.file_path and media.file_path not in paths_to_clean:
                    paths_to_clean.append(media.file_path)
                if media.thumbnail_path and media.thumbnail_path not in paths_to_clean:
                    paths_to_clean.append(media.thumbnail_path)
            except Exception:
                pass

        for p in paths_to_clean:
            if p and os.path.exists(p):
                try:
                    os.remove(p)
                    logger.debug("Временный файл медиа успешно удален.")
                except Exception as e:
                    logger.warning(
                        f"Не удалось удалить временный файл: {_redact_sensitive(str(e))}"
                    )

        if task_temp_dir is not None:
            try:
                shutil.rmtree(task_temp_dir, ignore_errors=True)
            except Exception as e:
                logger.warning(
                    f"Не удалось удалить временную папку задачи: {_redact_sensitive(str(e))}"
                )

        if lock_acquired and r is not None:
            try:
                r.eval(_LOCK_RELEASE_SCRIPT, 1, lock_key, lock_token)
            except Exception as e:
                logger.warning(
                    f"[Task {task_id}] Не удалось снять Redis-лок: {_redact_sensitive(str(e))}"
                )
